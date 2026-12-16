import asyncio

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from cratedb_mcp import tool
from cratedb_mcp.core import CrateDbMcp
from cratedb_mcp.tool import describe_table, list_schemas, list_tables, query_cratedb

SCHEMA = "testdrive_discovery"


def drop_all():
    query_cratedb("DROP BLOB TABLE IF EXISTS testdrive_discovery_blobs")
    query_cratedb("DROP FOREIGN TABLE IF EXISTS testdrive_discovery.remote_readings")
    query_cratedb("DROP SERVER IF EXISTS testdrive_discovery_server")
    query_cratedb("DROP VIEW IF EXISTS testdrive_discovery.sensors_view")
    query_cratedb("DROP TABLE IF EXISTS testdrive_discovery.archive")
    query_cratedb("DROP TABLE IF EXISTS testdrive_discovery.sensors")


@pytest.fixture(scope="module", autouse=True)
def sensors():
    drop_all()
    query_cratedb(
        "CREATE TABLE testdrive_discovery.sensors (id INT, day TIMESTAMP, value DOUBLE) "
        "CLUSTERED INTO 2 SHARDS PARTITIONED BY (day) WITH (number_of_replicas = 1)"
    )
    query_cratedb("INSERT INTO testdrive_discovery.sensors VALUES (1, 0, 1.5), (2, 86400000, 2.5)")
    query_cratedb("REFRESH TABLE testdrive_discovery.sensors")
    query_cratedb(
        "CREATE VIEW testdrive_discovery.sensors_view AS "
        "SELECT id, value FROM testdrive_discovery.sensors"
    )
    query_cratedb("CREATE TABLE testdrive_discovery.archive (id INT) CLUSTERED INTO 1 SHARDS")
    query_cratedb(
        "CREATE SERVER testdrive_discovery_server FOREIGN DATA WRAPPER jdbc "
        "OPTIONS (url 'jdbc:postgresql://localhost:5432/')"
    )
    query_cratedb(
        "CREATE FOREIGN TABLE testdrive_discovery.remote_readings (id INT) "
        "SERVER testdrive_discovery_server OPTIONS (schema_name 'public')"
    )
    query_cratedb(
        "CREATE BLOB TABLE testdrive_discovery_blobs CLUSTERED INTO 2 SHARDS "
        "WITH (number_of_replicas = 0)"
    )
    yield
    drop_all()


def test_list_schemas_counts_tables_and_views():
    schemas = {schema.schema_name: schema for schema in list_schemas().schemas}
    assert schemas[SCHEMA].tables == 3
    assert schemas[SCHEMA].views == 1
    assert not {"sys", "information_schema", "pg_catalog"} & schemas.keys()


def test_list_schemas_includes_system_schemas_on_request():
    names = [schema.schema_name for schema in list_schemas(include_system=True).schemas]
    assert "sys" in names
    assert "information_schema" in names


def test_list_tables_names_kinds():
    tables = [(table.name, table.kind) for table in list_tables(SCHEMA).tables]
    assert tables == [
        ("archive", "table"),
        ("remote_readings", "foreign table"),
        ("sensors", "table"),
        ("sensors_view", "view"),
    ]


def test_list_tables_filters_by_pattern():
    tables = list_tables(SCHEMA, pattern="%view").tables
    assert [table.name for table in tables] == ["sensors_view"]


def test_list_tables_lists_every_table_for_an_empty_pattern():
    assert list_tables(SCHEMA, pattern="") == list_tables(SCHEMA)


def test_list_schemas_explains_an_empty_answer(mocker):
    mocker.patch.object(tool, "query_rows", return_value=[])
    result = list_schemas()
    assert result.schemas == []
    assert result.truncated is False
    assert (
        result.note == "No schemas hold tables or views. `include_system` lists the system schemas."
    )


def test_list_tables_explains_an_unknown_schema():
    async def call():
        async with Client(CrateDbMcp().mcp) as client:
            return await client.call_tool("list_tables", {"schema": f"{SCHEMA}_unknown"})

    result = asyncio.run(call())
    note = (
        f"No tables in schema '{SCHEMA}_unknown'. list_schemas shows the schemas; "
        "names are case-sensitive."
    )
    assert result.structured_content == {"tables": [], "truncated": False, "note": note}


def test_describe_table_returns_definition_and_storage():
    description = describe_table(SCHEMA, "sensors")
    assert description.kind == "table"
    assert '"value" DOUBLE PRECISION' in description.definition
    assert 'PARTITIONED BY ("day")' in description.definition
    assert description.records == 2
    assert description.partitions == 2
    assert description.primary_shards == 4


def test_describe_table_counts_no_partitions_of_an_unpartitioned_table():
    description = describe_table(SCHEMA, "archive")
    assert description.primary_shards == 1
    assert description.partitions == 0


def test_blob_table_is_listed_and_described():
    assert "blob" in [schema.schema_name for schema in list_schemas().schemas]
    assert ("testdrive_discovery_blobs", "table") in [
        (table.name, table.kind) for table in list_tables("blob").tables
    ]
    description = describe_table("blob", "testdrive_discovery_blobs")
    assert description.definition == "digest text\nlast_modified timestamp with time zone"
    assert description.primary_shards == 2
    assert description.records == 0


def test_describe_view_returns_its_query():
    description = describe_table(SCHEMA, "sensors_view")
    assert description.kind == "view"
    assert "sensors" in description.definition
    assert description.records is None
    assert description.model_dump(mode="json").keys() == {
        "schema_name",
        "name",
        "kind",
        "definition",
        "truncated",
    }


def test_describe_foreign_table_orders_columns_by_ordinal_position(mocker):
    spy = mocker.spy(tool, "query_cratedb")
    description = describe_table(SCHEMA, "remote_readings")
    assert description.definition.splitlines() == ["id integer"]
    statements = [call.args[0] for call in spy.call_args_list]
    assert any("ORDER BY ordinal_position" in statement for statement in statements)


def test_describe_system_table_returns_columns():
    description = describe_table("sys", "nodes")
    assert "hostname text" in description.definition.splitlines()


def test_describe_table_reads_a_table_whose_name_needs_quoting():
    query_cratedb('CREATE TABLE testdrive_discovery."Readings" (id INT)')
    try:
        description = describe_table(SCHEMA, "Readings")
    finally:
        query_cratedb('DROP TABLE testdrive_discovery."Readings"')
    assert description.kind == "table"
    assert '"id" INTEGER' in description.definition


def test_describe_unknown_table_fails():
    with pytest.raises(ToolError) as ex:
        describe_table(SCHEMA, 'sensors"; DROP TABLE sensors; --')
    assert ex.match("Table or view not found")


def test_describe_table_without_access_to_sys_shards(mocker):
    real_query = tool.query_cratedb

    def refuse_sys(query, args=None):
        if "sys.shards" in query:
            return {
                "error": {"message": "SchemaUnknownException[Schema 'sys' unknown]", "code": 4045}
            }
        return real_query(query, args)

    mocker.patch.object(tool, "query_cratedb", side_effect=refuse_sys)
    description = describe_table(SCHEMA, "sensors")
    assert 'PARTITIONED BY ("day")' in description.definition
    assert description.records is None
    assert description.note == (
        "The shard, record, size and partition counts are missing, because reading sys.shards "
        "failed: SchemaUnknownException[Schema 'sys' unknown] (error code 4045)"
    )
