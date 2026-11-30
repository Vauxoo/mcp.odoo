"""Click CLI for odoo-mcp-multi.

Provides commands for managing Odoo profiles and running the MCP server,
plus all Odoo data operations (search, write, create, etc.) mirroring
the MCP tool interface. Both interfaces share logic via operations.py.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import click

# Windows cp1252 consoles choke on Unicode glyphs — fall back to ASCII.
try:
    "\u2713\u2717".encode(sys.stdout.encoding or "utf-8")
    TICK, CROSS = "\u2713", "\u2717"
except (UnicodeEncodeError, LookupError):
    TICK, CROSS = "[OK]", "[FAIL]"

from odoo_mcp_multi import __version__
from odoo_mcp_multi.config import (
    OdooProfile,
    add_profile,
    build_ssl_verify,
    get_profile,
    list_profiles,
    remove_profile,
    resolve_profile,
    set_default_profile,
)
from odoo_mcp_multi.exceptions import OdooConnectionError
from odoo_mcp_multi.operations import (
    op_create,
    op_execute_kw,
    op_export_records,
    op_get_financial_report,
    op_get_version,
    op_import_records,
    op_list_fields,
    op_list_models,
    op_read_group,
    op_search_count,
    op_search_read,
    op_test_connection,
    op_unlink,
    op_write,
)
from odoo_mcp_multi.studio_export import op_studio_export
from odoo_mcp_multi.studio_export import resolution_error as studio_resolution_error


def _echo_pagination_header(data: dict) -> None:
    """Print pagination metadata as a comment line when available.

    Emits a single # line with record counts and continuation offsets —
    everything an agent needs to decide whether to paginate without
    parsing JSON.
    """
    parts = []
    total = data.get("total")
    if total is not None:
        shown = data.get("limit", "?")
        parts.append(f"{shown} of {total}")
    if data.get("has_more"):
        parts.append(f"has_more=true next_offset={data.get('next_offset', '?')}")
    if not parts:
        return
    click.echo(f"# {' | '.join(parts)}")


def _output(data) -> None:
    """Emit operation results in the format that was requested.

    Non-JSON formats (table, csv, html) are printed directly — no JSON
    wrapping. JSON format retains the full envelope. Errors go to stderr
    with exit code 1.
    """
    # Non-dict payloads (e.g. list from list_profiles) → straight JSON
    if not isinstance(data, dict):
        click.echo(json.dumps(data, indent=2, default=str, ensure_ascii=False))
        return

    if data.get("success") is False:
        click.echo(f"ERROR: {data.get('error', 'Unknown error')}", err=True)
        raise SystemExit(1)

    fmt = data.get("format")

    # String-based formats — print the payload as-is
    if fmt in ("table", "csv", "html") and "data" in data:
        _echo_pagination_header(data)
        click.echo(data["data"])
        return

    # Compact — headers + rows without envelope overhead
    if fmt == "compact" and "headers" in data:
        _echo_pagination_header(data)
        click.echo(
            json.dumps(
                {"headers": data["headers"], "rows": data["rows"]},
                default=str,
                ensure_ascii=False,
            )
        )
        return

    # Everything else: json-format envelopes, write/create results, etc.
    click.echo(json.dumps(data, indent=2, default=str, ensure_ascii=False))


@click.group()
@click.version_option(version=__version__, prog_name="odoo-mcp")
def main() -> None:
    """MCP Server for connecting Claude/Cursor to multiple Odoo instances.

    Use 'odoo-mcp add-profile' to configure an Odoo instance,
    then 'odoo-mcp run' to start the MCP server.

    All Odoo data commands (search-read, write, create, etc.) are also
    available directly from the CLI.
    """
    pass


# ---------------------------------------------------------------------------
# Profile management commands
# ---------------------------------------------------------------------------


def _prompt_wizard_credential(
    user: str | None,
    password: str | None,
    api_key: str | None,
    protocol: str,
) -> tuple[str | None, str | None, str | None]:
    """Prompt for missing username and credentials in interactive TTY wizard."""
    if password or api_key:
        return user, password, api_key

    if not sys.stdin.isatty():
        click.secho(
            f"{CROSS} Provide either --password (legacy) or --api-key (Odoo 19+).",
            fg="red",
        )
        raise SystemExit(1)

    if protocol == "json2s":
        api_val = click.prompt("API key (Odoo 19+ Bearer token)", hide_input=True)
        return user, None, api_val

    # For auto/legacy protocols, prompt for username if not provided
    if not user:
        user = click.prompt("Odoo username (leave empty for API Key auth >19.0)", default="", show_default=False)

    # Prompt for credential
    cred_prompt = "Password" if user else "Password (or API key for Odoo 19+)"
    cred_val = click.prompt(cred_prompt, hide_input=True)

    if user:
        return user, cred_val, None

    return None, None, cred_val


@main.command("add-profile")
@click.option("--name", prompt="Profile name", help="Unique identifier (e.g., 'prod', 'staging')")
@click.option("--url", prompt="Odoo URL", help="Instance URL (e.g., 'https://odoo.example.com')")
@click.option("--database", prompt="Database name", help="Odoo database name")
@click.option("--user", default=None, help="Odoo username (legacy auth, Odoo < 19)")
@click.option("--password", default=None, hide_input=True, help="Odoo password (legacy auth, Odoo < 19)")
@click.option("--api-key", "api_key", default=None, help="API key for Odoo 19+ Bearer auth (/json/2)")
@click.option("--protocol", default="auto", help="RPC protocol: auto, json2s, jsonrpcs, xmlrpcs (default: auto)")
@click.option("--verify/--no-verify", "verify", default=True, help="Verify SSL certificates (default: True)")
@click.option(
    "--ca-bundle",
    "ca_bundle",
    default=None,
    type=click.Path(exists=True, dir_okay=False, resolve_path=True),
    help="PEM file with the CA(s) to trust for this profile (e.g. a corporate TLS proxy's CA)",
)
@click.option(
    "--ssl-strict/--no-ssl-strict",
    "ssl_strict",
    default=True,
    help="Keep Python's strict X.509 checks; --no-ssl-strict accepts a CA whose basicConstraints is not critical",
)
@click.option("--default", "set_default", is_flag=True, help="Set as default profile")
@click.option("--test/--no-test", "test_connection", default=True, help="Test connection before saving")
def cmd_add_profile(
    name: str,
    url: str,
    database: str,
    user: str | None,
    password: str | None,
    api_key: str | None,
    protocol: str,
    verify: bool,
    ca_bundle: str | None,
    ssl_strict: bool,
    set_default: bool,
    test_connection: bool,
) -> None:
    """Add a new Odoo profile with credentials."""
    user, password, api_key = _prompt_wizard_credential(user, password, api_key, protocol)

    if test_connection:
        click.echo(f"Testing connection to {url}...")
        res = op_test_connection(
            url=url,
            database=database,
            user=user or "",
            password=password or "",
            api_key=api_key or "",
            protocol=protocol if protocol != "auto" else None,
            verify=build_ssl_verify(verify, ca_bundle, ssl_strict),
        )
        if res.get("success") is False:
            click.secho(f"{CROSS} Connection test failed: {res.get('error')}", fg="red")
            if not click.confirm("Save profile anyway?"):
                return
        else:
            uid_info = f"Authenticated as UID {res['uid']}" if "uid" in res else "Server reachable"
            click.secho(f"{TICK} Connection successful! {uid_info}", fg="green")
            # Auto-migrate password -> api_key if server was detected as Odoo 19+ (JSON2S)
            if res.get("protocol") == "json2s" and password and not api_key:
                api_key, password = password, None

    profile = OdooProfile(
        name=name,
        url=url,
        database=database,
        user=user or "",
        password=password if password else None,
        api_key=api_key if api_key else None,
        protocol=protocol,
        verify=verify,
        ca_bundle=ca_bundle,
        ssl_strict=ssl_strict,
    )
    add_profile(profile, set_default=set_default)
    auth_method = f"api_key ({protocol})" if api_key else "password"
    click.secho(f"{TICK} Profile '{name}' saved successfully! [auth: {auth_method}]", fg="green")

    if set_default:
        click.echo("  Set as default profile.")


@main.command("list-profiles")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def cmd_list_profiles(as_json: bool) -> None:
    """List all configured Odoo profiles."""
    profiles = list_profiles()

    if not profiles:
        click.echo("No profiles configured. Use 'odoo-mcp add-profile' to add one.")
        return

    if as_json:
        _output(profiles)
        return

    click.echo("\nConfigured Profiles:")
    click.echo("-" * 60)

    for p in profiles:
        default_marker = " (default)" if p["is_default"] else ""
        auth_display = p.get("auth", "unknown")
        click.echo(f"  {p['name']}{default_marker}")
        click.echo(f"    URL:      {p['url']}")
        click.echo(f"    Database: {p['database']}")
        click.echo(f"    Auth:     {auth_display}")
        click.echo(f"    Verify:   {p.get('verify', True)}")
        if p.get("ca_bundle"):
            click.echo(f"    CA:       {p['ca_bundle']}")
        if p.get("ssl_strict") is False:
            click.echo("    Strict:   False")
        if p.get("user"):
            click.echo(f"    User:     {p['user']}")
        click.echo()


@main.command("remove-profile")
@click.argument("name")
@click.option("--force", "-f", is_flag=True, help="Skip confirmation")
def cmd_remove_profile(name: str, force: bool) -> None:
    """Remove a profile by name."""
    if not force:
        if not click.confirm(f"Remove profile '{name}'?"):
            return

    if remove_profile(name):
        click.secho(f"{TICK} Profile '{name}' removed.", fg="green")
    else:
        click.secho(f"{CROSS} Profile '{name}' not found.", fg="red")
        sys.exit(1)


@main.command("set-default")
@click.argument("name")
def cmd_set_default(name: str) -> None:
    """Set the default profile."""
    if set_default_profile(name):
        click.secho(f"{TICK} Default profile set to '{name}'.", fg="green")
    else:
        click.secho(f"{CROSS} Profile '{name}' not found.", fg="red")
        sys.exit(1)


def _resolve_secret(new_value: str | None, existing_secret) -> str | None:
    """Resolve a secret field for edit-profile updates.

    Handles three cases: interactive prompt (__PROMPT__), explicit new
    value, or preserving the existing secret unchanged.
    """
    if new_value == "__PROMPT__":
        return click.prompt("New value", hide_input=True)
    if new_value:
        return new_value
    if existing_secret is not None:
        return existing_secret.get_secret_value()
    return None


@main.command("edit-profile")
@click.argument("name")
@click.option("--new-name", default=None, help="Rename the profile")
@click.option("--url", default=None, help="New Odoo URL")
@click.option("--database", default=None, help="New database name")
@click.option("--user", default=None, help="New username")
@click.option(
    "--password",
    is_flag=False,
    flag_value="__PROMPT__",
    default=None,
    help="New password (prompts if flag used without value)",
)
@click.option(
    "--api-key",
    "api_key",
    is_flag=False,
    flag_value="__PROMPT__",
    default=None,
    help="New API key for Odoo 19+ (prompts if flag used without value)",
)
@click.option(
    "--verify/--no-verify",
    "verify",
    default=None,
    help="Update SSL certificate verification setting",
)
@click.option(
    "--ca-bundle",
    "ca_bundle",
    default=None,
    type=click.Path(exists=True, dir_okay=False, resolve_path=True),
    help="PEM file with the CA(s) to trust for this profile (e.g. a corporate TLS proxy's CA)",
)
@click.option("--clear-ca-bundle", is_flag=True, default=False, help="Go back to the default trust store")
@click.option(
    "--ssl-strict/--no-ssl-strict",
    "ssl_strict",
    default=None,
    help="Update Python's strict X.509 checks setting",
)
@click.option("--test", "test_connection", is_flag=True, default=False, help="Test connection after editing")
def cmd_edit_profile(
    name: str,
    new_name: str,
    url: str,
    database: str,
    user: str,
    password: str,
    api_key: str,
    verify: bool | None,
    ca_bundle: str | None,
    clear_ca_bundle: bool,
    ssl_strict: bool | None,
    test_connection: bool,
) -> None:
    """Edit an existing profile.

    Only the specified fields will be updated. Use --new-name to rename,
    --password or --api-key (with or without a value) to be prompted
    for new credentials.

    Examples:
        odoo-mcp edit-profile prod --url https://new-url.com
        odoo-mcp edit-profile staging --user admin --password
        odoo-mcp edit-profile prod19 --api-key
        odoo-mcp edit-profile old-name --new-name better-name
        odoo-mcp edit-profile prod --ca-bundle ~/certs/corporate-ca.pem
    """
    existing = get_profile(name)
    if existing is None:
        click.secho(f"{CROSS} Profile '{name}' not found.", fg="red")
        sys.exit(1)

    new_url = url if url else existing.url
    new_database = database if database else existing.database
    new_user = user if user else existing.user
    new_verify = verify if verify is not None else existing.verify
    new_ca_bundle = None if clear_ca_bundle else (ca_bundle or existing.ca_bundle)
    new_ssl_strict = ssl_strict if ssl_strict is not None else existing.ssl_strict

    new_password = _resolve_secret(password, existing.password)
    new_api_key = _resolve_secret(api_key, existing.api_key)

    if not new_password and not new_api_key:
        click.secho(f"{CROSS} Profile must have either a password or an api_key.", fg="red")
        sys.exit(1)

    if test_connection:
        click.echo(f"Testing connection to {new_url}...")
        ssl_verify = build_ssl_verify(new_verify, new_ca_bundle, new_ssl_strict)
        try:
            if new_api_key and not new_password:
                from odoo_mcp_multi.parsers import normalize_url
                from odoo_mcp_multi.version import get_server_version

                info = get_server_version(normalize_url(new_url), verify=ssl_verify)
                ver = (info or {}).get("server_version", "unknown")
                click.secho(f"{TICK} Server reachable! Odoo {ver}", fg="green")
            else:
                result = op_test_connection(
                    url=new_url, database=new_database, user=new_user, password=new_password or "", verify=ssl_verify
                )
                if result.get("success") is False:
                    click.secho(f"{CROSS} Connection test failed: {result['error']}", fg="red")
                    if not click.confirm("Save changes anyway?"):
                        return
                else:
                    click.secho(
                        f"{TICK} Connection successful! Authenticated as UID {result['uid']}",
                        fg="green",
                    )
        except OdooConnectionError as e:
            click.secho(f"{CROSS} Connection failed: {e}", fg="red")
            if not click.confirm("Save changes anyway?"):
                return

    effective_name = new_name if new_name and new_name != name else name

    updated_profile = OdooProfile(
        name=effective_name,
        url=new_url,
        database=new_database,
        user=new_user,
        password=new_password if new_password else None,
        api_key=new_api_key if new_api_key else None,
        protocol=existing.protocol,
        verify=new_verify,
        ca_bundle=new_ca_bundle,
        ssl_strict=new_ssl_strict,
        permissions=existing.permissions,
    )
    add_profile(updated_profile, set_default=False)

    # When renaming, remove the old profile key
    if effective_name != name:
        remove_profile(name)

    click.secho(f"{TICK} Profile '{effective_name}' updated successfully!", fg="green")


@main.command("test")
@click.option("--profile", "-p", default=None, help="Profile name to use (default: default profile)")
def cmd_test(profile: str) -> None:
    """Test connection to an Odoo instance."""
    odoo_profile = get_profile(profile)

    if odoo_profile is None and profile:
        click.secho(f"{CROSS} Profile '{profile}' not found.", fg="red")
        sys.exit(1)

    if odoo_profile is None:
        click.secho(f"{CROSS} No default profile configured. Use 'odoo-mcp add-profile' first.", fg="red")
        sys.exit(1)

    click.echo(f"Testing connection to {odoo_profile.url}...")

    try:
        _test_profile_connection(odoo_profile)
    except OdooConnectionError as e:
        click.secho(f"{CROSS} Connection failed: {e}", fg="red")
        sys.exit(1)


def _test_profile_connection(odoo_profile) -> None:
    """Run the appropriate connectivity test based on the profile's auth mode.

    Extracted to keep cmd_test focused on CLI concerns (exit codes, messages)
    while this helper owns the protocol branching.
    """
    # api_key-only profiles (Odoo 19+ JSON-2): no UID, just version probe
    if odoo_profile.api_key and not odoo_profile.password:
        from odoo_mcp_multi.parsers import normalize_url
        from odoo_mcp_multi.version import get_server_version

        info = get_server_version(normalize_url(odoo_profile.url), verify=odoo_profile.ssl_verify())
        if info is None:
            raise OdooConnectionError("Could not reach server (no version info)")
        ver = info.get("server_version", info.get("version", "unknown"))
        click.secho(f"{TICK} Server reachable! Odoo {ver} [auth: api_key / JSON-2]", fg="green")
        click.echo("  Protocol: json2s")
        return

    # Legacy password auth — full authenticate round-trip
    result = op_test_connection(
        url=odoo_profile.url,
        database=odoo_profile.database,
        user=odoo_profile.user,
        password=odoo_profile.password,
        protocol=odoo_profile.protocol,
        verify=odoo_profile.ssl_verify(),
    )
    if result.get("success") is False:
        click.secho(f"{CROSS} Connection test failed: {result['error']}", fg="red")
        sys.exit(1)

    click.secho(f"{TICK} Connection successful! Authenticated as UID {result['uid']}", fg="green")
    click.echo(f"  Server version: {result['server_version']}")
    click.echo(f"  Protocol: {result['protocol']}")


@main.command("run")
@click.option("--profile", "-p", default=None, help="Fallback profile name to use (default: default profile)")
def cmd_run(profile: str) -> None:
    """Start the MCP server.

    Starts the MCP server using stdio transport for communication with Claude/Cursor.
    If a profile is provided (or a default exists), it will be used as the fallback
    when tool calls don't specify a target profile.
    """
    from odoo_mcp_multi.server import _set_fallback_ref, run_server, set_profile

    # Attempt to load the profile (this will return None if no profile exists or name is wrong)
    odoo_profile = get_profile(profile)

    if profile and odoo_profile is None:
        # The user explicitly asked for a profile that doesn't exist
        click.secho(f"{CROSS} Profile '{profile}' not found.", fg="red", err=True)
        sys.exit(1)

    if odoo_profile:
        # Set the fallback profile for the server
        set_profile(odoo_profile)
        _set_fallback_ref(odoo_profile)
        click.echo(f"Starting MCP server with fallback profile '{odoo_profile.name}'...", err=True)
        click.echo(f"  URL: {odoo_profile.url}", err=True)
        click.echo(f"  Database: {odoo_profile.database}", err=True)
        click.echo(f"  User: {odoo_profile.user}", err=True)
    else:
        # No explicit or default profile, start anyway for dynamic resolution
        click.echo("Starting MCP server without a fallback profile.", err=True)
        click.echo("Tools MUST specify a 'profile' argument to execute actions.", err=True)

    # Run the server
    run_server()


@main.command("serve")
@click.option("--host", default="127.0.0.1", show_default=True, help="Address to bind.")
@click.option("--port", default=5010, show_default=True, type=int, help="Port to bind.")
@click.option("--path", default="/mcp", show_default=True, help="Path the MCP endpoint is served on.")
@click.option(
    "--public-url",
    default=None,
    help="The exact URL users paste into their MCP client, e.g. https://odoo-mcp.example.com/mcp. "
    "Required with --auth oauth.",
)
@click.option(
    "--auth",
    type=click.Choice(["oauth", "local"]),
    default="oauth",
    show_default=True,
    help="oauth: remote users sign in with their own Odoo credentials. "
    "local: no authentication, loopback only, tools use this machine's profiles.json.",
)
@click.option("--profile", "-p", default=None, help="With --auth local: fallback profile (default: default profile).")
@click.option("--rotate-token", is_flag=True, help="With --auth local: replace the bearer token before starting.")
@click.option("--json-response/--sse-response", default=True, show_default=True, help="Response encoding.")
@click.option("--stateless/--stateful", default=True, show_default=True, help="MCP session handling.")
@click.option("--state-db", default=None, type=click.Path(), help="Path to the authorization state database.")
@click.option("--secret-key-file", default=None, type=click.Path(), help="Path to the credential encryption key.")
@click.option("--access-token-ttl", default=3600, show_default=True, type=int, help="Access token lifetime (s).")
@click.option("--refresh-token-ttl", default=2592000, show_default=True, type=int, help="Refresh token lifetime (s).")
@click.option("--odoo-timeout", default=60, show_default=True, type=int, help="Per-call Odoo RPC timeout (s).")
@click.option("--max-concurrency", default=32, show_default=True, type=int, help="Concurrent Odoo calls.")
@click.option(
    "--allowed-odoo-host",
    "allowed_odoo_hosts",
    multiple=True,
    help="Restrict which Odoo hosts the consent form may contact. Repeatable.",
)
@click.option(
    "--log-level",
    default="INFO",
    show_default=True,
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
)
def cmd_serve(
    host: str,
    port: int,
    path: str,
    public_url: str,
    auth: str,
    profile: str,
    rotate_token: bool,
    json_response: bool,
    stateless: bool,
    state_db: str,
    secret_key_file: str,
    access_token_ttl: int,
    refresh_token_ttl: int,
    odoo_timeout: int,
    max_concurrency: int,
    allowed_odoo_hosts: tuple,
    log_level: str,
) -> None:
    """Serve the MCP tools over Streamable HTTP.

    With --auth oauth (default) an embedded OAuth 2.1 authorization server
    asks each user for their own Odoo credentials on a consent page, and every
    tool call runs as that Odoo user; the host's profiles.json is not used.

    With --auth local one process serves every MCP client on this machine
    with the local profiles.json, instead of one `run` process per client.
    It binds loopback only and has no authentication, so use it on
    single-user workstations; on shared hosts keep `run` (stdio).
    """
    from pathlib import Path

    from odoo_mcp_multi.http.settings import ConfigError, HttpServeConfig

    try:
        import uvicorn
    except ImportError:
        click.secho(
            f"{CROSS} HTTP mode needs uvicorn. Install it with: pip install 'odoo-mcp-multi[http]'",
            fg="red",
            err=True,
        )
        sys.exit(1)

    try:
        config = HttpServeConfig(
            host=host,
            port=port,
            path=path,
            public_url=public_url,
            auth_enabled=auth == "oauth",
            json_response=json_response,
            stateless=stateless,
            state_db=Path(state_db) if state_db else None,
            secret_key_file=Path(secret_key_file) if secret_key_file else None,
            access_token_ttl=access_token_ttl,
            refresh_token_ttl=refresh_token_ttl,
            odoo_timeout=odoo_timeout,
            max_concurrency=max_concurrency,
            allowed_odoo_hosts=tuple(allowed_odoo_hosts),
            log_level=log_level,
        )
        config.validate_runtime()
    except ConfigError as exc:
        click.secho(f"{CROSS} {exc}", fg="red", err=True)
        sys.exit(2)

    if (profile or rotate_token) and config.auth_enabled:
        click.secho(f"{CROSS} --profile and --rotate-token only apply to --auth local.", fg="red", err=True)
        sys.exit(2)

    from odoo_mcp_multi.http.app import build_http_app

    if not config.auth_enabled:
        from odoo_mcp_multi.server import _set_fallback_ref, set_profile

        odoo_profile = get_profile(profile)
        if profile and odoo_profile is None:
            click.secho(f"{CROSS} Profile '{profile}' not found.", fg="red", err=True)
            sys.exit(1)
        if odoo_profile:
            set_profile(odoo_profile)
            _set_fallback_ref(odoo_profile)
            click.echo(f"Fallback profile: '{odoo_profile.name}'", err=True)

    try:
        app = build_http_app(config, rotate_local_token=rotate_token)
    except ConfigError as exc:
        click.secho(f"{CROSS} {exc}", fg="red", err=True)
        sys.exit(2)

    click.echo(f"Serving MCP on http://{config.host}:{config.port}{config.path}", err=True)
    if config.auth_enabled:
        click.echo(f"  Public URL:  {config.resource_url}", err=True)
        click.echo(f"  Issuer:      {config.issuer_url}", err=True)
        click.echo(f"  Consent:     {config.login_url}", err=True)
        click.echo(f"  State DB:    {config.state_db}", err=True)
    else:
        url = f"http://{config.host}:{config.port}{config.path}"
        click.echo(f"  Token file:  {config.local_token_file} (every request needs it as a bearer token)", err=True)
        click.echo(
            f"  Client:      claude mcp add -s user --transport http odoo {url} "
            f'--header "Authorization: Bearer $(cat {config.local_token_file})"',
            err=True,
        )
    if config.allowed_odoo_hosts:
        click.echo(f"  Odoo hosts:  {', '.join(config.allowed_odoo_hosts)}", err=True)

    uvicorn.run(app, host=config.host, port=config.port, log_level=config.log_level.lower())


# ---------------------------------------------------------------------------
# service: run `serve --auth local` as a systemd user unit (Linux)
# ---------------------------------------------------------------------------


@main.group("service")
def cmd_service() -> None:
    """Run `serve --auth local` as a background service (Linux, systemd user unit)."""


@cmd_service.command("install")
@click.option("--port", default=5010, show_default=True, type=int, help="Port to serve on.")
@click.option("--host", default="127.0.0.1", show_default=True, help="Loopback address to bind.")
@click.option("--profile", "-p", default=None, help="Fallback profile (default: default profile).")
@click.option(
    "--uvx-from",
    default=None,
    help="uvx installs only: package spec the service runs (default: this exact version from PyPI).",
)
@click.option("--no-start", is_flag=True, help="Write and enable the unit without starting it.")
@click.option("--dry-run", is_flag=True, help="Print the unit and change nothing (systemd not required).")
def cmd_service_install(port: int, host: str, profile: str, uvx_from: str, no_start: bool, dry_run: bool) -> None:
    """Install (or reinstall and restart) the service.

    What the unit runs depends on how odoo-mcp-multi was installed: the
    interpreter of a pip, pipx or uv tool environment, or `uvx --from` for
    uvx, whose cached environment may be pruned at any time. Run it again
    after `odoo-mcp upgrade` to restart the service on the new version.
    """
    from odoo_mcp_multi import service
    from odoo_mcp_multi.http.settings import ConfigError, HttpServeConfig, load_local_token

    try:
        service.check_platform()
        config = HttpServeConfig(host=host, port=port, auth_enabled=False)
        config.validate_runtime()
        if profile and get_profile(profile) is None:
            raise service.ServiceError(f"Profile '{profile}' not found.")
        context = _detect_install_context()
        serve_args = ["serve", "--auth", "local", "--host", host, "--port", str(port)]
        serve_args += ["--profile", profile] if profile else []
        command = service.exec_start(context, serve_args, uvx_from or f"{PACKAGE_NAME}=={__version__}")
        unit_text = service.render_unit(command, context, service.working_directory(context))
        if dry_run:
            click.echo(unit_text, nl=False)
            return
        service.require_systemctl()
        token_file = config.local_token_file
        load_local_token(token_file)
        path = service.install(unit_text, host, port, start=not no_start)
    except (service.ServiceError, ConfigError) as exc:
        click.secho(f"{CROSS} {exc}", fg="red", err=True)
        sys.exit(1)

    url = f"http://{host}:{port}/mcp"
    state = "enabled (not started)" if no_start else f"running on {url}"
    click.secho(f"{TICK} {service.UNIT_NAME} installed for a {context} install, {state}", fg="green")
    click.echo(f"  Unit: {path}")
    click.echo(f"  Runs: {' '.join(command)}")
    if context == "editable":
        click.echo("  This is an editable install: the service runs your checkout as it is on disk.")
    click.echo("  Register the client:")
    click.echo(
        f'    claude mcp add -s user --transport http odoo {url} --header "Authorization: Bearer $(cat {token_file})"'
    )
    click.echo("  User services stop at logout; to keep it running: loginctl enable-linger $USER")


@cmd_service.command("uninstall")
def cmd_service_uninstall() -> None:
    """Stop, disable and remove the service. The local token is kept."""
    from odoo_mcp_multi import service

    try:
        service.check_platform()
        service.require_systemctl()
        path = service.uninstall()
    except service.ServiceError as exc:
        click.secho(f"{CROSS} {exc}", fg="red", err=True)
        sys.exit(1)
    if path is None:
        click.echo(f"{service.UNIT_NAME} is not installed.")
        return
    click.secho(f"{TICK} Removed {path}", fg="green")


@cmd_service.command("status")
def cmd_service_status() -> None:
    """Show the unit and what systemd reports about it."""
    from odoo_mcp_multi import service

    try:
        service.check_platform()
        service.require_systemctl()
    except service.ServiceError as exc:
        click.secho(f"{CROSS} {exc}", fg="red", err=True)
        sys.exit(1)
    path = service.unit_path()
    if not path.exists():
        click.echo(f"{service.UNIT_NAME} is not installed. Run `odoo-mcp service install`.")
        sys.exit(3)
    click.echo(f"Unit: {path}")
    result = service.systemctl("status", "--no-pager", service.UNIT_NAME)
    click.echo((result.stdout or result.stderr).rstrip())
    sys.exit(result.returncode)


# ---------------------------------------------------------------------------
# HTTP mode operations (inspect and revoke what `serve` has issued)
# ---------------------------------------------------------------------------


def _open_store(state_db: str, secret_key_file: str):
    """Open the authorization store the same way `serve` would."""
    from pathlib import Path

    from odoo_mcp_multi.http.crypto import CredentialCipher
    from odoo_mcp_multi.http.settings import HttpServeConfig
    from odoo_mcp_multi.http.store import AuthStore

    config = HttpServeConfig(
        auth_enabled=False,
        state_db=Path(state_db) if state_db else None,
        secret_key_file=Path(secret_key_file) if secret_key_file else None,
    )
    return AuthStore(config.state_db, CredentialCipher.from_file(config.secret_key_file))


def _store_options(func):
    """Shared --state-db / --secret-key-file options for the http group."""
    func = click.option("--secret-key-file", default=None, type=click.Path(), help="Encryption key path.")(func)
    func = click.option("--state-db", default=None, type=click.Path(), help="State database path.")(func)
    return func


@main.group("http")
def cmd_http() -> None:
    """Inspect and revoke what the HTTP server has issued."""


@cmd_http.command("clients")
@_store_options
def cmd_http_clients(state_db: str, secret_key_file: str) -> None:
    """List OAuth clients that registered with this server."""
    store = _open_store(state_db, secret_key_file)
    clients = store.list_clients()
    if not clients:
        click.echo("No registered clients.")
        return
    for row in clients:
        click.echo(f"{row['client_id']}  {row['client_name'] or '(unnamed)'}")


@cmd_http.command("grants")
@_store_options
def cmd_http_grants(state_db: str, secret_key_file: str) -> None:
    """List active grants and the Odoo accounts behind them."""
    store = _open_store(state_db, secret_key_file)
    grants = store.list_grants()
    if not grants:
        click.echo("No active grants.")
        return
    for row in grants:
        click.echo(
            f"{row['grant_id']}  {row['odoo_login']}@{row['odoo_db']}  {row['odoo_url']}  "
            f"tokens={row['access_tokens']}"
        )


@cmd_http.command("revoke")
@click.argument("grant_id", required=False)
@click.option("--all", "revoke_all", is_flag=True, help="Revoke every grant.")
@_store_options
def cmd_http_revoke(grant_id: str, revoke_all: bool, state_db: str, secret_key_file: str) -> None:
    """Revoke a grant, deleting its tokens and stored Odoo credentials."""
    store = _open_store(state_db, secret_key_file)
    if revoke_all:
        targets = [row["grant_id"] for row in store.list_grants()]
    elif grant_id:
        targets = [grant_id]
    else:
        click.secho(f"{CROSS} Pass a GRANT_ID or --all.", fg="red", err=True)
        sys.exit(1)

    revoked = sum(1 for target in targets if store.revoke_grant(target))
    click.secho(f"{TICK} Revoked {revoked} grant(s).", fg="green")


@cmd_http.command("purge")
@_store_options
def cmd_http_purge(state_db: str, secret_key_file: str) -> None:
    """Delete expired transactions, codes and tokens."""
    store = _open_store(state_db, secret_key_file)
    counts = store.purge_expired()
    for table, count in counts.items():
        click.echo(f"{table}: {count} removed")


# ---------------------------------------------------------------------------
# Odoo data operation commands (mirroring MCP tools)
# ---------------------------------------------------------------------------


@main.command("search-read")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--domain", "-d", default="[]", help="Search domain as string (e.g., \"[('name','ilike','John')]\")")
@click.option("--fields", "-f", default="", help="Comma-separated field names (e.g., 'name,email,phone')")
@click.option("--limit", "-l", default=25, type=int, help="Maximum number of records (default: 25)")
@click.option("--offset", default=0, type=int, help="Number of records to skip (default: 0)")
@click.option("--order", default="", help="Sort order (e.g., 'name asc, id desc')")
@click.option(
    "--format",
    "-F",
    "fmt",
    default="json",
    type=click.Choice(["json", "compact", "table", "html", "csv"], case_sensitive=False),
    help="Output format: json (default), compact, table, html, or csv",
)
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_search_read(model, domain, fields, limit, offset, order, fmt, profile) -> None:
    """Search and read records from an Odoo model."""
    _output(op_search_read(model, domain, fields, limit, offset, order, fmt, profile))


@main.command("search-count")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--domain", "-d", default="[]", help="Search domain as string (e.g., \"[('name','ilike','John')]\")")
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_search_count(model, domain, profile) -> None:
    """Count records matching a domain without fetching data."""
    _output(op_search_count(model, domain, profile))


@main.command("read-group")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'account.move')")
@click.option("--groupby", "-g", default="", help="Comma-separated groupby specs (e.g., 'partner_id,date:month')")
@click.option(
    "--aggregates",
    default="__count",
    help="Comma-separated aggregates as field:agg and/or __count (e.g., 'amount_total:sum,__count')",
)
@click.option("--domain", "-d", default="[]", help="Search domain as string (e.g., \"[('state','=','posted')]\")")
@click.option(
    "--having", default="", help="Domain over the aggregates, Odoo 19+ (e.g., \"[('amount_total:sum','>',1000)]\")"
)
@click.option("--order", default="", help="Sort order (e.g., 'amount_total:sum desc')")
@click.option("--limit", "-l", default=80, type=int, help="Maximum number of groups (default: 80)")
@click.option("--offset", default=0, type=int, help="Number of groups to skip")
@click.option(
    "--format",
    "-F",
    "fmt",
    default="json",
    type=click.Choice(["json", "compact", "table", "html", "csv"], case_sensitive=False),
    help="Output format: json (default), compact, table, html, or csv",
)
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_read_group(model, groupby, aggregates, domain, having, order, limit, offset, fmt, profile) -> None:
    """Group records and compute aggregates without reading the records."""
    _output(op_read_group(model, groupby, aggregates, domain, having, order, limit, offset, fmt, profile))


@main.command("write")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--ids", "-i", required=True, help="Record IDs as JSON array or comma-separated (e.g., '1,2,3')")
@click.option("--values", "-v", required=True, help="Field values as JSON object")
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_write(model, ids, values, profile) -> None:
    """Update existing records in Odoo."""
    _output(op_write(model, ids, values, profile))


@main.command("unlink")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--ids", "-i", required=True, help="Record IDs as JSON array or comma-separated (e.g., '1,2,3')")
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_unlink(model, ids, profile) -> None:
    """Delete records from an Odoo model."""
    _output(op_unlink(model, ids, profile))


@main.command("create")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--values", "-v", required=True, help="Field values as JSON object")
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_create(model, values, profile) -> None:
    """Create a new record in Odoo."""
    _output(op_create(model, values, profile))


@main.command("export-records")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--domain", "-d", default="[]", help="Search domain as string")
@click.option("--fields", "-f", default="id,name", help="Comma-separated field names (e.g., 'id,name,country_id/id')")
@click.option("--limit", "-l", default=500, type=int, help="Maximum number of records to export (default: 500)")
@click.option("--offset", default=0, type=int, help="Number of records to skip for pagination (default: 0)")
@click.option(
    "--format",
    "-F",
    "fmt",
    default="json",
    type=click.Choice(["json", "compact", "table", "html", "csv"], case_sensitive=False),
    help="Output format: json (default), compact, table, html, or csv",
)
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_export_records(model, domain, fields, limit, offset, fmt, profile) -> None:
    """Export records using native export_data."""
    _output(op_export_records(model, domain, fields, limit, offset, fmt, profile))


@main.command("import-records")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--fields", "-f", required=True, help="Comma-separated field names (e.g., 'id,name')")
@click.option("--rows", "-r", required=True, help="JSON array of dictionaries with import data")
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_import_records(model, fields, rows, profile) -> None:
    """Import records using native load."""
    _output(op_import_records(model, fields, rows, profile))


@main.command("execute-kw")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option("--method", required=True, help="Method name to execute (e.g., 'action_confirm')")
@click.option("--args", "-a", default="[]", help="Positional args as JSON array (e.g., '[[42]]')")
@click.option("--kwargs", "-k", default="{}", help="Keyword args as JSON object")
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_execute_kw(model, method, args, kwargs, profile) -> None:
    """Execute any method on an Odoo model."""
    _output(op_execute_kw(model, method, args, kwargs, profile))


@main.command("get-version")
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_get_version(profile) -> None:
    """Get the Odoo server version information."""
    _output(op_get_version(profile))


@main.command("list-models")
@click.option("--search", "-s", default="", help="Search term to filter model names")
@click.option(
    "--format",
    "-F",
    "fmt",
    default="json",
    type=click.Choice(["json", "compact", "table", "html", "csv"], case_sensitive=False),
    help="Output format: json (default), compact, table, html, or csv",
)
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_list_models(search, fmt, profile) -> None:
    """List available models in the Odoo instance."""
    _output(op_list_models(search, fmt, profile))


@main.command("list-fields")
@click.option("--model", "-m", required=True, help="Model name (e.g., 'res.partner')")
@click.option(
    "--format",
    "-F",
    "fmt",
    default="json",
    type=click.Choice(["json", "compact", "table", "html", "csv"], case_sensitive=False),
    help="Output format: json (default), compact, table, html, or csv",
)
@click.option("--profile", "-p", default=None, help="Profile name to use")
def cmd_list_fields(model, fmt, profile) -> None:
    """List all fields of an Odoo model."""
    _output(op_list_fields(model, format=fmt, profile=profile))


# ---------------------------------------------------------------------------
# Plugins & Skills management commands
# ---------------------------------------------------------------------------

# "agents" is the cross-agent standard location (agentskills.io), read
# natively by Codex, AGY, OpenCode, Kimi and Hermes. "antigravity" and
# its alias "agy" install the full plugin (manifest + skills) into the
# Antigravity plugin directory (recognized by AGY, AGY CLI and AGY IDE).
AGENT_DIRS = {
    "agents": "~/.agents/skills",
    "antigravity": "~/.gemini/config/plugins",
    "agy": "~/.gemini/config/plugins",
    "claude": "~/.claude/skills",
    "codex": "~/.agents/skills",
    "opencode": "~/.config/opencode/skills",
    "kimi": "~/.kimi/skills",
    "hermes": "~/.hermes/skills",
}


def _agent_dir(agent: str) -> Path:
    """Directory an agent reads skills or plugins from.

    Hermes reads ``$HERMES_HOME/skills`` and falls back to ``~/.hermes`` only
    when ``HERMES_HOME`` is unset; containers, services and Hermes profiles set
    it, and a copy anywhere else is one that Hermes never loads.
    """
    hermes_home = os.environ.get("HERMES_HOME")
    if agent == "hermes" and hermes_home:
        return Path(hermes_home).expanduser() / "skills"
    return Path(AGENT_DIRS[agent]).expanduser()


# Agents whose target is a plugin tree (manifest + skills) instead of a
# flat skills directory.
PLUGIN_AGENTS = frozenset({"antigravity", "agy"})

# Claude Code installs odoo-mcp as a standard plugin discovered by the
# Vauxoo AI marketplace; the "claude" target only migrates away from the
# deprecated flat copies (see _migrate_claude_to_plugin).
CLAUDE_MARKETPLACE_URL = "https://git.vauxoo.com/ai/marketplace.git"
CLAUDE_MARKETPLACE_NAME = "vauxoo-ai"

# Where "agy" installed flat skills before it became a plugin alias.
# Installs and uninstalls purge odoo-mcp copies left there so Antigravity
# never discovers the same skill twice (flat copy + plugin copy).
LEGACY_AGY_SKILLS_DIR = "~/.gemini/config/skills"


def _get_plugin_dir() -> Path:
    return Path(__file__).parent / "plugins" / "odoo-mcp"


def _get_skills_dir() -> Path:
    return _get_plugin_dir() / "skills"


# Strictest published cross-agent constraints: OpenCode requires the
# frontmatter name to equal the directory name and match this pattern;
# OpenCode and Kimi cap description at 1024 chars.
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
SKILL_DESCRIPTION_MAX = 1024


def _read_frontmatter(skill_md: Path) -> dict:
    """Parse the flat key/value frontmatter block of a SKILL.md file."""
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    data = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, sep, value = line.partition(":")
        if sep:
            data[key.strip()] = value.strip().strip("\"'")
    return data


def _validate_skill(item: Path) -> list[str]:
    """Return contract warnings for a skill directory's SKILL.md frontmatter."""
    frontmatter = _read_frontmatter(item / "SKILL.md")
    warnings = []

    name = frontmatter.get("name", "")
    if not name:
        warnings.append("missing 'name' in frontmatter")
    elif name != item.name:
        warnings.append(f"frontmatter name '{name}' differs from directory name '{item.name}'")
    elif not SKILL_NAME_RE.fullmatch(name):
        warnings.append(f"name '{name}' violates the ^[a-z0-9]+(-[a-z0-9]+)*$ pattern")

    description = frontmatter.get("description", "")
    if not description:
        warnings.append("missing 'description' in frontmatter")
    elif len(description) > SKILL_DESCRIPTION_MAX:
        warnings.append(f"description exceeds {SKILL_DESCRIPTION_MAX} chars ({len(description)})")

    return warnings


def _warn_skill_contract_violations(skills_dir: Path) -> None:
    """Print frontmatter contract warnings without blocking the install."""
    for item in sorted(skills_dir.iterdir()):
        if not item.is_dir() or not (item / "SKILL.md").exists():
            continue
        for warning in _validate_skill(item):
            click.secho(f"  ! {item.name}: {warning}", fg="yellow")


def _remove_existing(dest: Path) -> None:
    """Remove a previously installed symlink, file, or copied directory."""
    if dest.is_symlink() or dest.is_file():
        dest.unlink()
    elif dest.is_dir():
        shutil.rmtree(dest)


def _install_item(item: Path, dest: Path, force: bool, symlink: bool) -> tuple[int, int, int]:
    """Install a single file or directory by copy (default) or symlink.

    Copying is the default because symlinks are not discovered by the
    Antigravity IDE, require elevated privileges on Windows, and dangle
    when an editable install lives in a temporary git worktree. Returns
    (installed, failed, skipped) counts for aggregation.
    """
    if (dest.exists() or dest.is_symlink()) and not force:
        click.secho(f"  - Skipping {dest.name}: already exists. Use --force to overwrite.", fg="yellow")
        return (0, 0, 1)

    try:
        if dest.exists() or dest.is_symlink():
            _remove_existing(dest)
        if symlink:
            dest.symlink_to(item.absolute())
        elif item.is_dir():
            shutil.copytree(item, dest)
        else:
            shutil.copy2(item, dest)
        verb = "Linked" if symlink else "Copied"
        click.secho(f"  {TICK} {verb} {dest.name}", fg="green")
        return (1, 0, 0)
    except OSError as e:
        click.secho(f"  {CROSS} Failed to install {dest.name}: {e}", fg="red", err=True)
        return (0, 1, 0)


def _install_antigravity_plugin(
    plugin_dir: Path, skills_dir: Path, target_dir: Path, force: bool, symlink: bool
) -> tuple[int, int, int]:
    """Install plugin.json plus every skill into the Antigravity plugin tree."""
    target_dir.mkdir(parents=True, exist_ok=True)
    click.echo(f"Installing plugin for antigravity into {target_dir}...")

    installed, failed, skipped = 0, 0, 0

    plugin_json = plugin_dir / "plugin.json"
    if plugin_json.exists():
        inst_cnt, fail_cnt, skip_cnt = _install_item(plugin_json, target_dir / "plugin.json", force, symlink)
        installed += inst_cnt
        failed += fail_cnt
        skipped += skip_cnt

    target_skills_dir = target_dir / "skills"
    target_skills_dir.mkdir(parents=True, exist_ok=True)

    for item in sorted(skills_dir.iterdir()):
        if not item.is_dir() or not (item / "SKILL.md").exists():
            continue
        inst_cnt, fail_cnt, skip_cnt = _install_item(item, target_skills_dir / item.name, force, symlink)
        installed += inst_cnt
        failed += fail_cnt
        skipped += skip_cnt

    return installed, failed, skipped


def _remove_bundled_skills_from(skills_dir: Path, target_dir: Path) -> int:
    """Remove copies of the bundled skills from a flat skills directory.

    Only directories whose name matches a bundled skill are touched, so
    skills owned by other packages sharing the directory survive. Returns
    the number of entries removed.
    """
    removed = 0
    for item in sorted(skills_dir.iterdir()):
        if not item.is_dir() or not (item / "SKILL.md").exists():
            continue
        dest = target_dir / item.name
        if dest.exists() or dest.is_symlink():
            _remove_existing(dest)
            click.secho(f"  {TICK} Removed {dest.name}", fg="green")
            removed += 1
    return removed


def _cleanup_legacy_agy_skills(skills_dir: Path) -> None:
    """Purge flat skills that pre-plugin "agy" installs left behind.

    Antigravity discovers both the plugin tree and the global skills
    directory, so stale flat copies would load every skill twice.
    """
    legacy_dir = Path(LEGACY_AGY_SKILLS_DIR).expanduser()
    if not legacy_dir.is_dir():
        return
    stale = [
        item.name
        for item in sorted(skills_dir.iterdir())
        if (legacy_dir / item.name).exists() or (legacy_dir / item.name).is_symlink()
    ]
    if not stale:
        return
    click.echo(f"Removing legacy flat skills from {legacy_dir}...")
    _remove_bundled_skills_from(skills_dir, legacy_dir)


def _install_flat_skills(
    agent: str, skills_dir: Path, target_dir: Path, force: bool, symlink: bool
) -> tuple[int, int, int]:
    """Install bare skill directories for agents without a plugin manifest."""
    target_dir.mkdir(parents=True, exist_ok=True)
    click.echo(f"Installing skills for {agent} into {target_dir}...")

    installed, failed, skipped = 0, 0, 0
    for item in sorted(skills_dir.iterdir()):
        if not item.is_dir() or not (item / "SKILL.md").exists():
            continue
        inst_cnt, fail_cnt, skip_cnt = _install_item(item, target_dir / item.name, force, symlink)
        installed += inst_cnt
        failed += fail_cnt
        skipped += skip_cnt

    return installed, failed, skipped


def _report_installation_result(agent: str, installed: int, failed: int, skipped: int) -> None:
    """Print the aggregate install summary and exit non-zero on failures."""
    if failed:
        click.secho(
            f"\n{CROSS} Completed with errors: {installed} installed, {failed} failed, {skipped} skipped.",
            fg="red",
        )
        sys.exit(1)

    click.secho(
        f"\n{TICK} Successfully installed for {agent}! ({installed} installed, {skipped} skipped)",
        fg="green",
    )


def _migrate_claude_to_plugin(skills_dir: Path, target_dir: Path) -> None:
    """Guide Claude Code users from flat skill copies to the marketplace plugin.

    Claude Code consumes odoo-mcp as a standard plugin (root
    .claude-plugin/plugin.json) discovered by the Vauxoo AI marketplace,
    so this target no longer copies anything: it offers to clean up a
    previous flat install (which would duplicate the plugin's skills)
    and prints the plugin install commands.
    """
    existing = []
    if target_dir.is_dir():
        existing = [
            item.name
            for item in sorted(skills_dir.iterdir())
            if item.is_dir()
            and (item / "SKILL.md").exists()
            and ((target_dir / item.name).exists() or (target_dir / item.name).is_symlink())
        ]

    if existing:
        click.secho(
            f"Found {len(existing)} flat skill(s) from a previous install in {target_dir}:",
            fg="yellow",
        )
        for name in existing:
            click.echo(f"  - {name}")
        if click.confirm("Remove the deprecated flat skills installed by odoo-mcp?", default=False):
            removed = _remove_bundled_skills_from(skills_dir, target_dir)
            click.secho(f"{TICK} Removed {removed} flat skill(s).", fg="green")
        else:
            click.secho(
                "  ! Keeping them: they will duplicate the plugin's skills once it is installed.",
                fg="yellow",
            )

    click.echo("Claude Code installs odoo-mcp as a plugin from the Vauxoo AI marketplace:")
    click.secho(f"  /plugin marketplace add {CLAUDE_MARKETPLACE_URL}", fg="cyan")
    click.secho(f"  /plugin install odoo-mcp@{CLAUDE_MARKETPLACE_NAME}", fg="cyan")
    click.echo(
        f"Stable channel: /plugin marketplace add {CLAUDE_MARKETPLACE_URL}#stable, "
        f"then /plugin install odoo-mcp@{CLAUDE_MARKETPLACE_NAME}-stable"
    )


def _install_plugin_or_skills(agent: str, force: bool, symlink: bool = False) -> None:
    """Shared driver for plugins/skills install across all supported agents."""
    target_dir_str = AGENT_DIRS.get(agent)
    if not target_dir_str:
        click.secho(f"{CROSS} Unknown agent: {agent}", fg="red", err=True)
        sys.exit(1)

    plugin_dir = _get_plugin_dir()
    skills_dir = _get_skills_dir()

    if not skills_dir.exists() or not any(skills_dir.iterdir()):
        click.secho(f"{CROSS} No skills found to install.", fg="red", err=True)
        sys.exit(1)

    target_dir = _agent_dir(agent)

    if agent == "claude":
        _migrate_claude_to_plugin(skills_dir, target_dir)
        return

    _warn_skill_contract_violations(skills_dir)

    if agent in PLUGIN_AGENTS:
        # The plugin directory name is the single source of the plugin id.
        target_dir = target_dir / plugin_dir.name
        installed, failed, skipped = _install_antigravity_plugin(plugin_dir, skills_dir, target_dir, force, symlink)
        _cleanup_legacy_agy_skills(skills_dir)
        _report_installation_result(agent, installed, failed, skipped)
        return

    installed, failed, skipped = _install_flat_skills(agent, skills_dir, target_dir, force, symlink)
    _report_installation_result(agent, installed, failed, skipped)


@main.group("plugins", invoke_without_command=True)
@click.pass_context
def cmd_plugins(ctx: click.Context) -> None:
    """Manage agentic plugins provided by odoo-mcp (alias: skills)."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(cmd_plugins_list)


def _list_plugins_and_skills() -> None:
    skills_dir = _get_skills_dir()
    if not skills_dir.exists():
        click.secho("No skills/plugins found in the package.", fg="yellow")
        return

    click.echo("Available skills in odoo-mcp plugin:")
    for item in sorted(skills_dir.iterdir()):
        if item.is_dir() and (item / "SKILL.md").exists():
            click.echo(f"  - {item.name}")


@cmd_plugins.command("list")
def cmd_plugins_list() -> None:
    """List available plugins and skills bundled with odoo-mcp."""
    _list_plugins_and_skills()


@cmd_plugins.command("install")
@click.argument("agent", type=click.Choice(list(AGENT_DIRS.keys())))
@click.option("--force", is_flag=True, help="Overwrite existing installed files")
@click.option(
    "--symlink",
    is_flag=True,
    help="Symlink into the package instead of copying (dev mode; not discovered by Antigravity IDE)",
)
def cmd_plugins_install(agent: str, force: bool, symlink: bool) -> None:
    """Install plugin and skills for the specified agentic IDE.

    Files are copied by default so the install works on Windows, inside
    the Antigravity IDE, and survives package relocation. Use --symlink
    to link into the package source while developing; re-run with
    --force after upgrading to refresh copied files.

    The "claude" target does not copy files anymore: Claude Code
    installs odoo-mcp as a plugin from the Vauxoo AI marketplace, so it
    only offers to remove a previous flat install and prints the
    /plugin commands.
    """
    _install_plugin_or_skills(agent, force, symlink)


def _uninstall_plugin_or_skills(agent: str) -> None:
    """Remove installed plugin/skill files (copies or symlinks) for an agent."""
    target_dir_str = AGENT_DIRS.get(agent)
    if not target_dir_str:
        click.secho(f"{CROSS} Unknown agent: {agent}", fg="red", err=True)
        sys.exit(1)

    target_dir = _agent_dir(agent)

    # The antigravity/agy target is a plugin directory owned entirely by
    # odoo-mcp, so it is removed as a whole, along with any flat skills a
    # pre-plugin "agy" install left in the legacy skills directory.
    if agent in PLUGIN_AGENTS:
        _cleanup_legacy_agy_skills(_get_skills_dir())
        target_dir = target_dir / _get_plugin_dir().name
        if not target_dir.exists() and not target_dir.is_symlink():
            click.echo(f"Nothing to uninstall for {agent} ({target_dir} not found).")
            return
        _remove_existing(target_dir)
        click.secho(f"{TICK} Removed {target_dir}", fg="green")
        return

    # Flat agents share their skills directory with other packages —
    # remove only the skills bundled with odoo-mcp.
    removed = _remove_bundled_skills_from(_get_skills_dir(), target_dir)

    if removed:
        click.secho(f"\n{TICK} Uninstalled {removed} skill(s) for {agent}.", fg="green")
    else:
        click.echo(f"Nothing to uninstall for {agent} in {target_dir}.")


@cmd_plugins.command("uninstall")
@click.argument("agent", type=click.Choice(list(AGENT_DIRS.keys())))
def cmd_plugins_uninstall(agent: str) -> None:
    """Remove installed plugin and skills for the specified agentic IDE."""
    _uninstall_plugin_or_skills(agent)


# Historic entry point kept as a true alias: both names expose the exact
# same group object, so subcommands and options can never drift apart.
main.add_command(cmd_plugins, name="skills")


# ---------------------------------------------------------------------------
# Self-update command
# ---------------------------------------------------------------------------

PACKAGE_NAME = "odoo-mcp-multi"


def _is_editable_install() -> bool:
    """Read PEP 610's direct_url.json, which every installer writes; `pip show` needs pip in the venv."""
    direct_url = importlib.metadata.distribution(PACKAGE_NAME).read_text("direct_url.json") or "{}"
    return json.loads(direct_url).get("dir_info", {}).get("editable", False)


def _detect_install_context() -> str:
    """Determine how odoo-mcp-multi was installed.

    Returns one of 'editable', 'uv-tool', 'uvx', 'pipx', 'uv-venv', or 'pip'
    so the upgrade command can invoke the right tool without
    cross-contaminating environments. Editable comes first whatever made it
    (`pip install -e`, `uv tool install -e`), so a checkout is never
    overwritten from PyPI. uv environments carry no pip, so they are
    recognised by what uv leaves behind: `uv tool install` writes a receipt,
    uvx runs from an ``archive-v*`` entry of the uv cache, and any other venv
    uv created records ``uv = <version>`` in its pyvenv.cfg. pipx is checked
    before that last marker because pipx builds its venvs with uv whenever
    uv is installed.
    """
    if _is_editable_install():
        return "editable"
    prefix = Path(sys.prefix)
    if (prefix / "uv-receipt.toml").exists():
        return "uv-tool"
    if prefix.parent.name.startswith("archive-v"):
        return "uvx"
    if "pipx" in sys.executable:
        return "pipx"
    pyvenv_cfg = prefix / "pyvenv.cfg"
    if pyvenv_cfg.exists() and re.search(r"^uv\s*=", pyvenv_cfg.read_text(encoding="utf-8"), re.MULTILINE):
        return "uv-venv"
    return "pip"


def _run_upgrade_command(cmd: list[str], cwd: str | None = None) -> tuple[int, str]:
    """Execute an upgrade subprocess and return (exit_code, output)."""
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    return result.returncode, (result.stdout + result.stderr).strip()


LAUNCH_AGENT_PLIST = "~/Library/LaunchAgents/com.vauxoo.odoo-mcp.plist"


def _copied_skill_targets() -> list[str]:
    """Agents whose odoo-mcp skills `plugins install` copied, one per directory.

    Copies do not follow the package: after an upgrade they keep describing
    the old version until reinstalled. Symlinked (dev) installs follow the
    package on their own, and Claude Code gets the skills from the
    marketplace plugin, so neither is listed.
    """
    targets, seen = [], set()
    for agent in AGENT_DIRS:
        if agent == "claude":
            continue
        base = _agent_dir(agent)
        marker = base / _get_plugin_dir().name if agent in PLUGIN_AGENTS else base / "odoo-mcp-cli"
        if marker in seen:
            continue
        seen.add(marker)
        if marker.is_dir() and not marker.is_symlink():
            targets.append(agent)
    return targets


def _after_upgrade() -> None:
    """Bring what lives outside the package up to the new version."""
    for agent in _copied_skill_targets():
        # The new code is on disk; run it from the environment's prefix so
        # `-m` cannot pick up a checkout from the current directory.
        cmd = [sys.executable, "-m", "odoo_mcp_multi", "plugins", "install", agent, "--force"]
        exit_code, output = _run_upgrade_command(cmd, cwd=sys.prefix)
        if exit_code == 0:
            click.secho(f"{TICK} Refreshed the {agent} skills", fg="green")
        else:
            click.secho(
                f"Could not refresh the {agent} skills; run 'odoo-mcp plugins install {agent} --force'.\n{output}",
                fg="yellow",
            )

    from odoo_mcp_multi import service

    if service.unit_path().exists():
        click.echo("The shared server still runs the old version: run 'odoo-mcp service install' to restart it.")
    elif Path(LAUNCH_AGENT_PLIST).expanduser().exists():
        click.echo(
            "The shared server still runs the old version: "
            "run 'launchctl kickstart -k gui/$(id -u)/com.vauxoo.odoo-mcp' to restart it."
        )


@main.command("get-financial-report")
@click.option("--report", "-r", required=True, help="Report ID, XML ID, or exact report name")
@click.option("--date-from", "--df", default=None, help="Start date (YYYY-MM-DD) for range-based calculations")
@click.option("--date-to", "--dt", default=None, help="End date (YYYY-MM-DD) for calculations")
@click.option("--date-filter", "--dfilt", default=None, help="Preset date filter (e.g., 'today', 'this_month')")
@click.option(
    "--format",
    "-f",
    "fmt",
    default="json",
    type=click.Choice(["json", "table", "html", "csv"], case_sensitive=False),
    help="Output format: json (default), table (markdown), html, or csv",
)
@click.option("--profile", "-p", default=None, help="Profile name to use")
@click.option(
    "--company-ids",
    "--cids",
    default=None,
    help="Comma-separated company IDs (e.g. '19,1') to calculate the report for",
)
def cmd_get_financial_report(report, date_from, date_to, date_filter, fmt, profile, company_ids) -> None:
    """Calculate and format an Odoo financial report.

    Designed, validated, and explicitly compatible with Odoo 17.0, 18.0, and 19.0+.
    At runtime, Odoo version compatibility is validated:
    - Odoo 17.0 and 18.0: The reporting engine dynamically uses the plural 'get_report_informations'
      method. Option schemas and field definitions are fully supported and validated.
    - Odoo 19.0+: Uses the singular 'get_report_information' method.
    - Odoo < 17.0: Unsupported; returns a validation error.
    """
    _output(
        op_get_financial_report(
            report_id_or_name=report,
            date_from=date_from,
            date_to=date_to,
            date_filter=date_filter,
            format=fmt,
            profile=profile,
            company_ids=company_ids,
        )
    )


@main.command("studio-export")
@click.option("--output", "-o", default="customizations.zip", show_default=True, help="Path of the ZIP file to write")
@click.option("--profile", "-p", default=None, help="Profile name to use")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the confirmation. Required when there is no terminal, because the export writes to the database.",
)
def cmd_studio_export(output, profile, yes) -> None:
    """Download the Odoo Studio customizations as a ZIP file.

    Odoo serves this archive to a web session, not over RPC, so the command
    logs in with the profile's password (an API key cannot open a web
    session) and needs an administrator user without two-factor login.

    NOT READ-ONLY: it creates one studio.export.wizard record, which Odoo
    fills with transient studio.export.wizard.data rows, and deletes the
    wizard and those rows once the download ends. A database without the
    studio_customization module is refused before any write. No business data
    is written.
    """
    if not yes:
        try:
            target = resolve_profile(profile)
        except Exception as exc:  # noqa: BLE001 - never echo a malformed profile's values
            click.echo(f"ERROR: {studio_resolution_error(profile, exc)}", err=True)
            raise SystemExit(1) from None
        if not sys.stdin.isatty():
            click.echo(
                "ERROR: studio-export writes a studio.export.wizard record; pass --yes to confirm "
                "when running without a terminal.",
                err=True,
            )
            raise SystemExit(1)
        click.echo(
            f"This creates one studio.export.wizard record on '{target.database}' ({target.url}), "
            "plus the transient studio.export.wizard.data rows Odoo fills it with, and deletes "
            "them after the download. No business data is modified.",
            err=True,
        )
        if not click.confirm("Continue?", default=False, err=True):
            click.echo("Aborted: nothing was written.", err=True)
            raise SystemExit(1)
    result = op_studio_export(output=output, profile=profile)
    if result.get("success") is False:
        # _output() prints only the error; keep the cleanup facts visible.
        if result.get("warning"):
            click.echo(f"WARNING: {result['warning']}", err=True)
        leftovers = {k: result[k] for k in ("leftover_wizard_id", "leftover_wizard_data_ids") if k in result}
        if leftovers:
            click.echo(f"LEFTOVER: {json.dumps(leftovers)}", err=True)
    _output(result)


@main.command("upgrade")
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Force upgrade even on editable installs.",
)
def cmd_upgrade(force) -> None:
    """Self-update odoo-mcp-multi to the latest version.

    Detects the installation method (pip, pipx, uv tool, uvx or editable) and runs
    the appropriate upgrade command. Editable installs are skipped
    unless --force is passed.
    """
    current_version = __version__
    context = _detect_install_context()

    click.echo(f"Current version: {current_version}")
    click.echo(f"Install context: {context}")

    if context == "editable" and not force:
        click.secho(
            "Editable install detected. Use 'git pull' + 'pip install -e .' "
            "to update, or pass --force to upgrade from PyPI anyway.",
            fg="yellow",
        )
        return

    if context == "uvx":
        click.secho(
            "uvx runs a cached copy and installs nothing to upgrade. Run it once as "
            f"'uvx --from {PACKAGE_NAME}@latest odoo-mcp --version' to refresh the cache.",
            fg="yellow",
        )
        return

    pip_cmd = [sys.executable, "-m", "pip", "install", "--upgrade", PACKAGE_NAME]
    upgrade_commands = {
        "editable": pip_cmd,
        "pip": pip_cmd,
        "pipx": ["pipx", "upgrade", PACKAGE_NAME],
        "uv-tool": ["uv", "tool", "upgrade", PACKAGE_NAME],
        "uv-venv": ["uv", "pip", "install", "--upgrade", "--python", sys.executable, PACKAGE_NAME],
    }
    cmd = upgrade_commands[context]

    click.echo(f"Running: {' '.join(cmd)}")
    exit_code, output = _run_upgrade_command(cmd)

    if exit_code != 0:
        click.secho(f"Upgrade failed (exit {exit_code}):\n{output}", fg="red", err=True)
        sys.exit(1)

    up_to_date = ("already satisfied", "already up", "already at latest", "nothing to upgrade")
    if any(marker in output.lower() for marker in up_to_date):
        click.secho(
            f"{TICK} Already at the latest version ({current_version}).",
            fg="green",
        )
        return

    click.secho(f"{TICK} Upgrade successful!\n{output}", fg="green")
    _after_upgrade()


if __name__ == "__main__":
    main()
