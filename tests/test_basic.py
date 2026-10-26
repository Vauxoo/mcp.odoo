import json
import re
from pathlib import Path

import odoo_mcp_multi
from odoo_mcp_multi import __version__, cli, config, server, utils


def test_imports():
    """Verify that all main modules can be imported successfully."""
    assert cli is not None
    assert server is not None
    assert config is not None
    assert utils is not None


def test_version():
    """Verify that the package has a version."""
    assert __version__ == "0.18.0"


REPO_ROOT = Path(__file__).parent.parent
# The installed package, not the checkout: CI deletes the checkout copy so the suite can only
# test the wheel, and reading the plugin from it also proves the wheel ships it.
PLUGIN_DIR = Path(odoo_mcp_multi.__file__).parent / "plugins" / "odoo-mcp"


def test_changelog_release_contract():
    """CHANGELOG must keep the headers the release automation depends on.

    bump-my-version rewrites the literal "## [Unreleased]" header at release
    time (see [tool.bumpversion.files] in pyproject.toml) and the
    release-notes CI job extracts the "## [<version>]" section as the GitLab
    Release description — losing either header silently breaks the next
    release or its announcement.
    """
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]" in changelog
    assert f"## [{__version__}]" in changelog


AGENT_PLUGINS_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
AGENT_PLUGINS_MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"


def test_antigravity_manifest_is_schema_compliant():
    """The packaged plugin.json allows only $schema, name and description.

    Antigravity's manifest schema is closed to any other key, so the same file
    still loads there; its `$schema` is a free string to Antigravity.
    """
    data = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert set(data) <= {"$schema", "name", "description"}
    assert data["name"] == PLUGIN_DIR.name
    assert re.fullmatch(r"[a-zA-Z0-9-_]+", data["name"])


def test_packaged_manifest_is_agent_plugins_v1():
    """Agent Plugins clients reject any other `$schema` value.

    Hermes Agent, VS Code, Cursor, Codex and OpenHands load a plugin only when
    its manifest declares exactly this identifier. No `version`: the package
    owns it, and `.claude-plugin/plugin.json` is the one manifest that mirrors it.
    """
    data = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert data["$schema"] == AGENT_PLUGINS_SCHEMA
    assert "version" not in data
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", data["name"])


def test_packaged_mcp_json_declares_the_server():
    """The packaged plugin ships its MCP server, as Agent Plugins v1 declares it.

    The wheel carries mcp.json next to plugin.json (read from the installed
    package, so this also proves the wheel ships it). The server is the same
    `odoo-mcp run` the Claude Code manifest registers: installing the plugin
    implies the package, so the console script is on PATH.
    """
    data = json.loads((PLUGIN_DIR / "mcp.json").read_text(encoding="utf-8"))
    assert set(data) == {"$schema", "mcpServers"}
    assert data["$schema"] == AGENT_PLUGINS_MCP_SCHEMA
    assert data["mcpServers"] == {"odoo": {"type": "stdio", "command": "odoo-mcp", "args": ["run"]}}

    claude = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    server = data["mcpServers"]["odoo"]
    assert {"command": server["command"], "args": server["args"]} == claude["mcpServers"]["odoo"]


def test_claude_plugin_manifest():
    """The root Claude Code manifest tracks __version__ and wires skills + MCP.

    The manifest lives at the repo root because the ai/marketplace catalog
    only discovers .claude-plugin/plugin.json there, and the generated
    entry installs the whole repo as the plugin root.
    """
    data = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert data["version"] == __version__
    assert data["name"] == PLUGIN_DIR.name

    # The skills override must point at the packaged skills so the pip
    # layout and the plugin layout stay a single source of truth.
    assert Path(data["skills"]) == Path("odoo_mcp_multi/plugins/odoo-mcp/skills")
    skills_dir = PLUGIN_DIR / "skills"
    bundled = [p.name for p in skills_dir.iterdir() if (p / "SKILL.md").exists()]
    assert len(bundled) >= 3

    # Installing the plugin also registers the MCP server via the
    # pip-installed CLI on PATH.
    assert data["mcpServers"]["odoo"] == {"command": "odoo-mcp", "args": ["run"]}
