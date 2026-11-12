"""read_group: totals and breakdowns computed by Odoo.

Covers the operation (which RPC it sends per server version and the shape of
the rows), the MCP tool, the CLI command and the permission rules: it is a
read, gated by ``search_read``, also when reached through execute_kw.
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from odoo_mcp_multi.cli import main
from odoo_mcp_multi.config import OdooProfile
from odoo_mcp_multi.operations import op_read_group
from odoo_mcp_multi.server import mcp

runner = CliRunner()

DOMAIN = "[('state', '=', 'posted')]"


def _client(version: str, rows: list[dict]) -> MagicMock:
    client = MagicMock()
    client.last_warning = None
    client.get_server_version.return_value = version
    client.execute_kw.return_value = rows
    return client


# ---------------------------------------------------------------------------
# Operation
# ---------------------------------------------------------------------------


@patch("odoo_mcp_multi.operations._get_client")
def test_odoo_19_uses_formatted_read_group(mock_get_client):
    client = _client(
        "19.0+e",
        [{"partner_id": [7, "Azure"], "amount:sum": 30.0, "__count": 2, "__extra_domain": [("partner_id", "=", 7)]}],
    )
    mock_get_client.return_value = client

    result = op_read_group(
        "account.move",
        "partner_id",
        "amount:sum,__count",
        DOMAIN,
        "[('amount:sum', '>', 10)]",
        "amount:sum desc",
        10,
        5,
    )

    client.execute_kw.assert_called_once_with(
        "account.move",
        "formatted_read_group",
        [],
        {
            "domain": [("state", "=", "posted")],
            "groupby": ["partner_id"],
            "aggregates": ["amount:sum", "__count"],
            "having": [("amount:sum", ">", 10)],
            "offset": 5,
            "limit": 10,
            "order": "amount:sum desc",
        },
    )
    assert result["groups"] == [{"partner_id": [7, "Azure"], "amount:sum": 30.0, "__count": 2}]


@pytest.mark.parametrize("version", ["17.0", "18.0+e", "unknown"])
@patch("odoo_mcp_multi.operations._get_client")
def test_older_servers_use_read_group_with_the_same_row_keys(mock_get_client, version):
    client = _client(
        version,
        [
            {
                "partner_id": [7, "Azure"],
                "amount": 30.0,
                "__count": 2,
                "__domain": [("partner_id", "=", 7)],
                "__range": {},
                "other_field": 1,
            }
        ],
    )
    mock_get_client.return_value = client

    result = op_read_group("account.move", "partner_id", "amount:sum,__count", DOMAIN)

    client.execute_kw.assert_called_once_with(
        "account.move",
        "read_group",
        [],
        {
            "domain": [("state", "=", "posted")],
            "fields": ["amount:sum"],
            "groupby": ["partner_id"],
            "offset": 0,
            "limit": 80,
            "orderby": False,
            "lazy": False,
        },
    )
    assert result["groups"] == [{"partner_id": [7, "Azure"], "amount:sum": 30.0, "__count": 2}]


@patch("odoo_mcp_multi.operations._get_client")
def test_having_needs_formatted_read_group(mock_get_client):
    """read_group has no `having`: on 17/18 it is refused instead of silently ignored."""
    client = _client("18.0", [])
    mock_get_client.return_value = client

    result = op_read_group("account.move", "partner_id", "amount:sum", having="[('amount:sum', '>', 10)]")

    assert result["success"] is False and "Odoo 19+" in result["error"]
    client.execute_kw.assert_not_called()


@patch("odoo_mcp_multi.operations._get_client")
def test_envelope_reports_a_full_page_as_has_more(mock_get_client):
    mock_get_client.return_value = _client(
        "19.0", [{"state": "draft", "__count": 1}, {"state": "posted", "__count": 4}]
    )

    full = op_read_group("account.move", "state", limit=2, offset=4)
    assert (full["count"], full["has_more"], full["next_offset"]) == (2, True, 6)

    partial = op_read_group("account.move", "state", limit=3)
    assert (partial["count"], partial["has_more"], partial["next_offset"]) == (2, False, 2)


@patch("odoo_mcp_multi.operations._get_client")
def test_no_groupby_and_no_aggregates_counts_everything(mock_get_client):
    client = _client("19.0", [{"__count": 9}])
    mock_get_client.return_value = client

    result = op_read_group("res.partner", aggregates="")

    assert client.execute_kw.call_args.args[3]["groupby"] == []
    assert client.execute_kw.call_args.args[3]["aggregates"] == ["__count"]
    assert result["groups"] == [{"__count": 9}]


@patch("odoo_mcp_multi.operations._get_client")
def test_compact_format_and_invalid_format(mock_get_client):
    mock_get_client.return_value = _client("19.0", [{"state": "draft", "__count": 1}])

    compact = op_read_group("account.move", "state", format="compact")
    assert compact["headers"] == ["state", "__count"]
    assert compact["rows"] == [["draft", 1]]

    invalid = op_read_group("account.move", "state", format="xml")
    assert invalid["success"] is False and "Invalid format" in invalid["error"]


@patch("odoo_mcp_multi.operations._get_client")
def test_rpc_failure_is_an_error_dict(mock_get_client):
    mock_get_client.side_effect = ValueError("No Odoo profile configured.")

    result = op_read_group("res.partner", "country_id")

    assert result["success"] is False
    assert "read_group on 'res.partner' failed" in result["error"]


# ---------------------------------------------------------------------------
# MCP tool and CLI
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@patch("odoo_mcp_multi.server.op_read_group")
async def test_tool_passes_through_and_is_read_only(mock_op):
    mock_op.return_value = {"groups": [{"state": "draft", "__count": 1}], "count": 1}

    content, _meta = await mcp.call_tool(
        "read_group", {"model": "account.move", "groupby": "state", "aggregates": "amount:sum", "profile": "prod"}
    )

    assert json.loads(content[0].text)["count"] == 1
    mock_op.assert_called_once_with("account.move", "state", "amount:sum", "[]", "", "", 80, 0, "json", "prod")
    tools = {t.name: t for t in await mcp.list_tools()}
    assert tools["read_group"].annotations.readOnlyHint is True
    assert tools["read_group"].inputSchema["required"] == ["model"]


@patch("odoo_mcp_multi.cli.op_read_group")
def test_cli_read_group(mock_op):
    mock_op.return_value = {"groups": [], "count": 0}

    result = runner.invoke(
        main,
        ["read-group", "-m", "account.move", "-g", "state", "--aggregates", "amount:sum", "-l", "5", "-F", "csv"],
    )

    assert result.exit_code == 0
    mock_op.assert_called_once_with("account.move", "state", "amount:sum", "[]", "", "", 5, 0, "csv", None)


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------


def _profile(permissions):
    return OdooProfile(
        name="p", url="https://example.com", database="db", password=SecretStr("secret"), permissions=permissions
    )


@pytest.mark.parametrize("method", ["read_group", "formatted_read_group"])
def test_execute_kw_cannot_aggregate_what_the_profile_may_not_read(method):
    """Aggregating is reading: without search_read, execute_kw must not reopen it."""
    writer = _profile({"mode": "granular", "allowed_operations": ["execute_kw", "write"]})
    assert writer.is_execute_kw_allowed("account.move", method) is False

    reader = _profile({"mode": "granular", "allowed_operations": ["execute_kw", "search_read"]})
    assert reader.is_execute_kw_allowed("account.move", method) is True


@pytest.mark.parametrize("allowed, expected", [(["search_read"], True), (["search_count"], False)])
def test_read_group_follows_the_search_read_permission(tmp_path, monkeypatch, allowed, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    config_dir = tmp_path / ".config" / "odoo-mcp"
    config_dir.mkdir(parents=True)
    profile = {
        "name": "ro",
        "url": "http://127.0.0.1:9",
        "database": "demo",
        "user": "admin",
        "password": "admin",
        "permissions": {"mode": "granular", "allowed_operations": allowed},
    }
    (config_dir / "profiles.json").write_text(json.dumps({"default_profile": "ro", "profiles": {"ro": profile}}))

    with patch("odoo_mcp_multi.operations.create_client") as create_client:
        create_client.return_value = _client("19.0", [{"state": "draft", "__count": 1}])
        result = runner.invoke(main, ["read-group", "-m", "account.move", "-g", "state", "-p", "ro"])

    if expected:
        assert result.exit_code == 0
        assert json.loads(result.output)["count"] == 1
    else:
        assert result.exit_code == 1
        assert "Operation 'search_read' is not allowed for profile 'ro'" in result.output
        create_client.return_value.execute_kw.assert_not_called()
