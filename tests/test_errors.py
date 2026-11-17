import asyncio
import logging
import os

import httpx
import pytest
from fastmcp import Client
from sqlparse.exceptions import SQLParseError

from cratedb_mcp import tool
from cratedb_mcp.core import CrateDbMcp
from cratedb_mcp.settings import Settings


def call(name, arguments):
    async def run():
        async with Client(CrateDbMcp().mcp) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    result = asyncio.run(run())
    return result.is_error, " ".join(content.text for content in result.content)


@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        (
            "query_sql",
            {"query": "SELECT * FROM doc.unknown_table"},
            "RelationUnknown[Relation 'doc.unknown_table' unknown] (error code 4041)",
        ),
        (
            "explain_query",
            {"query": "SELECT * FROM doc.unknown_table"},
            "RelationUnknown[Relation 'doc.unknown_table' unknown] (error code 4041)",
        ),
        (
            "query_sql",
            {"query": "DELETE FROM doc.unknown_table"},
            "Only one SELECT, WITH, VALUES or SHOW statement, or an EXPLAIN of a SELECT, WITH or "
            "VALUES statement, is allowed.",
        ),
        (
            "explain_query",
            {"query": "SELECT 42", "analyze": True, "verbose": True},
            "CrateDB cannot combine `analyze` and `verbose`; choose one.",
        ),
        (
            "describe_table",
            {"schema": "doc", "table": "unknown_table"},
            "Table or view not found: doc.unknown_table. "
            "Names are case-sensitive: list_tables shows the exact spelling.",
        ),
        (
            "fetch_cratedb_docs",
            {"link": "https://example.com/"},
            "Link is not permitted: https://example.com/",
        ),
    ],
    ids=[
        "crate-error",
        "crate-error-in-explain",
        "refused-statement",
        "invalid-arguments",
        "unknown-table",
        "link-not-permitted",
    ],
)
def test_failed_call_sets_the_error_flag_and_carries_the_message(name, arguments, message):
    assert call(name, arguments) == (True, message)


NARROW_TIMEOUT = (
    "The query did not finish within the 30-second timeout. Narrow it with a WHERE clause, "
    "an aggregation or a LIMIT instead of running it again."
)
ANALYZE_TIMEOUT = (
    "The query did not finish within the 30-second timeout. Explain it without `analyze`, "
    "or narrow it with a WHERE clause or a LIMIT."
)
PLAIN_TIMEOUT = "CrateDB did not answer within the 30-second timeout."


@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        ("query_sql", {"query": "SELECT 42"}, NARROW_TIMEOUT),
        ("explain_query", {"query": "SELECT 42", "analyze": True}, ANALYZE_TIMEOUT),
        ("explain_query", {"query": "SELECT 42"}, PLAIN_TIMEOUT),
        ("list_schemas", {}, PLAIN_TIMEOUT),
        ("describe_table", {"schema": "doc", "table": "t"}, PLAIN_TIMEOUT),
        ("get_cluster_health", {}, PLAIN_TIMEOUT),
    ],
)
def test_timeout_fails_the_call_with_advice_only_for_a_query_that_runs(
    mocker, name, arguments, message
):
    mocker.patch.object(tool, "query_cratedb", side_effect=httpx.ReadTimeout("timed out"))
    assert call(name, arguments) == (True, message)


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (
            httpx.ConnectError("[Errno 111] Connection refused"),
            "The connection to CrateDB failed: Connection refused.",
        ),
        (
            httpx.ConnectError("[Errno -2] Name or service not known"),
            "The connection to CrateDB failed: Name or service not known.",
        ),
        (httpx.ConnectTimeout("timed out"), "The connection to CrateDB failed: timed out."),
        (httpx.ReadError(""), "The connection to CrateDB failed: ReadError."),
    ],
    ids=["refused", "unknown-host", "connect-timeout", "no-reason"],
)
def test_failed_connection_fails_the_call_without_advice_to_narrow_the_query(
    mocker, answer_with, failure, message
):
    address = httpx.URL("http://mcp:s3cret-pw@crate.example:4200")
    mocker.patch.object(Settings, "cluster_url", return_value=address)

    def fail(request):
        raise failure

    answer_with(fail)
    assert call("query_sql", {"query": "SELECT 1"}) == (True, message)


@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        (
            "query_sql",
            {"query": "SELECT x FROM generate_series(1, 1000) AS t(x)"},
            "The result is larger than the 1,000 bytes the server reads. Add a LIMIT, select "
            "fewer columns, or aggregate the query.",
        ),
        (
            "describe_table",
            {"schema": "sys", "table": "nodes"},
            "The answer from CrateDB is larger than the 1,000 bytes the server reads.",
        ),
    ],
)
def test_answer_above_the_byte_ceiling_fails_the_call(mocker, name, arguments, message):
    mocker.patch.object(tool, "MAX_RESPONSE_BYTES", 1_000)
    assert call(name, arguments) == (True, message)


@pytest.mark.parametrize(
    ("status", "body", "content_type", "message"),
    [
        (
            401,
            b'password authentication failed for user "mcp"\n',
            "text/plain",
            'CrateDB answered HTTP 401: password authentication failed for user "mcp"',
        ),
        (
            502,
            b"<html><body><h1>502 Bad Gateway</h1></body></html>",
            "text/html",
            "CrateDB answered HTTP 502: <html><body><h1>502 Bad Gateway</h1></body></html>",
        ),
        (502, b"", "text/plain", "CrateDB answered HTTP 502."),
        (503, b"x" * 1_000, "text/plain", "CrateDB answered HTTP 503: " + "x" * 200 + "…"),
        (
            502,
            b'{"error": "Bad Gateway"}',
            "application/json",
            'CrateDB answered HTTP 502: {"error": "Bad Gateway"}',
        ),
        (
            401,
            b'{"message": "Unauthorized"}',
            "application/json",
            'CrateDB answered HTTP 401: {"message": "Unauthorized"}',
        ),
        (200, b"[]", "application/json", "CrateDB answered HTTP 200: []"),
    ],
    ids=[
        "unauthorized",
        "proxy-page",
        "empty",
        "long",
        "error-that-is-text",
        "unauthorized-json",
        "json-array",
    ],
)
def test_answer_that_is_not_crates_fails_with_status_and_body_only(
    mocker, answer_with, caplog, status, body, content_type, message
):
    address = httpx.URL("http://mcp:s3cret-pw@crate.example:4200")
    mocker.patch.object(Settings, "cluster_url", return_value=address)
    response = httpx.Response(status, content=body, headers={"Content-Type": content_type})
    answer_with(lambda request: response)
    caplog.set_level(logging.DEBUG)
    assert call("query_sql", {"query": "SELECT 1"}) == (True, message)
    assert "s3cret-pw" not in caplog.text


@pytest.mark.parametrize(
    ("query", "message"),
    [
        (
            "SELECT id FROM doc.t1 WHERE id IN (" + ", ".join(map(str, range(5000))) + ")",  # noqa: S608
            "The read-only check cannot analyze this statement: it holds more than 10,000 "
            "tokens in one list or clause, and every value, name, operator and comma counts. "
            "For a long list of values, filter by a range, join against a table, or run "
            "several smaller queries.",
        ),
        (
            "SELECT " + "(" * 200 + "1" + ")" * 200,
            "The read-only check cannot analyze this statement: it nests parentheses or "
            "subqueries more than 100 levels deep. Flatten the nesting, or split it into "
            "smaller queries.",
        ),
    ],
    ids=["tokens", "depth"],
)
def test_statement_over_a_parser_limit_names_the_limit_and_never_reaches_crate(
    mocker, query, message
):
    sent = mocker.patch.object(tool, "query_cratedb")
    assert call("query_sql", {"query": query}) == (True, message)
    sent.assert_not_called()


def test_parser_failure_without_a_named_limit_keeps_the_parser_text(mocker):
    mocker.patch.object(tool, "sql_is_permitted", side_effect=SQLParseError("Cannot parse."))
    assert call("query_sql", {"query": "SELECT 1"}) == (
        True,
        "The read-only check cannot analyze this statement: Cannot parse. "
        "Shorten it, or split it into smaller queries.",
    )


def test_long_crate_error_is_cut_to_the_character_cap(mocker):
    mocker.patch.dict(os.environ, {"CRATEDB_MCP_MAX_CHARS": "100"})
    is_error, text = call("query_sql", {"query": "SELECT CAST(repeat('x', 1000) AS INTEGER)"})
    message, code = text.rsplit(" (error code ", 1)
    assert is_error is True
    assert message.startswith("SQLParseException[Cannot cast `'xxx")
    assert len(message) == 101
    assert message.endswith("x…")
    assert code == "4000)"


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("query_sql", {"query": "SELECT x FROM generate_series(1, 150) AS t(x)"}),
        ("list_schemas", {"include_system": True}),
        ("list_tables", {"schema": "sys"}),
        ("describe_table", {"schema": "sys", "table": "nodes"}),
    ],
)
def test_cut_result_succeeds_and_says_so(mocker, name, arguments):
    mocker.patch.dict(os.environ, {"CRATEDB_MCP_MAX_ROWS": "2", "CRATEDB_MCP_MAX_CHARS": "200"})
    is_error, text = call(name, arguments)
    assert is_error is False
    assert '"truncated":true' in text
    assert '"note":' in text


@pytest.mark.parametrize("limit", [0, -1])
def test_query_sql_fails_a_limit_below_one(limit):
    is_error, text = call("query_sql", {"query": "SELECT 42", "limit": limit})
    assert is_error is True
    assert "limit\n  Input should be greater than or equal to 1" in text
