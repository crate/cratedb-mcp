import contextlib
import datetime
import json
import re
import typing as t

import httpx
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlparse.engine import grouping
from sqlparse.exceptions import SQLParseError

from cratedb_mcp.knowledge import DocumentationIndex, Queries
from cratedb_mcp.settings import Settings
from cratedb_mcp.util.http_client import read_at_most, uncompressed_client
from cratedb_mcp.util.sql import SqlStatementClassifier, sql_is_permitted

MAX_RESPONSE_BYTES = 5_000_000
cratedb_client = uncompressed_client()


class CrateError(ToolError):
    """An error CrateDB answered to a statement."""


class StatementTimeout(ToolError):
    """CrateDB did not answer a statement within the HTTP timeout."""


class AnswerTooLarge(ToolError):
    """CrateDB's answer is larger than the server reads."""


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _is_none(value: t.Any) -> bool:
    return value is None


def absent() -> t.Any:
    return Field(default=None, exclude_if=_is_none)


def declare_present_types(schema: t.Dict[str, t.Any]) -> None:
    """Declare only the types a field holds when present: absent fields are left out, never null."""
    schema.pop("additionalProperties", None)
    for prop in schema["properties"].values():
        prop.pop("default", None)
        if "anyOf" in prop:
            (kept,) = [option for option in prop.pop("anyOf") if option != {"type": "null"}]
            prop.update(kept)


class CrateResult(BaseModel):
    model_config = ConfigDict(extra="allow", json_schema_extra=declare_present_types)

    cols: t.Optional[t.List[str]] = absent()
    rows: t.Optional[t.List[t.List[t.Any]]] = absent()
    rowcount: t.Optional[int] = absent()
    duration: t.Optional[float] = absent()


class BoundedResult(CrateResult):
    truncated: t.Optional[bool] = absent()
    rows_returned: t.Optional[int] = absent()
    note: t.Optional[str] = absent()

    @model_validator(mode="after")
    def count_rows(self) -> "BoundedResult":
        self.rows_returned = None if self.rows is None else len(self.rows)
        return self


# ------------------------------------------
#              Text-to-SQL
# ------------------------------------------
TIMESTAMP_WITH_TIME_ZONE = 11
TIMESTAMP_WITHOUT_TIME_ZONE = 15
NUMERIC = 22
DATE = 24
RETURNED_AS_TEXT = (TIMESTAMP_WITH_TIME_ZONE, TIMESTAMP_WITHOUT_TIME_ZONE, NUMERIC, DATE)
EPOCH = datetime.datetime(1970, 1, 1)
YEAR_2000_MS = 946_684_800_000
GREGORIAN_CYCLE_MS = 146_097 * 86_400_000


class Digits(float):
    """A number from CrateDB's answer that keeps the digits CrateDB sent."""

    __slots__ = ("text",)
    text: str

    def __new__(cls, text: str) -> "Digits":
        number = super().__new__(cls, text)
        number.text = text
        return number


def element_type(column_type: t.Any) -> t.Any:
    """Return the type of a column, or of the innermost elements of an array column."""
    while isinstance(column_type, list):
        column_type = column_type[1]
    return column_type


def as_text(value: t.Any, column_type: t.Any) -> t.Any:
    """Return a time or date as ISO 8601 text, and a NUMERIC value as the digits CrateDB sent."""
    if value is None:
        return None
    if isinstance(column_type, list):
        return [as_text(item, column_type[1]) for item in value]
    if column_type == NUMERIC:
        return value.text if isinstance(value, Digits) else str(value)
    years = 0
    try:
        moment = EPOCH + datetime.timedelta(milliseconds=value)
    except OverflowError:
        # Shift by whole 400-year cycles, which keep every date, into the years datetime holds.
        cycles, rest = divmod(value - YEAR_2000_MS, GREGORIAN_CYCLE_MS)
        moment = EPOCH + datetime.timedelta(milliseconds=YEAR_2000_MS + rest)
        years = 400 * cycles
    if column_type == DATE and moment.time() == datetime.time():
        text = moment.date().isoformat()
    else:
        timespec = "milliseconds" if moment.microsecond else "seconds"
        zone = "" if column_type == TIMESTAMP_WITHOUT_TIME_ZONE else "Z"
        text = moment.isoformat(timespec=timespec) + zone
    if not years:
        return text
    year = moment.year + years
    return f"{'+' if year >= 0 else '-'}{abs(year):05d}{text[4:]}"


def parse_answer(body: t.Union[bytes, bytearray]) -> t.Any:
    """Parse CrateDB's answer, keeping the digits CrateDB sent only when a column is NUMERIC."""
    answer = json.loads(body)
    if not isinstance(answer, dict) or NUMERIC not in map(
        element_type, answer.get("col_types", [])
    ):
        return answer
    del answer
    return json.loads(body, parse_float=Digits)


def typed_answer(answer: dict) -> dict:
    """Replace the values of time, date and NUMERIC columns with text, by the column types."""
    columns = [
        (index, column_type)
        for index, column_type in enumerate(answer.pop("col_types", []))
        if element_type(column_type) in RETURNED_AS_TEXT
    ]
    if columns:
        for row in answer["rows"]:
            for index, column_type in columns:
                row[index] = as_text(row[index], column_type)
    return answer


def sql_endpoint() -> t.Tuple[httpx.URL, t.Optional[t.Tuple[str, str]]]:
    """Return the URL of CrateDB's SQL endpoint without the user part, and the credentials."""
    cluster = Settings.cluster_url()
    path = cluster.path.rstrip("/") + "/_sql"
    url = cluster.copy_with(userinfo=b"", path=path, query=b"types")
    return url, (cluster.username, cluster.password) if cluster.userinfo else None


def query_cratedb(query: str, args: t.Optional[t.List[t.Any]] = None) -> dict:
    """Send the SQL `query` to the configured CrateDB server and return its answer."""
    timeout = Settings.http_timeout()
    url, auth = sql_endpoint()
    payload: t.Dict[str, t.Any] = {"stmt": query}
    if args is not None:
        payload["args"] = args
    with cratedb_client.stream("POST", url, json=payload, auth=auth, timeout=timeout) as response:
        body = read_at_most(response, MAX_RESPONSE_BYTES)
        if body is None:
            raise AnswerTooLarge(
                f"The answer from CrateDB is larger than the {MAX_RESPONSE_BYTES:,} bytes "
                "the server reads."
            )
        try:
            answer = parse_answer(body)
        except ValueError:
            answer = None
        if has_crate_shape(answer, response.is_success):
            return typed_answer(answer)
        text = shorten(body.decode(errors="replace").strip(), 200)
        raise ToolError(
            f"CrateDB answered HTTP {response.status_code}" + (f": {text}" if text else ".")
        )


def has_crate_shape(answer: t.Any, success: bool) -> bool:
    """Tell whether `answer` is a result or an error as CrateDB writes them."""
    if not isinstance(answer, dict):
        return False
    if "error" not in answer:
        return success
    error = answer["error"]
    return isinstance(error, dict) and "message" in error and "code" in error


def connection_failure_reason(failure: httpx.TransportError) -> str:
    """Name why the connection failed, without the cluster address."""
    return re.sub(r"^\[Errno -?\d+\] ", "", str(failure)).rstrip(".") or type(failure).__name__


def query_result(query: str, args: t.Optional[t.List[t.Any]] = None) -> dict:
    """Run `query` with bound `args` and return its result, raising CrateDB's error."""
    try:
        result = query_cratedb(query, args)
    except httpx.ReadTimeout as e:
        raise StatementTimeout(
            f"CrateDB did not answer within the {Settings.http_timeout():g}-second timeout."
        ) from e
    except httpx.TransportError as e:
        raise ToolError(f"The connection to CrateDB failed: {connection_failure_reason(e)}.") from e
    if "error" in result:
        message = shorten(result["error"]["message"], Settings.max_chars())
        raise CrateError(f"{message} (error code {result['error']['code']})")
    return result


def query_rows(query: str, args: t.Optional[t.List[t.Any]] = None) -> t.List[t.List[t.Any]]:
    """Run `query` with bound `args` and return its rows."""
    return query_result(query, args)["rows"]


NARROW_ADVICE = (
    "Narrow it with a WHERE clause, an aggregation or a LIMIT instead of running it again."
)


def run_query(query: str, advice: str = NARROW_ADVICE) -> dict:
    """Run a query written by the model, with `advice` for one that is too slow or too large."""
    try:
        return query_result(query)
    except StatementTimeout as e:
        raise ToolError(
            f"The query did not finish within the {Settings.http_timeout():g}-second timeout. "
            + advice
        ) from e
    except AnswerTooLarge as e:
        raise ToolError(
            f"The result is larger than the {MAX_RESPONSE_BYTES:,} bytes the server reads. "
            "Add a LIMIT, select fewer columns, or aggregate the query."
        ) from e


def parser_limit_advice(error: SQLParseError) -> str:
    """Name the `sqlparse` limit a statement passed, in the words a model can act on."""
    message = str(error)
    if message.startswith("Maximum grouping depth"):
        return (
            f"it nests parentheses or subqueries more than {grouping.MAX_GROUPING_DEPTH} levels "
            "deep. Flatten the nesting, or split it into smaller queries."
        )
    if message.startswith("Maximum number of tokens"):
        return (
            f"it holds more than {grouping.MAX_GROUPING_TOKENS:,} tokens in one list or clause, "
            "and every value, name, operator and comma counts. For a long list of values, "
            "filter by a range, join against a table, or run several smaller queries."
        )
    return f"{message.rstrip('.')}. Shorten it, or split it into smaller queries."


@contextlib.contextmanager
def read_only_check() -> t.Iterator[None]:
    """Fail the call when the read-only check cannot analyze a statement."""
    try:
        yield
    except SQLParseError as e:
        raise ToolError(
            f"The read-only check cannot analyze this statement: {parser_limit_advice(e)}"
        ) from e


def query_sql(query: str, limit: t.Optional[t.Annotated[int, Field(ge=1)]] = None) -> BoundedResult:
    """
    Execute an SQL query on CrateDB and return the results.
    Select only the columns you need (avoid `SELECT *`) and,
    where appropriate, add a `LIMIT` clause to keep result sets concise.
    The result holds at most as many rows as the server's row cap, 1000 by
    default, or as `limit` when it is lower. Both cut the rows after CrateDB
    has run the query and sent all of them, so only a `LIMIT` clause in the
    query makes the query cheaper. `rows_returned` counts the rows of the
    result. When rows are cut, `truncated` is true and `note` says why.
    """
    with read_only_check():
        permitted = sql_is_permitted(query)
        keyword = SqlStatementClassifier(query).keyword
    if not permitted:
        raise ToolError(
            "Only one SELECT, WITH, VALUES or SHOW statement, or an EXPLAIN of a SELECT, "
            "WITH or VALUES statement, is allowed."
        )
    result = run_query(query)
    if keyword == "EXPLAIN":
        return BoundedResult(**bound_plan(result))
    rows, note = bound_rows(
        result["rows"],
        Settings.max_rows(),
        "row",
        "Narrow the query with a WHERE clause or an aggregation, or read the rows in parts "
        "with LIMIT and OFFSET in the query.",
        "Filter or aggregate the query, or select fewer or shorter columns.",
        limit,
    )
    return BoundedResult(**{**result, "rows": rows, "truncated": note is not None, "note": note})


def row_chars(row: t.Any) -> int:
    """Count the characters of `row` as the server sends it: compact JSON with unescaped text."""
    return len(json.dumps(row, default=str, ensure_ascii=False, separators=(",", ":")))


def bound_rows(
    rows: t.List[t.Any],
    row_cap: int,
    noun: str,
    advice: str = "",
    char_advice: str = "",
    limit: t.Optional[int] = None,
) -> t.Tuple[t.List[t.Any], t.Optional[str]]:
    """
    Keep the first rows, at most `row_cap`, or `limit` when it is lower, and no more than fit
    in the character cap. Say which cut them, with `char_advice` in place of `advice` for the
    character cap and no advice for `limit`.
    """
    char_cap = Settings.max_chars()
    reason = f"an answer holds at most {row_cap} of them"
    if limit is not None and limit <= row_cap:
        row_cap, advice, reason = limit, "", f"`limit` asks for {limit} of them"
    kept = rows[:row_cap]
    size = 0
    for count, row in enumerate(kept):
        size += row_chars(row)
        if size > char_cap:
            kept, advice = kept[:count], char_advice or advice
            reason = f"an answer holds at most {char_cap} characters"
            if not kept:
                reason += f", and the first {noun} alone holds more"
            break
    if len(kept) == len(rows):
        return kept, None
    note = f"Only {len(kept)} of {len(rows)} {noun}s are shown, because {reason}."
    return kept, " ".join(filter(None, [note, advice]))


def fit_text(text: str, fits: t.Callable[[str], bool]) -> str:
    """Return the longest start of `text` that still fits when ended with "…", or ""."""
    kept, longest = 0, min(len(text), Settings.max_chars())
    while kept < longest:
        middle = (kept + longest + 1) // 2
        if fits(text[:middle] + "…"):
            kept = middle
        else:
            longest = middle - 1
    return text[:kept] + "…" if kept else ""


def bound_plan(plan: dict, option: t.Optional[str] = None) -> dict:
    """
    Cut a plan that passes the character cap to its final step, and that step to the cap.
    `option` names the EXPLAIN option the plan was made with, which the note advises to drop.
    """
    char_cap = Settings.max_chars()
    if sum(row_chars(row) for row in plan["rows"]) <= char_cap:
        return {**plan, "truncated": False}
    final = plan["rows"][-1]
    rows = [final]
    if row_chars(final) > char_cap:
        *step, cell = final
        if not isinstance(cell, str):
            cell = json.dumps(cell, ensure_ascii=False, separators=(",", ":"))
        shown = fit_text(cell, lambda part: row_chars([*step, part]) <= char_cap)
        rows = [[*step, shown]] if shown else []
    shorter = "A narrower query"
    if option:
        shorter += f", or one explained without `{option}`,"
    note = (
        f"The plan is longer than the cap of {char_cap} characters, so the answer holds as "
        f"much of its final step as fits. {shorter} gives a shorter plan."
    )
    return {**plan, "rows": rows, "truncated": True, "note": note}


def explain_query(
    query: str, analyze: bool = False, verbose: bool = False, costs: bool = True
) -> BoundedResult:
    """
    Show how CrateDB runs a SELECT query, to find out why it is slow.
    `costs` adds the planner's row estimates, and `verbose` shows the plan
    after each optimizer step. `analyze` runs the whole query, so it costs as
    much as the query itself, and no row limit applies. It returns the timings
    per shard, with the Lucene query each shard used. In that output,
    `MatchAllDocsQuery` means no filter reached the index, and
    `GenericFunctionQuery` means CrateDB tests the filter row by row instead
    of using the index. With `analyze`, CrateDB ignores `costs` and cannot
    show `verbose`.
    """
    if analyze and verbose:
        raise ToolError("CrateDB cannot combine `analyze` and `verbose`; choose one.")
    with read_only_check():
        permitted = sql_is_permitted(query)
        keyword = SqlStatementClassifier(query).keyword
    if keyword == "EXPLAIN":
        raise ToolError(
            "Pass the query without EXPLAIN; `analyze`, `verbose` and `costs` set its options."
        )
    if keyword not in ("SELECT", "WITH", "VALUES") or not permitted:
        raise ToolError("Only one SELECT, WITH or VALUES statement can be explained.")
    if analyze:
        result = run_query(
            f"EXPLAIN (ANALYZE true) {query}",
            "Explain it without `analyze`, or narrow it with a WHERE clause or a LIMIT.",
        )
        return BoundedResult(**bound_plan(result, "analyze"))
    options = f"COSTS {str(costs).lower()}, VERBOSE {str(verbose).lower()}"
    result = query_result(f"EXPLAIN ({options}) {query}")
    return BoundedResult(**bound_plan(result, "verbose" if verbose else None))


SYSTEM_SCHEMAS = ("information_schema", "pg_catalog", "sys")
TABLE_KINDS = {"BASE TABLE": "table", "VIEW": "view", "FOREIGN": "foreign table"}


class SchemaInfo(BaseModel):
    schema_name: str
    tables: int
    views: int


class SchemaList(BaseModel):
    model_config = ConfigDict(json_schema_extra=declare_present_types)

    schemas: t.List[SchemaInfo]
    truncated: bool
    note: t.Optional[str] = absent()


class TableRef(BaseModel):
    name: str
    kind: str


class TableList(BaseModel):
    model_config = ConfigDict(json_schema_extra=declare_present_types)

    tables: t.List[TableRef]
    truncated: bool
    note: t.Optional[str] = absent()


class TableDescription(BaseModel):
    schema_name: str
    name: str
    kind: str
    definition: str
    primary_shards: t.Optional[int] = None
    records: t.Optional[int] = None
    size_bytes: t.Optional[int] = None
    partitions: t.Optional[int] = None
    truncated: bool = False
    note: t.Optional[str] = None


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def exclude_system_schemas(column: str) -> t.Tuple[str, t.List[t.Any]]:
    return f"{column} NOT IN ({', '.join('?' * len(SYSTEM_SCHEMAS))})", list(SYSTEM_SCHEMAS)


def list_schemas(include_system: bool = False) -> SchemaList:
    """
    List the schemas that hold tables or views, with how many of each.
    Start here to find out where the data lives. The system schemas
    information_schema, pg_catalog and sys are left out unless
    `include_system` is true.
    """
    where = ""
    args: t.List[t.Any] = []
    if not include_system:
        condition, args = exclude_system_schemas("table_schema")
        where = f"WHERE {condition}"
    rows = query_rows(Queries.SCHEMAS.format(where=where), args)
    schemas = [SchemaInfo(schema_name=row[0], tables=row[1], views=row[2]) for row in rows]
    shown, note = bound_rows(
        [schema.model_dump() for schema in schemas],
        Settings.max_rows(),
        "schema",
        "Query information_schema.tables with query_sql for the others.",
    )
    return SchemaList(schemas=schemas[: len(shown)], truncated=note is not None, note=note)


def list_tables(schema: str, pattern: t.Optional[str] = None) -> TableList:
    """
    List the tables and views of one schema, by name and kind.
    `pattern` filters the names with SQL LIKE syntax, for example `sensor%`: `%` matches
    any run of characters, `_` matches one character, and names are case-sensitive.
    Without `pattern`, or with an empty one, every table and view of the schema is listed.
    Use `describe_table` next to see the columns of one of them.
    """
    args = [schema]
    condition = ""
    if pattern:
        condition = "AND table_name LIKE ?"
        args.append(pattern)
    rows = query_rows(Queries.TABLES.format(pattern=condition), args)
    tables = [TableRef(name=row[0], kind=TABLE_KINDS.get(row[1], row[1].lower())) for row in rows]
    shown, note = bound_rows(
        [table.model_dump() for table in tables],
        Settings.max_rows(),
        "table",
        "Narrow the list with `pattern`, or query information_schema.tables with query_sql.",
    )
    return TableList(tables=tables[: len(shown)], truncated=note is not None, note=note)


def describe_table(schema: str, table: str) -> TableDescription:
    """
    Describe one table or view. For a table, return its CREATE TABLE statement
    (columns, types, primary key, sharding and partitioning) with its primary
    shard count, record count, size in bytes and partition count. For a view,
    return its query. For a system table, return its columns and types. For a blob
    table (schema blob), return its columns and types with the shard count, record
    count and size in bytes.
    """
    description = table_description(schema, table)
    char_cap = Settings.max_chars()
    if row_chars(description.definition) <= char_cap:
        return description
    description.definition = fit_text(
        description.definition, lambda part: row_chars(part) <= char_cap
    )
    description.truncated = True
    cut = (
        f"The definition is cut to the cap of {char_cap} characters. Read the columns from "
        "information_schema.columns, or a view's query from information_schema.views, "
        "with query_sql."
    )
    description.note = " ".join(filter(None, [cut, description.note]))
    return description


def column_list(schema: str, table: str) -> str:
    columns = query_rows(Queries.COLUMNS, [schema, table])
    return "\n".join(f"{name} {data_type}" for name, data_type in columns)


def table_description(schema: str, table: str) -> TableDescription:
    """Read the definition of one table or view, and the storage counts of a table."""
    rows = query_rows(Queries.TABLE_TYPE, [schema, table])
    if not rows:
        raise ToolError(
            f"Table or view not found: {schema}.{table}. Names are case-sensitive: "
            "list_tables shows the exact spelling."
        )
    kind = TABLE_KINDS.get(rows[0][0], rows[0][0].lower())

    if kind == "view":
        definition = query_rows(Queries.VIEW_DEFINITION, [schema, table])[0][0]
        return TableDescription(schema_name=schema, name=table, kind=kind, definition=definition)

    if kind != "table" or schema in SYSTEM_SCHEMAS:
        return TableDescription(
            schema_name=schema, name=table, kind=kind, definition=column_list(schema, table)
        )

    if schema == "blob":
        definition = column_list(schema, table)
    else:
        statement = f"SHOW CREATE TABLE {quote_identifier(schema)}.{quote_identifier(table)}"
        definition = query_rows(statement)[0][0]
    description = TableDescription(schema_name=schema, name=table, kind=kind, definition=definition)
    # A user granted access to single schemas cannot read `sys.shards`.
    try:
        storage = query_rows(Queries.TABLE_STORAGE, [schema, table])[0]
    except CrateError as e:
        description.note = (
            "The shard, record, size and partition counts are missing, because reading "
            f"sys.shards failed: {e}"
        )
        return description
    (
        description.primary_shards,
        description.records,
        description.size_bytes,
        description.partitions,
    ) = storage
    return description


GB = 1_000_000_000
MIN_SHARD_BYTES = 5 * GB
MAX_SHARD_BYTES = 50 * GB
MAX_SHARD_RECORDS = 200_000_000
SHARD_LIMIT_WARNING = 0.9
MAX_TABLES = 1000


class TableLayout(BaseModel):
    model_config = ConfigDict(json_schema_extra=declare_present_types)

    schema_name: str
    name: str
    number_of_shards: t.Optional[int] = absent()
    number_of_replicas: t.Optional[str] = absent()
    partitions: int
    primary_shards: t.Optional[int] = absent()
    replica_shards: t.Optional[int] = absent()
    unassigned_shards: t.Optional[int] = absent()
    records: t.Optional[int] = absent()
    size_bytes: t.Optional[int] = absent()
    avg_shard_bytes: t.Optional[int] = absent()
    max_shard_bytes: t.Optional[int] = absent()
    max_shard_records: t.Optional[int] = absent()
    findings: t.List[str] = []


class TableLayoutReport(BaseModel):
    model_config = ConfigDict(json_schema_extra=declare_present_types)

    cpus: t.Optional[int] = absent()
    max_shards_per_node: t.Optional[int] = absent()
    busiest_node_shards: t.Optional[int] = absent()
    findings: t.List[str] = []
    tables: t.List[TableLayout]
    truncated: bool
    note: t.Optional[str] = absent()


def format_bytes(size: float) -> str:
    if size >= GB:
        return f"{size / GB:,.1f} GB"
    return f"{size / 1_000_000:,.1f} MB"


def score_layout(
    shards: int,
    partitions: int,
    avg_shard_bytes: float,
    max_shard_bytes: int,
    max_shard_records: int,
    cpus: int,
) -> t.List[str]:
    """Compare one table's shards with CrateDB's sharding recommendations."""
    findings = []
    if max_shard_bytes > MAX_SHARD_BYTES:
        findings.append(
            f"The largest shard holds {format_bytes(max_shard_bytes)}, above the recommended "
            "shard size between 5 GB and 50 GB. Use more shards, or partition the table."
        )
    if max_shard_records > MAX_SHARD_RECORDS:
        findings.append(
            f"The largest shard holds {max_shard_records:,} records. Keep the number of "
            "records on each shard below 200 million."
        )
    if avg_shard_bytes < MIN_SHARD_BYTES and shards > cpus:
        advice = "Use fewer shards."
        if partitions:
            advice = "Use fewer shards per partition, or fewer partitions."
        findings.append(
            f"The table has {shards} shards with {format_bytes(avg_shard_bytes)} on average, "
            f"below the recommended 5 GB, and more than the cluster's {cpus} CPUs, where 1 "
            f"shard per CPU is the starting point. {advice}"
        )
    return findings


def score_cluster(busiest_node_shards: int, max_shards_per_node: int) -> t.List[str]:
    """Compare the busiest node's shard count with `cluster.max_shards_per_node`."""
    if busiest_node_shards < SHARD_LIMIT_WARNING * max_shards_per_node:
        return []
    return [
        f"The busiest node holds {busiest_node_shards} shards, at least 90 % of "
        f"cluster.max_shards_per_node ({max_shards_per_node}). CrateDB rejects new tables "
        "or partitions that would pass the limit."
    ]


def table_filter(
    schema_column: str, table_column: str, schema: t.Optional[str], table: t.Optional[str]
) -> t.Tuple[str, t.List[t.Any]]:
    if schema is None:
        condition, args = exclude_system_schemas(schema_column)
    else:
        condition, args = f"{schema_column} = ?", [schema]
    conditions = [condition]
    if table is not None:
        conditions.append(f"{table_column} = ?")
        args.append(table)
    return " AND ".join(conditions), args


def analyze_table_layout(
    schema: t.Optional[str] = None, table: t.Optional[str] = None, max_tables: int = 10
) -> TableLayoutReport:
    """
    Check the shards and partitions of tables against CrateDB's sharding
    recommendations. Per table, return shard counts as they exist, shard sizes,
    records per shard and partitions. `findings` flag shards above 50 GB or
    200 million records, shards under 5 GB that outnumber the CPUs, and nodes
    near `cluster.max_shards_per_node`. Return at most `max_tables` tables,
    those with findings first, then the largest.
    """
    where, args = table_filter("t.table_schema", "t.table_name", schema, table)
    tables = {
        (row[0], row[1]): TableLayout(
            schema_name=row[0],
            name=row[1],
            number_of_shards=row[2],
            number_of_replicas=row[3],
            partitions=row[4],
        )
        for row in query_rows(Queries.TABLE_LAYOUT.format(where=where), args)
    }
    report = TableLayoutReport(tables=[], truncated=False)
    notes = []

    # A user granted access to single schemas cannot read the `sys` tables.
    try:
        report.cpus = query_rows(Queries.CPUS)[0][0]
        report.max_shards_per_node = query_rows(Queries.MAX_SHARDS_PER_NODE)[0][0]
        busiest = query_rows(Queries.BUSIEST_NODE)
        where, args = table_filter("schema_name", "table_name", schema, table)
        shard_rows = query_rows(Queries.SHARD_LAYOUT.format(where=where), args)
    except CrateError as e:
        notes.append(
            "Shard counts, sizes and findings are missing, because reading the sys tables "
            f"failed: {e}"
        )
        shard_rows = []
    else:
        report.busiest_node_shards = busiest[0][0] if busiest else 0
        report.findings = score_cluster(report.busiest_node_shards, report.max_shards_per_node)

    storage_by_table = {(row[0], row[1]): row[2:] for row in shard_rows}
    for key, layout in tables.items():
        if key not in storage_by_table:
            continue
        (
            layout.primary_shards,
            layout.replica_shards,
            layout.unassigned_shards,
            layout.records,
            layout.size_bytes,
            avg_shard_bytes,
            layout.max_shard_bytes,
            layout.max_shard_records,
        ) = storage_by_table[key]
        layout.avg_shard_bytes = None if avg_shard_bytes is None else round(avg_shard_bytes)
        layout.findings = score_layout(
            layout.primary_shards + layout.replica_shards - layout.unassigned_shards,
            layout.partitions,
            avg_shard_bytes or 0,
            layout.max_shard_bytes or 0,
            layout.max_shard_records or 0,
            report.cpus or 0,
        )

    ranked = sorted(
        tables.values(),
        key=lambda layout: (
            not layout.findings,
            -(layout.size_bytes or 0),
            layout.schema_name,
            layout.name,
        ),
    )
    shown, note = bound_rows(
        [layout.model_dump() for layout in ranked],
        max(1, min(max_tables, MAX_TABLES)),
        "table",
        "Name a `schema` or `table` to see the others.",
    )
    report.tables = ranked[: len(shown)]
    report.truncated = note is not None
    if note:
        notes.append(note)
    report.note = " ".join(notes) or None
    return report


# ------------------------------------------
#          Documentation inquiry
# ------------------------------------------

# Load CrateDB documentation outline.
documentation_index = DocumentationIndex()


class DocumentationLink(BaseModel):
    title: str
    link: str
    description: str
    markdown_enabled: bool


def get_cratedb_documentation_index() -> t.List[DocumentationLink]:
    """
    Return the table of contents for the curated CrateDB documentation index.
    Use it whenever you need to verify CrateDB-specific details or syntax.
    """
    return [DocumentationLink(**item) for item in documentation_index.items()]


def fetch_cratedb_docs(link: str) -> str:
    """
    Given a `link` returned by `get_cratedb_documentation_index`,
    fetch the full content of that documentation page. Content
    can be quoted verbatim when answering questions about CrateDB.
    """
    return documentation_index.fetch(link)


# ------------------------------------------
#            Health / Status
# ------------------------------------------
def get_cluster_health() -> BoundedResult:
    """Return the health of each table and partition from `sys.health`, most severe first."""
    result = query_result(Queries.HEALTH)
    rows, note = bound_rows(
        result["rows"],
        Settings.max_rows(),
        "row",
        "Query sys.health with query_sql, filtered by table_schema, table_name or health, "
        "for the others.",
    )
    return BoundedResult(**{**result, "rows": rows, "truncated": note is not None, "note": note})


STATEMENT_CHARS = 1000
MAX_SINCE_MINUTES = 525_600
DATA_STATEMENT = r"(?is)(\s|--[^\n]*\n|/\*.*?\*/)*(SELECT|WITH|INSERT|UPDATE|DELETE)\b.*"


class Workload(BaseModel):
    model_config = ConfigDict(json_schema_extra=declare_present_types)

    user: t.Optional[str] = absent()
    stats_enabled: t.Optional[bool] = absent()
    jobs_log_size: t.Optional[int] = absent()
    cols: t.List[str]
    rows: t.List[t.List[t.Any]]
    truncated: bool
    rows_returned: int
    note: t.Optional[str] = absent()


def cut_text(value: t.Any) -> t.Any:
    return shorten(value, STATEMENT_CHARS) if isinstance(value, str) else value


def diagnose_workload(
    view: t.Literal["slow", "failed", "running", "summary"] = "slow",
    limit: int = 10,
    since_minutes: t.Optional[int] = None,
) -> Workload:
    """
    Statements that load the cluster. `slow`: finished, slowest first;
    `failed`: newest first, without statements CrateDB could not parse or
    resolve, such as one naming an unknown table; `running`: longest first.
    These three hold only queries and INSERT, UPDATE and DELETE statements,
    and only `user`'s own unless it is a superuser or has AL. `summary`:
    latencies in ms per statement type and node. `limit` (default 10) goes
    up to the row cap, 1000 by default. `since_minutes` narrows `slow` and
    `failed`. Nodes keep their last `jobs_log_size` statements, dropping all
    past 5% of heap.
    """
    limit = max(1, min(limit, Settings.max_rows()))
    fetched = STATEMENT_CHARS + 1
    args: t.List[t.Any]
    if view == "summary":
        query, args = Queries.JOBS_METRICS, [limit]
    elif view == "running":
        # Leave this query out of its own answer.
        query, args = Queries.JOBS, [fetched, DATA_STATEMENT, Queries.JOBS, limit]
    else:
        conditions = ["classification['type'] IN ('SELECT', 'INSERT', 'UPDATE', 'DELETE')"]
        args = [fetched]
        if view == "failed":
            conditions.append("error IS NOT NULL")
        if since_minutes is not None:
            conditions.append("CAST(ended AS BIGINT) >= CAST(CURRENT_TIMESTAMP AS BIGINT) - ?")
            args.append(max(1, min(since_minutes, MAX_SINCE_MINUTES)) * 60_000)
        order = "ended" if view == "failed" else "duration_ms"
        query = Queries.JOBS_LOG.format(where=" AND ".join(conditions), order=order)
        args.append(limit)

    workload = Workload(cols=[], rows=[], truncated=False, rows_returned=0)
    workload.stats_enabled, workload.jobs_log_size, workload.user = query_rows(Queries.STATS)[0]
    if not workload.stats_enabled:
        workload.note = (
            "No statements are shown, because CrateDB records none while stats.enabled is false."
        )
        return workload
    result = query_result(query, args)
    rows = [[cut_text(value) for value in row] for row in result["rows"]]
    workload.cols = result["cols"]
    workload.rows, workload.note = bound_rows(rows, limit, "row")
    workload.truncated = workload.note is not None
    workload.rows_returned = len(workload.rows)
    return workload
