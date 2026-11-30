"""read_group: totals and breakdowns computed by Odoo.

Covers the operation (which RPC it sends per server version and the shape of
the rows), the MCP tool, the CLI command and the permission rules: it is a
read, gated by ``search_read``, also when reached through execute_kw.
"""

import json
import re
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
                "__mcp_agg_0": 30.0,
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
            "fields": ["__mcp_agg_0:sum(amount)"],
            "groupby": ["partner_id"],
            "offset": 0,
            "limit": 80,
            "orderby": False,
            "lazy": False,
        },
    )
    assert result["groups"] == [{"partner_id": [7, "Azure"], "amount:sum": 30.0, "__count": 2}]


# --- Fake servers that aggregate like Odoo does --------------------------------
#
# Records are aggregated for real, so a request that Odoo would answer wrongly
# gives a wrong number here too. The legacy fake keys its aggregates by result
# name exactly as the read_group compatibility layer of 17.0/18.0 does
# (models.py, "annoted_aggregates"): two specs with the same name collapse
# into one. The modern fake returns only the aggregates it was asked for, as
# formatted_read_group does on 19.0/20.0.

RECORDS = [
    {"state": "draft", "partner_id": 7, "amount": 10.0},
    {"state": "draft", "partner_id": 8, "amount": 20.0},
    {"state": "posted", "partner_id": 7, "amount": 5.0},
]
REGEX_FIELD_AGG = re.compile(r"(\w+)(?::(\w+)(?:\((\w+)\))?)?")


def _aggregate(records, spec):
    if spec == "__count":
        return len(records)
    field_name, aggregator = spec.split(":")
    values = [r[field_name] for r in records]
    return {
        "sum": sum(values),
        "avg": sum(values) / len(values),
        "max": max(values),
        "min": min(values),
        "count": len(values),
        "count_distinct": len(set(values)),
    }[aggregator]


def _groups(groupby):
    keys = []
    for record in RECORDS:
        key = tuple(record[g] for g in groupby)
        if key not in keys:
            keys.append(key)
    return [(key, [r for r in RECORDS if tuple(r[g] for g in groupby) == key]) for key in keys]


def _fake_server(version):
    def execute_kw(model, method, args, kwargs):
        groupby = kwargs["groupby"]
        rows = []
        if method == "formatted_read_group":
            for key, records in _groups(groupby):
                row = dict(zip(groupby, key))
                row.update({spec: _aggregate(records, spec) for spec in kwargs["aggregates"]})
                rows.append(row)
            return rows
        assert method == "read_group"
        annoted = {"__count": "__count"}
        for spec in kwargs["fields"]:
            name, func, fname = REGEX_FIELD_AGG.match(spec).groups()
            annoted[name] = f"{fname}:{func}" if fname else f"{name}:{func}"
        for key, records in _groups(groupby):
            row = dict(zip(groupby, key))
            row.update({name: _aggregate(records, agg) for name, agg in annoted.items()})
            rows.append(row)
        return rows

    client = _client(version, [])
    client.execute_kw.side_effect = execute_kw
    return client


ALL_VERSIONS = ["17.0", "18.0+e", "19.0+e", "20.0"]


@pytest.mark.parametrize("version", ALL_VERSIONS)
@pytest.mark.parametrize("aggregates", ["amount:sum,amount:avg", "amount:avg,amount:sum"])
@patch("odoo_mcp_multi.operations._get_client")
def test_several_aggregates_of_one_field_keep_their_own_values(mock_get_client, aggregates, version):
    mock_get_client.return_value = _fake_server(version)

    grouped = op_read_group("account.move", "state", aggregates)
    total = op_read_group("account.move", "", aggregates)

    assert grouped["groups"] == [
        {"state": "draft", "amount:sum": 30.0, "amount:avg": 15.0, "__count": 2},
        {"state": "posted", "amount:sum": 5.0, "amount:avg": 5.0, "__count": 1},
    ]
    assert total["groups"] == [{"amount:sum": 35.0, "amount:avg": 35.0 / 3, "__count": 3}]
    assert list(grouped["groups"][0]) == ["state", *aggregates.split(","), "__count"]


@pytest.mark.parametrize("version", ALL_VERSIONS)
@patch("odoo_mcp_multi.operations._get_client")
def test_a_field_can_be_group_key_and_aggregate(mock_get_client, version):
    mock_get_client.return_value = _fake_server(version)

    result = op_read_group("account.move", "partner_id", "partner_id:count,amount:max")

    assert result["groups"] == [
        {"partner_id": 7, "partner_id:count": 2, "amount:max": 10.0, "__count": 2},
        {"partner_id": 8, "partner_id:count": 1, "amount:max": 20.0, "__count": 1},
    ]


@pytest.mark.parametrize("aggregates", ["amount:sum", "amount:sum,__count", "__count,amount:sum", ""])
@patch("odoo_mcp_multi.operations._get_client")
def test_every_version_returns_the_same_row_keys(mock_get_client, aggregates):
    """__count is the records per group; the envelope's count is the groups."""
    answers = {}
    for version in ALL_VERSIONS:
        mock_get_client.return_value = _fake_server(version)
        answers[version] = op_read_group("account.move", "state", aggregates)

    rows = [answer["groups"] for answer in answers.values()]
    assert all(r == rows[0] for r in rows), answers
    assert [g["__count"] for g in rows[0]] == [2, 1]
    assert {answer["count"] for answer in answers.values()} == {2}
    expected_keys = {"state", "__count"} | ({"amount:sum"} if aggregates else set())
    assert all(set(group) == expected_keys for group in rows[0])


@patch("odoo_mcp_multi.operations._get_client")
def test_modern_servers_are_asked_for_the_count(mock_get_client):
    client = _fake_server("19.0")
    mock_get_client.return_value = client

    op_read_group("account.move", "state", "amount:sum")

    assert client.execute_kw.call_args.args[3]["aggregates"] == ["amount:sum", "__count"]


@patch("odoo_mcp_multi.operations._get_client")
def test_legacy_aggregate_without_a_function_is_refused_before_the_rpc(mock_get_client):
    client = _fake_server("17.0")
    mock_get_client.return_value = client

    result = op_read_group("account.move", "state", "amount")

    assert result["success"] is False and "'field:agg'" in result["error"]
    client.execute_kw.assert_not_called()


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
