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
from cratedb_mcp.settings import HTTP_URL, Settings
from cratedb_mcp.util.sql import sql_is_permitted


class CrateError(ToolError):
    """An error CrateDB answered to a statement."""


class StatementTimeout(ToolError):
    """CrateDB did not answer a statement within the HTTP timeout."""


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
# Column types, as CrateDB's HTTP endpoint numbers them. An array is `[100, <element type>]`.
TIMESTAMP_WITH_TIME_ZONE = 11
TIMESTAMP_WITHOUT_TIME_ZONE = 15
NUMERIC = 22
DATE = 24

EPOCH = datetime.datetime(1970, 1, 1)


class Digits(float):
    """A float that also holds the digits CrateDB sent."""

    text: str

    def __new__(cls, text: str) -> "Digits":
        number = super().__new__(cls, text)
        number.text = text
        return number


def as_text(value: t.Any, column_type: int) -> t.Any:
    """Return a timestamp or date as ISO 8601 text, and a NUMERIC value as CrateDB's digits."""
    if isinstance(value, list):
        return [as_text(item, column_type) for item in value]
    if not isinstance(value, (int, float)):
        # NULL, or a whole object: CrateDB 5.10 declares `RETURNING items['seen']` as timestamps
        # and sends the objects of the array.
        return value
    if column_type == NUMERIC:
        return value.text if isinstance(value, Digits) else str(value)
    try:
        moment = EPOCH + datetime.timedelta(milliseconds=value)
    except OverflowError:
        # Python has no dates outside the years 1 to 9999.
        return value
    if column_type == DATE:
        return moment.date().isoformat()
    zone = "Z" if column_type == TIMESTAMP_WITH_TIME_ZONE else ""
    return moment.isoformat(timespec="milliseconds") + zone


def convert_values(answer: dict) -> dict:
    """Turn timestamps, dates and NUMERIC values in `answer` into text, by the column types."""
    for index, column_type in enumerate(answer.pop("col_types", [])):
        while isinstance(column_type, list):
            column_type = column_type[1]
        if column_type in (TIMESTAMP_WITH_TIME_ZONE, TIMESTAMP_WITHOUT_TIME_ZONE, NUMERIC, DATE):
            for row in answer["rows"]:
                row[index] = as_text(row[index], column_type)
    return answer


def query_cratedb(query: str, args: t.Optional[t.List[t.Any]] = None) -> dict:
    """Send the SQL `query` to the configured CrateDB server and return the result."""
    url = HTTP_URL
    if url.endswith("/"):
        url = url.removesuffix("/")

    payload: t.Dict[str, t.Any] = {"stmt": query}
    if args is not None:
        payload["args"] = args
    response = httpx.post(f"{url}/_sql?types", json=payload, timeout=Settings.http_timeout())
    try:
        answer = json.loads(response.content, parse_float=Digits)
    except ValueError:
        answer = None
    if has_crate_shape(answer, response.is_success):
        return convert_values(answer)
    text = shorten(response.text.strip(), 200)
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


def run_query(query: str) -> dict:
    """Run a query written by the model, and advise narrowing one that is too slow."""
    try:
        return query_result(query)
    except StatementTimeout as e:
        raise ToolError(
            f"The query did not finish within the {Settings.http_timeout():g}-second timeout. "
            "Narrow it with a WHERE clause, an aggregation or a LIMIT instead of running it again."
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
    Timestamps and dates are ISO 8601 text, and NUMERIC values are text with
    all their digits. Inside an OBJECT value, timestamps stay milliseconds
    since 1970 and NUMERIC values can lose digits: select such a field by its
    path, as in `payload['seen']`, to get it as text.
    """
    with read_only_check():
        permitted = sql_is_permitted(query)
    if not permitted:
        raise ToolError(
            "Only one SELECT, WITH, VALUES or SHOW statement, or an EXPLAIN of a SELECT, "
            "WITH or VALUES statement, is allowed."
        )
    result = run_query(query)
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
    model_config = ConfigDict(json_schema_extra=declare_present_types)

    schema_name: str
    name: str
    kind: str
    definition: str
    truncated: bool = False
    note: t.Optional[str] = absent()


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def exclude_system_schemas(column: str) -> t.Tuple[str, t.List[t.Any]]:
    return f"{column} NOT IN ({', '.join('?' * len(SYSTEM_SCHEMAS))})", list(SYSTEM_SCHEMAS)


def list_schemas(include_system: bool = False) -> SchemaList:
    """
    List the schemas that hold tables or views, with how many of each.
    Foreign tables count as tables. Start here to find out where the data
    lives. The system schemas information_schema, pg_catalog and sys are left
    out unless `include_system` is true.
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
    truncated = note is not None
    if not schemas:
        note = "No schemas hold tables or views. `include_system` lists the system schemas."
    return SchemaList(schemas=schemas[: len(shown)], truncated=truncated, note=note)


def no_tables_note(schema: str) -> str:
    return (
        f"No tables in schema '{schema}'. list_schemas shows the schemas; names are case-sensitive."
    )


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
    truncated = note is not None
    if not tables:
        note = no_tables_note(schema)
    return TableList(tables=tables[: len(shown)], truncated=truncated, note=note)


def describe_table(schema: str, table: str) -> TableDescription:
    """
    Describe one table or view. For a table, return its CREATE TABLE statement
    (columns, types, primary key, sharding and partitioning).
    For a view, return its query. For a foreign table, a system table or a blob
    table (schema blob), return its columns and types.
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
    """Read the definition of one table or view."""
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
    return TableDescription(schema_name=schema, name=table, kind=kind, definition=definition)


def get_table_columns() -> dict:
    """
    Deprecated: use `list_schemas`, `list_tables` and `describe_table` instead.
    Return schema and column information for all tables stored in CrateDB from
    its `information_schema` table. Use it to discover database entities you are
    unfamiliar with, the column names are crucial for correctly formulating SQL
    queries.

    The returned fields are table_schema, table_name, column_name,
    data_type, is_nullable, and column_default.

    The returned sections are:
    - user tables: includes all user-defined tables without system tables
    - system tables: `information_schema`, `pg_catalog`, and `sys`.

    """

    variants = {
        "user": """
            table_schema != 'information_schema' AND
            table_schema != 'pg_catalog' AND
            table_schema != 'sys'
        """,
        "information_schema": "table_schema = 'information_schema'",
        "pg_catalog": "table_schema = 'pg_catalog'",
        "sys": "table_schema = 'sys'",
    }

    response = {}
    for variant, where in variants.items():
        query = Queries.TABLES_COLUMNS.format(where=where)
        response[variant] = query_result(query)
    return response


def get_table_metadata() -> dict:
    """
    Deprecated: use `list_schemas`, `list_tables` and `describe_table` instead.
    Return table metadata for all tables stored in CrateDB.
    Return an aggregation of schema:tables, e.g.: {'doc': [{name:'mytable', ...}, ...]}

    The tables have metadata datapoints like replicas, shards,
    name, version, total_shards, total_records.
    """
    return query_result(Queries.TABLES_METADATA)


GB = 1_000_000_000
MIN_SHARD_BYTES = 5 * GB
MAX_SHARD_BYTES = 50 * GB
MAX_SHARD_RECORDS = 200_000_000
SHARD_LIMIT_WARNING = 0.9


class Finding(t.NamedTuple):
    excess: float
    text: str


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
    closed_shards: t.Optional[int] = absent()
    records: t.Optional[int] = absent()
    size_bytes: t.Optional[int] = absent()
    avg_shard_bytes: t.Optional[int] = absent()
    max_shard_bytes: t.Optional[int] = absent()
    max_shard_records: t.Optional[int] = absent()
    findings: t.List[str] = []


class TableLayoutReport(BaseModel):
    model_config = ConfigDict(json_schema_extra=declare_present_types)

    nodes: t.Optional[int] = absent()
    cpus: t.Optional[int] = absent()
    open_shards: t.Optional[int] = absent()
    max_shards_per_node: t.Optional[int] = absent()
    findings: t.List[str] = []
    tables: t.List[TableLayout]
    truncated: bool
    note: t.Optional[str] = absent()


def format_bytes(size: float) -> str:
    if size >= GB:
        return f"{size / GB:,.1f} GB"
    return f"{size / 1_000_000:,.1f} MB"


def default_shard_count(nodes: int) -> int:
    """Count the shards CrateDB gives a new table without sharding options, replicas included."""
    copies = 1 if nodes == 1 else 2
    return max(4, 2 * nodes) * copies


def score_layout(
    shards: int,
    partitions: int,
    avg_shard_bytes: float,
    max_shard_bytes: int,
    max_shard_records: int,
    cpus: int,
    nodes: int,
) -> t.List[Finding]:
    """Compare one table's shards with CrateDB's sharding recommendations."""
    findings = []
    shard_threshold = max(cpus, default_shard_count(nodes))
    if max_shard_bytes > MAX_SHARD_BYTES:
        findings.append(
            Finding(
                max_shard_bytes / MAX_SHARD_BYTES,
                f"The largest shard holds {format_bytes(max_shard_bytes)}, above the recommended "
                "shard size between 5 GB and 50 GB. Use more shards, or partition the table.",
            )
        )
    if max_shard_records > MAX_SHARD_RECORDS:
        findings.append(
            Finding(
                max_shard_records / MAX_SHARD_RECORDS,
                f"The largest shard holds {max_shard_records:,} records. Keep the number of "
                "records on each shard below 200 million.",
            )
        )
    if avg_shard_bytes < MIN_SHARD_BYTES and shards > shard_threshold:
        advice = "Use fewer shards."
        if partitions:
            advice = "Use fewer shards per partition, or fewer partitions."
        findings.append(
            Finding(
                shards / shard_threshold,
                f"The table has {shards} shards with {format_bytes(avg_shard_bytes)} on average, "
                f"below the recommended 5 GB, and more than the cluster's {cpus} CPUs, where 1 "
                f"shard per CPU is the starting point. {advice}",
            )
        )
    return findings


def score_cluster(
    open_shards: int, nodes: int, max_shards_per_node: int, nodes_near_limit: int
) -> t.List[str]:
    """Compare the cluster's shards with the limit CrateDB sets for all nodes together."""
    limit = max_shards_per_node * nodes
    if open_shards >= SHARD_LIMIT_WARNING * limit:
        return [
            f"The cluster has {open_shards} open shards, at least 90 % of its limit of {limit} "
            f"(cluster.max_shards_per_node = {max_shards_per_node}, nodes = {nodes}). CrateDB "
            "rejects new tables or partitions that would pass the limit."
        ]
    if nodes_near_limit:
        return [
            f"CrateDB's check (id 8 in sys.node_checks) fails on {nodes_near_limit} of "
            f"{nodes} nodes: they hold at least 90 % of cluster.max_shards_per_node "
            f"({max_shards_per_node}). CrateDB rejects new tables or partitions that would pass "
            "the limit of all nodes together."
        ]
    return []


def table_filter(
    schema_column: str, table_column: str, schema: t.Optional[str], table: t.Optional[str]
) -> t.Tuple[str, t.List[t.Any]]:
    if schema:
        condition, args = f"{schema_column} = ?", [schema]
    else:
        condition, args = exclude_system_schemas(schema_column)
    conditions = [condition]
    if table:
        conditions.append(f"{table_column} = ?")
        args.append(table)
    return " AND ".join(conditions), args


def analyze_table_layout(
    schema: t.Optional[str] = None,
    table: t.Optional[str] = None,
    max_tables: t.Annotated[int, Field(ge=1, le=1000)] = 10,
) -> TableLayoutReport:
    """
    Check the shards and partitions of tables against CrateDB's sharding
    recommendations. Per table, return shard counts as they exist, partitions,
    and the sizes and records of the primary shards, without replicas. Closed
    shards appear only in `closed_shards`. `findings` flag shards above 50 GB
    or 200 million records, too many shards under 5 GB, and a cluster near its
    shard limit. `unassigned_shards` may include shards that CrateDB is still
    restoring or copying to a node. `open_shards` counts only tables the
    database user may read.
    Return at most `max_tables` tables, those furthest past a recommendation
    first, then the largest.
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
    if table and not tables:
        name = f"{schema}.{table}" if schema else table
        raise ToolError(
            f"Table not found: {name}. Names are case-sensitive: list_tables shows the exact "
            "spelling. Views and foreign tables have no shards."
        )
    report = TableLayoutReport(tables=[], truncated=False)
    notes = []
    if schema and not tables:
        notes.append(no_tables_note(schema))

    # A user granted access to single schemas cannot read the `sys` tables.
    try:
        nodes, cpus = query_rows(Queries.NODES)[0]
        max_shards_per_node = query_rows(Queries.MAX_SHARDS_PER_NODE)[0][0]
        open_shards = query_rows(Queries.OPEN_SHARDS)[0][0]
        nodes_near_limit = query_rows(Queries.NODES_NEAR_SHARD_LIMIT)[0][0]
        where, args = table_filter("schema_name", "table_name", schema, table)
        shard_rows = query_rows(Queries.SHARD_LAYOUT.format(where=where), args)
    except CrateError as e:
        notes.append(
            "Shard counts, sizes and findings are missing, because reading the sys tables "
            f"failed: {e}"
        )
        shard_rows = []
    else:
        report.nodes = nodes
        report.cpus = cpus
        report.open_shards = open_shards
        report.max_shards_per_node = max_shards_per_node
        report.findings = score_cluster(open_shards, nodes, max_shards_per_node, nodes_near_limit)

    excess: t.Dict[t.Tuple[str, str], float] = {}
    storage_by_table = {(row[0], row[1]): row[2:] for row in shard_rows}
    for key, layout in tables.items():
        if key not in storage_by_table:
            continue
        (
            layout.primary_shards,
            layout.replica_shards,
            layout.unassigned_shards,
            layout.closed_shards,
            layout.records,
            layout.size_bytes,
            avg_shard_bytes,
            layout.max_shard_bytes,
            layout.max_shard_records,
        ) = storage_by_table[key]
        layout.avg_shard_bytes = None if avg_shard_bytes is None else round(avg_shard_bytes)
        findings = score_layout(
            layout.primary_shards + layout.replica_shards,
            layout.partitions,
            avg_shard_bytes or 0,
            layout.max_shard_bytes or 0,
            layout.max_shard_records or 0,
            cpus,
            nodes,
        )
        layout.findings = [finding.text for finding in findings]
        excess[key] = max((finding.excess for finding in findings), default=0)

    ranked = sorted(
        tables.values(),
        key=lambda layout: (
            -excess.get((layout.schema_name, layout.name), 0),
            -(layout.size_bytes or 0),
            layout.schema_name,
            layout.name,
        ),
    )
    shown, note = bound_rows(
        [layout.model_dump() for layout in ranked],
        max_tables,
        "table",
        "Raise `max_tables`, or name a `schema` or `table`, to see the others.",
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
    if not documentation_index.url_permitted(link):
        raise ValueError(f"Link is not permitted: {link}")
    response = documentation_index.client.get(
        link, timeout=Settings.http_timeout(), follow_redirects=True
    )
    if not documentation_index.url_permitted(str(response.url)):
        raise ValueError(f"Link redirects to a location that is not permitted: {response.url}")
    response.raise_for_status()
    return response.text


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
