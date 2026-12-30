:::{include} _links.md
:::

(index)=

# CrateDB MCP Server

:::{include} readme.md
:start-line: 1
:end-line: 74
:::

## Quickstart Guide

:::{div}
The CrateDB MCP Server is compatible with AI assistants that support the Model
Context Protocol (MCP), either using standard input/output (`stdio`)
or HTTP Streams (`http`, earlier `streamable-http`).

To use the MCP server, you need a [client that supports][MCP clients] the
protocol. The most notable ones are ChatGPT, Claude, Cline Bot, Cursor,
GitHub Copilot, Mistral AI, OpenAI Agents SDK, Windsurf, and others.
:::

This section includes detailed information about how to configure and
operate the CrateDB MCP Server.

::::{grid} 2 2 2 3
:gutter: 2

:::{grid-item-card} {material-regular}`download;2em` &nbsp; Install
:link: install
:link-type: ref
:::

:::{grid-item-card} {material-regular}`display_settings;2em` &nbsp; Configure
:link: configure
:link-type: ref
:::

:::{grid-item-card} {material-regular}`menu_book;2em` &nbsp; Use
:link: usage
:link-type: ref
:::

::::

## What's inside

:::{div}
This section includes information about the included [MCP tools].

Tools are a powerful primitive in the Model Context Protocol (MCP) that enable
servers to expose executable functionality to clients. Through tools, LLMs can
interact with external systems, perform computations, and take actions in the
real world.
:::

The CrateDB MCP Server provides three families of tools.

:::{div}

:Text-to-SQL:

  The tools `list_schemas`, `list_tables`, `describe_table`,
  `analyze_table_layout` and `query_sql` talk to a CrateDB database cluster to
  inquire database and table metadata, shard layout, and table content. The tools
  `get_table_columns` and `get_table_metadata` are deprecated in favour of
  `list_schemas`, `list_tables` and `describe_table`, and the next minor release
  removes them.

:Documentation inquiry:

  The tools `get_cratedb_documentation_index` and `fetch_cratedb_docs`
  look up guidelines specific to CrateDB topics,
  to provide the most accurate information possible.
  Relevant information is pulled from <https://cratedb.com/docs>, curated per
  [cratedb-outline.yaml] through the [cratedb-about] package.

:Health status:

  The tool `get_cluster_health` returns the health of each table and
  partition from `sys.health`, most severe first.
:::

A tool is marked as deprecated for one minor release before it is removed.

:::{note}
**Experimental:** Please note that the CrateDB MCP Server is an experimental
feature provided as-is without warranty or support guarantees. Enterprise
customers should use this feature at their own discretion.
:::

### Values

Tools return timestamps and dates as ISO 8601 text, such as `2025-02-06T05:15:36.123Z` for
`TIMESTAMP WITH TIME ZONE`, the same without `Z` for `TIMESTAMP WITHOUT TIME ZONE`, and
`2025-02-06` for `DATE`. They return `NUMERIC` values as text with all their digits,
because most clients would round a long number.

Timestamps outside the years 1 to 9999 stay milliseconds since 1970. Values inside an
`OBJECT` stay as CrateDB sends them, because CrateDB does not report their types. To get
a field of an object as text, select it by its path, such as `payload['seen']`.

### Errors and limits

When a tool cannot do what it was asked, the call fails: its result carries the
MCP error flag `isError` and a message that says why it failed, such as CrateDB's
error message with its error code. When a tool cuts its answer to a limit, the
call succeeds and says so in `truncated` and `note`.


:::{toctree}
:caption: Handbook
:maxdepth: 1
:hidden:

install/index
configure/index
usage/index
:::

:::{toctree}
:caption: Workbench
:maxdepth: 1
:hidden:

Changelog <changes>
Sandbox <sandbox>
Backlog <backlog>
Research <research>
:::
