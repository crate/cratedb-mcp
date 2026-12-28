import os

import pytest

from cratedb_mcp import tool
from cratedb_mcp.tool import (
    GB,
    SYSTEM_SCHEMAS,
    analyze_table_layout,
    default_shard_count,
    query_cratedb,
    score_cluster,
    score_layout,
)

SCHEMA = "testdrive_layout"


@pytest.fixture(scope="module", autouse=True)
def tables():
    query_cratedb("DROP TABLE IF EXISTS testdrive_layout.readings")
    query_cratedb("DROP TABLE IF EXISTS testdrive_layout.devices")
    query_cratedb(
        "CREATE TABLE testdrive_layout.readings (id INT, day TIMESTAMP) "
        "CLUSTERED INTO 2 SHARDS PARTITIONED BY (day) WITH (number_of_replicas = 0)"
    )
    query_cratedb(
        "CREATE TABLE testdrive_layout.devices (id INT) "
        "CLUSTERED INTO 1 SHARDS WITH (number_of_replicas = 1)"
    )
    query_cratedb("INSERT INTO testdrive_layout.readings VALUES (1, 0), (2, 86400000), (3, 0)")
    query_cratedb("INSERT INTO testdrive_layout.devices VALUES (1), (2)")
    query_cratedb("REFRESH TABLE testdrive_layout.readings, testdrive_layout.devices")
    yield
    query_cratedb("DROP TABLE IF EXISTS testdrive_layout.readings")
    query_cratedb("DROP TABLE IF EXISTS testdrive_layout.devices")


@pytest.fixture
def create_table():
    names = []

    def create(name, definition):
        names.append(name)
        query_cratedb(f"DROP TABLE IF EXISTS {SCHEMA}.{name}")
        query_cratedb(f"CREATE TABLE {SCHEMA}.{name} {definition}")

    yield create
    for name in names:
        # CrateDB refuses to drop closed tables.
        query_cratedb(f"ALTER TABLE {SCHEMA}.{name} OPEN")
        query_cratedb(f"DROP TABLE IF EXISTS {SCHEMA}.{name}")


@pytest.mark.parametrize(
    "shards, cpus, nodes",
    [(1, 8, 1), (8, 8, 1), (4, 2, 1), (12, 6, 3)],
    ids=["one-shard", "within-cpus", "default-table-on-one-node", "default-table-on-three-nodes"],
)
def test_score_layout_quiet_for_small_tables(shards, cpus, nodes):
    assert score_layout(shards, 0, 200_000_000, 300_000_000, 1_000_000, cpus, nodes) == []


@pytest.mark.parametrize(
    "layout, finding",
    [
        ((6, 0, 40 * GB, 73 * GB, 1_000_000), "The largest shard holds 73.0 GB"),
        ((6, 0, 20 * GB, 30 * GB, 250_000_000), "holds 250,000,000 records"),
        ((730, 365, 12_000_000, 20_000_000, 1_000), "The table has 730 shards with 12.0 MB"),
    ],
    ids=["shard-above-50-gb", "shard-above-200-million-records", "too-many-small-shards"],
)
def test_score_layout_names_problem_and_number(layout, finding):
    findings = score_layout(*layout, cpus=16, nodes=3)
    assert len(findings) == 1
    assert finding in findings[0].text


@pytest.mark.parametrize(
    "partitions, advice",
    [(0, "Use fewer shards."), (365, "Use fewer shards per partition, or fewer partitions.")],
)
def test_score_layout_fits_shard_advice_to_partitioning(partitions, advice):
    (finding,) = score_layout(730, partitions, 12_000_000, 20_000_000, 1_000, cpus=16, nodes=3)
    assert finding.text.endswith(f"starting point. {advice}")


def test_score_cluster_warns_at_90_percent_of_the_limit_of_all_nodes():
    assert score_cluster(2699, 3, 1000, 0) == []
    (finding,) = score_cluster(2700, 3, 1000, 0)
    assert "2700 open shards, at least 90 % of its limit of 3000" in finding


def test_analyze_table_layout_counts_shards_and_partitions():
    report = analyze_table_layout(SCHEMA)
    tables = {table.name: table for table in report.tables}
    assert set(tables) == {"readings", "devices"}

    readings = tables["readings"]
    assert readings.partitions == 2
    assert readings.primary_shards == 4
    assert readings.replica_shards == 0
    assert readings.records == 3
    assert readings.max_shard_records <= 2

    devices = tables["devices"]
    assert devices.partitions == 0
    assert devices.primary_shards == 1
    assert devices.replica_shards == 0
    assert devices.unassigned_shards == 1
    assert devices.records == 2
    assert devices.avg_shard_bytes == devices.max_shard_bytes > 0
    assert devices.findings == []

    assert report.max_shards_per_node > 0
    assert report.nodes == 1
    assert report.cpus >= 1


def test_default_shard_count_matches_a_table_without_sharding_options(create_table):
    create_table("plain", "(id INT)")
    report = analyze_table_layout(SCHEMA, "plain")
    plain = report.tables[0]
    assert plain.primary_shards + plain.replica_shards == default_shard_count(report.nodes)


def test_open_shards_include_unassigned_shards():
    report = analyze_table_layout(max_tables=1000)
    assert report.truncated is False
    assert report.open_shards == sum(
        table.primary_shards + table.replica_shards + table.unassigned_shards
        for table in report.tables
        if table.primary_shards is not None
    )


def test_closed_shards_stay_out_of_the_other_numbers(create_table):
    create_table(
        "archive",
        "(id INT, day INT) CLUSTERED INTO 2 SHARDS PARTITIONED BY (day) "
        "WITH (number_of_replicas = 0)",
    )
    query_cratedb("INSERT INTO testdrive_layout.archive VALUES (1, 0), (2, 1), (3, 1)")
    query_cratedb("REFRESH TABLE testdrive_layout.archive")
    before = analyze_table_layout(SCHEMA, "archive")

    query_cratedb("ALTER TABLE testdrive_layout.archive PARTITION (day = 0) CLOSE")
    partly = analyze_table_layout(SCHEMA, "archive")
    archive = partly.tables[0]
    assert (archive.primary_shards, archive.closed_shards, archive.records) == (2, 2, 2)
    assert partly.open_shards == before.open_shards - 2

    query_cratedb("ALTER TABLE testdrive_layout.archive CLOSE")
    archive = analyze_table_layout(SCHEMA, "archive").tables[0]
    assert (archive.primary_shards, archive.closed_shards, archive.records) == (0, 4, None)


@pytest.fixture
def limited_user(mocker):
    """Connect as a user who may read `sys` and one schema without tables."""
    query_cratedb("DROP USER IF EXISTS testdrive_limited")
    query_cratedb("CREATE USER testdrive_limited WITH (password = 'secret')")
    query_cratedb("GRANT DQL ON SCHEMA sys, testdrive_empty TO testdrive_limited")
    address = tool.HTTP_URL
    mocker.patch.object(tool, "HTTP_URL", address.replace("://", "://testdrive_limited:secret@"))
    yield
    mocker.patch.object(tool, "HTTP_URL", address)
    query_cratedb("DROP USER testdrive_limited")


@pytest.fixture
def shard_limit_reached():
    placed = query_cratedb("SELECT count(*) FROM sys.shards WHERE NOT closed")["rows"][0][0]
    query_cratedb(f"SET GLOBAL cluster.max_shards_per_node = {placed}")
    yield
    query_cratedb("RESET GLOBAL cluster.max_shards_per_node")


def test_shard_limit_finding_reaches_a_user_who_sees_no_table(shard_limit_reached, limited_user):
    report = analyze_table_layout()
    assert report.open_shards == 0
    assert "fails on 1 of 1 nodes" in report.findings[0]


def test_analyze_table_layout_reports_findings_for_tables_and_cluster(mocker):
    mocker.patch.object(tool, "MAX_SHARD_RECORDS", 1)
    mocker.patch.object(tool, "SHARD_LIMIT_WARNING", 0)
    report = analyze_table_layout(SCHEMA, "devices")
    assert "The largest shard holds 2 records" in report.tables[0].findings[0]
    assert "The cluster has" in report.findings[0]


def test_analyze_table_layout_finds_table_by_name_in_any_schema():
    report = analyze_table_layout(table="devices")
    assert {table.name for table in report.tables} == {"devices"}
    assert SCHEMA in {table.schema_name for table in report.tables}


def test_analyze_table_layout_takes_an_empty_name_as_not_given():
    assert analyze_table_layout("", "").tables == analyze_table_layout().tables


def test_analyze_table_layout_explains_a_schema_without_tables():
    report = analyze_table_layout("unknown_schema")
    assert report.tables == []
    assert "No tables in schema 'unknown_schema'" in report.note


def test_analyze_table_layout_leaves_out_system_schemas():
    report = analyze_table_layout(max_tables=1000)
    assert {(SCHEMA, "readings"), (SCHEMA, "devices")} <= {
        (table.schema_name, table.name) for table in report.tables
    }
    assert not {table.schema_name for table in report.tables} & set(SYSTEM_SCHEMAS)


def test_analyze_table_layout_ranks_by_distance_from_the_recommendation_then_by_size(create_table):
    threshold = max(analyze_table_layout().cpus, 4)
    for name, shards in (("small_and_worst", 3 * threshold), ("larger", 2 * threshold)):
        create_table(name, f"(id INT) CLUSTERED INTO {shards} SHARDS WITH (number_of_replicas = 0)")
    query_cratedb(
        "INSERT INTO testdrive_layout.larger SELECT x FROM generate_series(1, 5000) AS t(x)"
    )
    query_cratedb("REFRESH TABLE testdrive_layout.larger")
    worst, larger, *others = analyze_table_layout(SCHEMA).tables
    assert (worst.name, larger.name) == ("small_and_worst", "larger")
    assert worst.size_bytes < larger.size_bytes
    sizes = [table.size_bytes for table in others]
    assert sizes == sorted(sizes, reverse=True)


def test_analyze_table_layout_caps_tables():
    report = analyze_table_layout(max_tables=1)
    assert len(report.tables) == 1
    assert report.truncated is True
    assert "Raise `max_tables`" in report.note


def test_analyze_table_layout_shows_no_table_when_the_first_alone_passes_the_character_cap(
    mocker,
):
    mocker.patch.dict(os.environ, {"CRATEDB_MCP_MAX_CHARS": "10"})
    report = analyze_table_layout(schema=SCHEMA)
    assert report.tables == []
    assert report.truncated is True
    assert "max_tables" not in report.note


def test_analyze_table_layout_without_access_to_sys_tables(mocker):
    real_query = tool.query_cratedb

    def refuse_sys(query, args=None):
        if "sys." in query:
            return {
                "error": {"message": "SchemaUnknownException[Schema 'sys' unknown]", "code": 4045}
            }
        return real_query(query, args)

    mocker.patch.object(tool, "query_cratedb", side_effect=refuse_sys)
    report = analyze_table_layout(SCHEMA, "readings")
    readings = report.tables[0]
    assert readings.partitions == 2
    assert readings.number_of_shards == 2
    assert readings.primary_shards is None
    assert readings.findings == []
    assert report.truncated is False
    assert "Shard counts, sizes and findings are missing" in report.note
    assert "Schema 'sys' unknown" in report.note
