import os
import sqlite3

import httpx
import pytest
from cratedb_about.settings import Settings as AboutSettings

from cratedb_mcp import tool
from cratedb_mcp.knowledge import DocumentationIndex
from cratedb_mcp.tool import fetch_cratedb_docs

LINK = "https://docs.cratedb.com/projects/guide/"


@pytest.fixture
def cache_file(tmp_path, mocker):
    path = tmp_path / "pages.sqlite"
    mocker.patch.object(AboutSettings, "http_cache_path", path)
    return path


@pytest.fixture
def fetch_twice(docs_site, mocker):
    """Fetch a page twice with a new index, and return how often the site was asked."""
    docs_site.pages[LINK] = lambda: httpx.Response(
        200, text="a page", headers={"Cache-Control": "max-age=600"}
    )

    def fetch():
        mocker.patch.object(tool, "documentation_index", DocumentationIndex())
        docs_site.requests.clear()
        assert [fetch_cratedb_docs(LINK) for _ in range(2)] == ["a page"] * 2
        return len(docs_site.requests)

    return fetch


def test_cache_file_outlives_the_server(cache_file, fetch_twice):
    assert fetch_twice() == 1
    assert fetch_twice() == 0


def test_pages_are_kept_in_memory_without_a_cache_folder(tmp_path, mocker, fetch_twice):
    (tmp_path / "home").write_text("a file, so nothing can be created below it")
    mocker.patch("platformdirs.user_cache_path", return_value=tmp_path / "home" / "cache")
    assert fetch_twice() == 1


def test_pages_are_kept_in_memory_when_the_cache_file_cannot_be_opened(
    tmp_path, mocker, fetch_twice
):
    mocker.patch.object(AboutSettings, "http_cache_path", tmp_path)
    assert fetch_twice() == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a read-only file")
def test_pages_are_kept_in_memory_when_the_cache_file_is_read_only(cache_file, fetch_twice):
    fetch_twice()
    with sqlite3.connect(cache_file) as connection:
        connection.execute("DELETE FROM entries")
    cache_file.chmod(0o400)
    # The page is fetched again after it could not be stored in the file.
    assert fetch_twice() == 2


def test_pages_are_kept_in_memory_when_the_cache_file_is_damaged(cache_file, fetch_twice):
    cache_file.write_text("not a database" * 100)
    assert fetch_twice() == 1
