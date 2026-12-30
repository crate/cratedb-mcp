import httpx
import pytest

from cratedb_mcp.tool import query_cratedb, query_sql


@pytest.mark.parametrize(
    "expression, value",
    [
        ("'2025-02-06T05:15:36.123Z'::TIMESTAMPTZ", "2025-02-06T05:15:36.123Z"),
        ("'2025-02-06T05:15:36'::TIMESTAMP", "2025-02-06T05:15:36.000"),
        ("'1969-07-20T20:17:40Z'::TIMESTAMPTZ", "1969-07-20T20:17:40.000Z"),
        ("'2025-07-01T12:30:00Z'::TIMESTAMPTZ::DATE", "2025-07-01"),
        ("NULL::TIMESTAMPTZ", None),
        ("['2025-01-01'::TIMESTAMPTZ, NULL]", ["2025-01-01T00:00:00.000Z", None]),
        ("[['2025-01-01'::DATE]]", [["2025-01-01"]]),
    ],
)
def test_timestamps_and_dates_come_back_as_iso_8601_text(expression, value):
    assert query_sql(f"SELECT {expression}").rows == [[value]]


def test_timestamp_outside_the_years_1_to_9999_stays_a_number():
    assert query_sql("SELECT '+10000-01-01'::TIMESTAMPTZ").rows == [[253402300800000]]


@pytest.mark.parametrize(
    "expression, value",
    [
        ("12345678901234567890.123::NUMERIC", "12345678901234567890.123"),
        ("483.60::NUMERIC(12, 2)", "483.60"),
        ("1000::NUMERIC", "1000"),
        ("NULL::NUMERIC", None),
        ("[0.10::NUMERIC(4, 2), NULL]", ["0.10", None]),
    ],
)
def test_numeric_values_come_back_as_text_with_all_digits(expression, value):
    assert query_sql(f"SELECT {expression}").rows == [[value]]


def test_other_numbers_stay_numbers():
    result = query_sql("SELECT 0.1::DOUBLE, 1.5::REAL, 9223372036854775807::BIGINT")
    assert result.rows == [[0.1, 1.5, 9223372036854775807]]


def test_fields_of_an_object_come_back_as_text_only_when_selected_by_path():
    query_cratedb("DROP TABLE IF EXISTS testdrive_values.events")
    query_cratedb(
        "CREATE TABLE testdrive_values.events "
        "(payload OBJECT AS (seen TIMESTAMPTZ, amount NUMERIC(20, 3)))"
    )
    query_cratedb(
        "INSERT INTO testdrive_values.events VALUES ({seen = '2025-01-01', amount = 1.5})"
    )
    query_cratedb("REFRESH TABLE testdrive_values.events")
    result = query_sql(
        "SELECT payload, payload['seen'], payload['amount'] FROM testdrive_values.events"
    )
    query_cratedb("DROP TABLE testdrive_values.events")
    assert result.rows == [
        [{"seen": 1735689600000, "amount": 1.5}, "2025-01-01T00:00:00.000Z", "1.500"]
    ]


def test_value_that_is_not_a_number_stays_as_it_is(answer_with):
    answer = {"cols": ["seen"], "col_types": [[100, 11]], "rows": [[[{"seen": 1735689600000}]]]}
    answer_with(lambda request: httpx.Response(200, json=answer))
    assert query_cratedb("SELECT 1")["rows"] == [[[{"seen": 1735689600000}]]]


def test_answer_without_column_types_keeps_its_values(answer_with):
    answer_with(lambda request: httpx.Response(200, json={"cols": ["a"], "rows": [[1.5]]}))
    assert query_cratedb("SELECT a FROM t") == {"cols": ["a"], "rows": [[1.5]]}
