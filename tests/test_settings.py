import os

import pytest

from cratedb_mcp.settings import Settings


def test_settings_http_timeout_default():
    assert Settings.http_timeout() == 30.0


def test_settings_http_timeout_env_valid(mocker):
    mocker.patch.dict(os.environ, {"CRATEDB_MCP_HTTP_TIMEOUT": "42.42"})
    assert Settings.http_timeout() == 42.42


def test_settings_http_timeout_env_invalid(mocker):
    mocker.patch.dict(os.environ, {"CRATEDB_MCP_HTTP_TIMEOUT": "foo"})
    with pytest.warns(UserWarning) as record:
        assert Settings.http_timeout() == 30.0
    assert "Environment variable `CRATEDB_MCP_HTTP_TIMEOUT` invalid" in record[0].message.args[0]


@pytest.mark.parametrize("value", ["many", "0", "-3"])
def test_row_cap_that_is_not_a_whole_number_above_zero_gives_the_default(mocker, value):
    mocker.patch.dict(os.environ, {"CRATEDB_MCP_MAX_ROWS": value})
    with pytest.warns(UserWarning) as record:
        assert Settings.max_rows() == 1000
    assert len(record) == 1
    assert "Environment variable `CRATEDB_MCP_MAX_ROWS` invalid" in record[0].message.args[0]


@pytest.mark.parametrize("value", ["lots", "0", "-3"])
def test_character_cap_that_is_not_a_whole_number_above_zero_gives_the_default(mocker, value):
    mocker.patch.dict(os.environ, {"CRATEDB_MCP_MAX_CHARS": value})
    with pytest.warns(UserWarning) as record:
        assert Settings.max_chars() == 50_000
    assert len(record) == 1
    assert "Environment variable `CRATEDB_MCP_MAX_CHARS` invalid" in record[0].message.args[0]
