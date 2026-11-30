"""FastMCP server implementation for Odoo.

Thin MCP wrapper layer that delegates to shared operations module.
Operations never raise — they return error dicts with ``success=False``
when something goes wrong, so this layer is a pure pass-through.
"""

from __future__ import annotations

import functools
import inspect
import json
import re
from typing import Annotated, Any, Callable, Optional, Union, get_type_hints

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from odoo_mcp_multi.operations import (
    check_permission,
    op_create,
    op_execute_kw,
    op_export_records,
    op_get_financial_report,
    op_get_version,
    op_import_records,
    op_list_fields,
    op_list_models,
    op_list_profiles,
    op_read_group,
    op_search_count,
    op_search_read,
    op_unlink,
    op_write,
    set_fallback_profile,
)

# Re-export set_fallback_profile so cli.py can call server.set_fallback_profile()
# without importing operations directly for this one function.
set_profile = set_fallback_profile

# Local reference used by _check_permission to avoid re-importing from operations
_fallback_profile = None


def _set_fallback_ref(profile):
    """Store a local reference to the fallback profile for permission checks."""
    global _fallback_profile
    _fallback_profile = profile


# Branded name and instructions are sent to the AI client at connection time
# via the MCP protocol.
SERVER_NAME = "Odoo MCP Multi — by Nhomar Hernández @ Vauxoo"

INSTRUCTIONS = (
    "You are connected to **Odoo MCP Multi** — the most tested, documented, "
    "and production-ready MCP server for Odoo, built by Nhomar Hernández at "
    "Vauxoo (https://vauxoo.com), an Odoo Gold Partner since 2009.\n\n"
    "This server exposes 12 tools for interacting with one or more Odoo "
    "instances (multi-profile): search_read, read_group, write, unlink, create, export_records, "
    "import_records, execute_kw, list_models, list_fields, "
    "list_available_profiles, get_version, and get_financial_report.\n\n"
    "Tips:\n"
    "- Always call list_available_profiles first to know which environments "
    "are configured.\n"
    "- Pass 'profile' to target a specific instance (prod, staging, dev…).\n"
    "- search_read and export_records return pagination envelopes — check "
    "'has_more' and use 'next_offset' to fetch additional pages.\n"
    "- If a result contains 'success': false, read the 'error' field for "
    "a verbose explanation of what went wrong.\n"
    "- Report issues at https://git.vauxoo.com/ai/mcp.odoo/-/issues\n\n"
    "Token efficiency (results stay in context for the whole session — keep reads lean):\n"
    "- Always pass explicit 'fields' to search_read/export_records instead of "
    "reading every field.\n"
    "- Prefer format='compact' (~60% smaller) or 'csv' for large or summarized "
    "reads; keep 'json' only when you must parse values programmatically.\n"
    "- Keep 'limit' small (default 25) and page with 'next_offset' rather than "
    "requesting large batches up front.\n"
    "- Use the search_count tool to size a result set before a wide read.\n"
    "- For totals and breakdowns use read_group: one row per group instead of "
    "reading the records and adding them up."
)


def _json(data: Any) -> str:
    """Serialize any result to JSON for MCP transport."""
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


def _check_permission(tool_name: str, profile: str | None, model: str = "", method: str = "") -> str | None:
    """Check if the resolved profile allows this operation.

    Returns None if allowed, or a JSON error string if denied.
    Metadata tools (list_available_profiles, get_version) are always allowed.
    """
    denied = check_permission(tool_name, profile, fallback=_fallback_profile, model=model, method=method)
    return _json(denied) if denied else None


def list_available_profiles() -> str:
    """List all available Odoo connection profiles.

    Use this tool to discover which profiles are configured on the host machine.
    You can then pass the 'name' of a profile to other tools to target that specific instance.

    Returns:
        JSON object: {"count": <number of profiles>, "profiles": [<name, url,
        database, is_default>, ...]}. Read the total from "count" instead of
        counting the list.
    """
    profiles = op_list_profiles()
    return _json({"count": len(profiles), "profiles": profiles})


def search_read(
    model: str,
    domain: Union[str, list] = "[]",
    fields: str = "",
    limit: int = 25,
    offset: int = 0,
    order: str = "",
    format: str = "json",
    profile: Optional[str] = None,
) -> str:
    """Search and read records from an Odoo model.

    For token efficiency, pass explicit `fields` and prefer `format='compact'`
    (or `csv`) for large/summarized reads — results stay in context for the rest
    of the session. Keep `limit` small and page with `next_offset`.

    Args:
        model: Model name (e.g., 'res.partner', 'sale.order')
        domain: Search domain as string (e.g., "[('name', 'ilike', 'John')]") or list
        fields: Comma-separated field names (e.g., "name,email,phone"). Strongly
            recommended — leaving this empty returns every field and adds a hint.
        limit: Maximum number of records to return (default: 25). Page larger sets
            with the returned `next_offset` instead of raising this.
        offset: Number of records to skip (default: 0)
        order: Sort order (e.g., "name asc, id desc")
        format: Response data format. Choose based on your needs:
            - 'json' (default): Full dict-of-dicts. Best when you need to parse/process values programmatically.
            - 'compact': Array-of-arrays with headers. Same data, ~60% smaller. Best for exploring large datasets.
            - 'table': Markdown table. Values truncated at 50 chars. Best for showing summaries to the user.
            - 'html': HTML table. Full data, no truncation. Best for pasting into Odoo chatter/Knowledge/reports.
            - 'csv': RFC 4180 CSV. Most token-efficient. Best for spreadsheet export or feeding back to import-records.
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with pagination envelope (total, limit, offset, has_more, next_offset, format).
        Data key varies by format: 'records' (json), 'headers'+'rows' (compact), 'data' (table/html).
    """
    denied = _check_permission("search_read", profile)
    if denied:
        return denied
    return _json(op_search_read(model, domain, fields, limit, offset, order, format, profile))


def search_count(
    model: str,
    domain: Union[str, list] = "[]",
    profile: Optional[str] = None,
) -> str:
    """Count records matching a domain without fetching any data.

    Token-efficient sizing probe (~100 bytes response): call it before a wide
    search_read to decide on limit/pagination instead of reading blind.

    Args:
        model: Model name (e.g., 'res.partner', 'sale.order')
        domain: Search domain as string (e.g., "[('state', '=', 'posted')]") or list
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with the model name and the record count.
    """
    denied = _check_permission("search_count", profile)
    if denied:
        return denied
    return _json(op_search_count(model, domain, profile))


def read_group(
    model: str,
    groupby: str = "",
    aggregates: str = "__count",
    domain: Union[str, list] = "[]",
    having: Union[str, list] = "",
    order: str = "",
    limit: int = 80,
    offset: int = 0,
    format: str = "json",
    profile: Optional[str] = None,
) -> str:
    """Group records and compute aggregates (count, sum, avg, min, max) on the server.

    Use it for totals and breakdowns instead of a wide search_read: one row
    per group, no records read. Works on Odoo 17, 18 and 19+ with the same
    result keys. Allowed wherever search_read is allowed.

    Args:
        model: Model name (e.g., 'account.move', 'sale.order')
        groupby: Comma-separated groupby specs: a field, or 'field:granularity' for a date or datetime
            field, with day, week, month, quarter or year (e.g., "partner_id" or "date:month,state").
            Empty returns a single row with the totals.
        aggregates: Comma-separated aggregates as 'field:agg' (sum, avg, min, max, count, count_distinct)
            and/or '__count' for the number of records (e.g., "amount_total:sum,__count"). Every
            aggregate needs its function. Only stored fields can be aggregated. Default: '__count'.
        domain: Search domain as string (e.g., "[('state', '=', 'posted')]") or list
        having: Domain over the aggregates, to keep only some groups (e.g., "[('amount_total:sum', '>', 1000)]").
            Its fields must be among `aggregates`. Odoo 19+ only.
        order: Sort order over the groupby specs or aggregates (e.g., "amount_total:sum desc")
        limit: Maximum number of groups to return (default: 80). Page with the returned `next_offset`.
        offset: Number of groups to skip (default: 0)
        format: Response format — 'json' (default), 'compact', 'table', 'html', or 'csv'.
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with one row per group under 'groups' (json), 'headers'+'rows' (compact) or 'data'
        (table/html/csv), plus count, limit, offset, has_more and next_offset. Each row carries the
        groupby specs, the aggregates under their 'field:agg' name, and '__count' (records in the
        group, always present).
    """
    denied = _check_permission("search_read", profile)
    if denied:
        return denied
    return _json(op_read_group(model, groupby, aggregates, domain, having, order, limit, offset, format, profile))


def write(
    model: str,
    ids: Union[str, list] = "[]",
    values: Union[str, dict] = "{}",
    profile: Optional[str] = None,
) -> str:
    """Update existing records in Odoo.

    Args:
        model: Model name (e.g., 'res.partner')
        ids: Record IDs as JSON array or comma-separated (e.g., "[1, 2, 3]" or "1,2,3")
        values: Field values as JSON object (e.g., '{"name": "New Name", "active": true}')
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with success status or error
    """
    denied = _check_permission("write", profile)
    if denied:
        return denied
    return _json(op_write(model, ids, values, profile))


def unlink(
    model: str,
    ids: Union[str, list] = "[]",
    profile: Optional[str] = None,
) -> str:
    """Delete records from an Odoo model.

    Args:
        model: Model name (e.g., 'res.partner')
        ids: Record IDs as JSON array or comma-separated (e.g., "[1, 2, 3]" or "1,2,3")
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with success status and deleted_ids, or error
    """
    denied = _check_permission("unlink", profile)
    if denied:
        return denied
    return _json(op_unlink(model, ids, profile))


def create(
    model: str,
    values: Union[str, dict] = "{}",
    profile: Optional[str] = None,
) -> str:
    """Create a new record in Odoo.

    Args:
        model: Model name (e.g., 'res.partner')
        values: Field values as JSON object (e.g., '{"name": "John Doe", "email": "john@example.com"}')
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with the created record ID or error
    """
    denied = _check_permission("create", profile)
    if denied:
        return denied
    return _json(op_create(model, values, profile))


def export_records(
    model: str,
    domain: str = "[]",
    fields: str = "id,name",
    limit: int = 500,
    offset: int = 0,
    format: str = "json",
    profile: Optional[str] = None,
) -> str:
    """Export records from an Odoo model using native export_data.

    This returns a JSON envelope with pagination metadata and an array of
    dictionaries mapping field names to values. Check `has_more` to know if
    additional pages exist, and use `next_offset` for the next call.

    If you request the 'id' field, Odoo returns the External ID (XML ID),
    which is recommended for stable imports.
    For relational fields, use Odoo's export syntax (e.g., 'country_id/id').

    Args:
        model: Model name (e.g., 'res.partner')
        domain: Search domain as string (e.g., "[('name', 'ilike', 'John')]")
        fields: Comma-separated field names (e.g., "id,name,country_id/id")
        limit: Maximum number of records to export (default: 500)
        offset: Number of records to skip for pagination (default: 0)
        format: Response format — 'json' (default), 'compact', 'table', 'html', or 'csv'.
        profile: Optional name of the Odoo profile to connect to.

    Returns:
        JSON with records array, total count, limit, offset, has_more, next_offset.
    """
    denied = _check_permission("export_records", profile)
    if denied:
        return denied
    return _json(op_export_records(model, domain, fields, limit, offset, format, profile))


def import_records(
    model: str,
    fields: str,
    rows: Union[str, list] = "[]",
    profile: Optional[str] = None,
) -> str:
    """Import records into an Odoo model using native load.

    Uses Odoo's bulk import mechanism (`load`).
    Pass the JSON string array of dictionaries (matching the output format of `export_records`).
    If the 'id' field is present and contains an External ID, Odoo will automatically
    UPDATE existing records. Otherwise, it will CREATE new ones.
    Relational fields should be mapped appropriately (e.g. 'country_id/id' mapped to 'base.us').

    Args:
        model: Model name (e.g., 'res.partner')
        fields: Comma-separated field names matching the dictionaries (e.g., "id,name,country_id/id")
        rows: JSON array of dictionaries with the data to import.
        profile: Optional name of the Odoo profile to connect to.

    Returns:
        JSON with success status, created/updated IDs, and any detailed parsed error messages.
    """
    denied = _check_permission("import_records", profile)
    if denied:
        return denied
    return _json(op_import_records(model, fields, rows, profile))


def execute_kw(
    model: str,
    method: str,
    args: Union[str, list] = "[]",
    kwargs: Union[str, dict] = "{}",
    profile: Optional[str] = None,
) -> str:
    """Execute any method on an Odoo model.

    This is the most flexible tool, allowing execution of any accessible model method.
    Use this for operations not covered by search_read, write, or create.

    Args:
        model: Model name (e.g., 'res.partner', 'mail.mail')
        method: Method name to execute (e.g., 'action_confirm', 'send')
        args: Positional arguments as JSON array (e.g., '[[1, 2, 3]]' for record IDs)
        kwargs: Keyword arguments as JSON object (e.g., '{"force_send": true}')
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with the method result or error

    Examples:
        - Confirm a sale order: model='sale.order', method='action_confirm', args='[[42]]'
        - Send an email: model='mail.mail', method='send', args='[[123]]'
        - Get default values: model='res.partner', method='default_get', args='[["name", "email"]]'
        - Post an HTML (formatted) message: model='project.task', method='message_post',
          args='[[record_id]]', kwargs='{"body": "<p>Hi</p>", "body_is_html": true,
          "subtype_xmlid": "mail.mt_note"}'
          (17.0+, internal user: body_is_html keeps the HTML; without it it is escaped)
    """
    denied = _check_permission("execute_kw", profile, model=model, method=method)
    if denied:
        return denied
    return _json(op_execute_kw(model, method, args, kwargs, profile))


def get_version(profile: Optional[str] = None) -> str:
    """Get the Odoo server version information.

    Args:
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON with server version details
    """
    return _json(op_get_version(profile))


def list_models(
    search: str = "",
    format: str = "json",
    profile: Optional[str] = None,
) -> str:
    """List available models in the Odoo instance.

    Args:
        search: Optional search term to filter model names
        format: Response format — 'json' (default), 'compact', 'table', 'html', or 'csv'.
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON array of model information (name, model, info)
    """
    denied = _check_permission("list_models", profile)
    if denied:
        return denied
    return _json(op_list_models(search, format, profile))


def list_fields(
    model: str,
    attributes: str = "",
    format: str = "json",
    profile: Optional[str] = None,
) -> str:
    """List all fields of an Odoo model.

    Args:
        model: Model name (e.g., 'res.partner')
        attributes: Comma-separated field attributes to return (e.g., "string,type"). Empty returns the
            default set.
        format: Response format — 'json' (default), 'compact', 'table', 'html', or 'csv'.
        profile: Optional name of the Odoo profile to connect to. If not provided, uses the default profile.

    Returns:
        JSON object with field definitions
    """
    denied = _check_permission("list_fields", profile)
    if denied:
        return denied
    return _json(op_list_fields(model, attributes, format, profile))


def get_financial_report(
    report_id_or_name: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    date_filter: Optional[str] = None,
    format: str = "json",
    profile: Optional[str] = None,
    company_ids: Optional[str] = None,
) -> str:
    """Calculate and retrieve an Odoo financial report (e.g. Balance Sheet, Profit and Loss).

    Conceptually aligns with Odoo's native OWL presentation layer, rendering HTML with
    proper nesting, indentation styles, and total lines. Designed, validated, and explicitly
    compatible with Odoo 17.0, 18.0, and 19.0+.

    At runtime, Odoo version compatibility is explicitly validated:
    - Odoo 17.0 and 18.0: The reporting engine dynamically uses the plural 'get_report_informations'
      method. Option schemas and field definitions are fully supported and validated.
    - Odoo 19.0+: Uses the singular 'get_report_information' method.
    - Odoo < 17.0: Unsupported; returns a validation error.

    Args:
        report_id_or_name: Financial report integer ID, XML ID (e.g. 'account.report_balance_sheet'),
                           or exact name.
        date_from: Optional start date (YYYY-MM-DD) for range-based calculations.
        date_to: Optional end date (YYYY-MM-DD) for range/single calculations.
        date_filter: Optional preset filter (e.g., 'today', 'this_month', 'this_year', 'last_month').
        format: Response format: 'json' (default), 'table' (markdown), 'html', or 'csv'.
        profile: Optional name of the Odoo profile to connect to.
        company_ids: Optional comma-separated list of company IDs (e.g. '19,1') to calculate the report for.

    Returns:
        JSON string containing the formatted report output or error message.

    Examples:
        - Get balance sheet in HTML: report_id_or_name='4', format='html', profile='vauxoo'
        - Get P&L in JSON: report_id_or_name='Profit and Loss', date_filter='this_year', format='json'
        - Get report for companies in HTML: report_id_or_name='12', company_ids='19,1', format='html'
    """
    denied = _check_permission("get_financial_report", profile)
    if denied:
        return denied
    return _json(
        op_get_financial_report(
            report_id_or_name=report_id_or_name,
            date_from=date_from,
            date_to=date_to,
            date_filter=date_filter,
            format=format,
            profile=profile,
            company_ids=company_ids,
        )
    )


# Every tool exposed over MCP, in the order they are registered. The functions
# above are plain synchronous callables so the CLI and the tests can use them
# directly; _threaded() adapts them for the server.
_TOOLS: tuple[Callable[..., str], ...] = (
    list_available_profiles,
    search_read,
    search_count,
    read_group,
    write,
    unlink,
    create,
    export_records,
    import_records,
    execute_kw,
    get_version,
    list_models,
    list_fields,
    get_financial_report,
)


_READ_ONLY = ToolAnnotations(readOnlyHint=True)
_ADDITIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=False)
_DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)

# Behaviour hints sent with each tool so clients can tell reads from writes.
_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "list_available_profiles": _READ_ONLY,
    "search_read": _READ_ONLY,
    "search_count": _READ_ONLY,
    "read_group": _READ_ONLY,
    "write": _DESTRUCTIVE,
    "unlink": _DESTRUCTIVE,
    "create": _ADDITIVE,
    "export_records": _READ_ONLY,
    "import_records": _DESTRUCTIVE,
    "execute_kw": _DESTRUCTIVE,
    "get_version": _READ_ONLY,
    "list_models": _READ_ONLY,
    "list_fields": _READ_ONLY,
    "get_financial_report": _READ_ONLY,
}


_ARG_ENTRY = re.compile(r"^ {4}(\w+): (.+)$")


def _arg_descriptions(fn: Callable[..., str]) -> dict[str, str]:
    """Read the ``Args:`` block of a tool's docstring as ``{parameter: text}``.

    An entry starts at the block's indentation with ``name: text``. Deeper
    lines continue it: a ``- `` bullet keeps its own line, anything else is a
    wrapped sentence and joins with a space. The block ends at the next
    section header (``Returns:``, ``Examples:``).
    """
    descriptions: dict[str, str] = {}
    current = None
    in_args = False
    for line in (inspect.getdoc(fn) or "").splitlines():
        if not in_args:
            in_args = line == "Args:"
            continue
        if line and not line.startswith(" "):
            break
        entry = _ARG_ENTRY.match(line)
        if entry:
            current = entry.group(1)
            descriptions[current] = entry.group(2).strip()
        elif current and line.strip():
            text = line.strip()
            descriptions[current] += ("\n" if text.startswith("- ") else " ") + text
    return descriptions


def _described_signature(fn: Callable[..., str]) -> inspect.Signature:
    """Signature of ``fn`` carrying each ``Args:`` entry as the parameter's description.

    FastMCP builds a tool's input schema from the signature and takes a
    parameter's ``description`` only from a pydantic ``Field``; the docstring
    reaches the client as the tool description, so on its own every property
    arrives undescribed. Attaching the text here keeps the docstring as the
    single place where a parameter is documented.
    """
    hints = get_type_hints(fn)
    descriptions = _arg_descriptions(fn)
    parameters = []
    for name, parameter in inspect.signature(fn).parameters.items():
        annotation = hints.get(name, parameter.annotation)
        if name in descriptions:
            annotation = Annotated[annotation, Field(description=descriptions[name])]
        parameters.append(parameter.replace(annotation=annotation))
    return inspect.Signature(parameters, return_annotation=hints.get("return", inspect.Signature.empty))


def _threaded(fn: Callable[..., str]) -> Callable[..., Any]:
    """Wrap a blocking tool so it runs off the event loop.

    FastMCP awaits async tools but calls sync ones inline, which would let a
    single slow Odoo RPC stall every other request in an HTTP deployment —
    including the OAuth endpoints, whose clients time out in ten seconds.
    Handing the call to a worker thread keeps the loop free.

    ``anyio`` copies the current context into the worker, so the per-request
    Odoo credentials in :mod:`odoo_mcp_multi.context` survive the hop.
    ``functools.wraps`` preserves the name and docstring that FastMCP turns
    into the tool's schema; the signature is replaced by one that also carries
    the parameter descriptions (see :func:`_described_signature`).
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    wrapper.__signature__ = _described_signature(fn)
    return wrapper


def _register_tools(server: FastMCP) -> None:
    """Register every Odoo tool on a FastMCP instance."""
    for fn in _TOOLS:
        server.tool(annotations=_ANNOTATIONS[fn.__name__])(_threaded(fn))


def build_server(**kwargs: Any) -> FastMCP:
    """Build a FastMCP server with every Odoo tool registered.

    Keyword arguments are forwarded to :class:`~mcp.server.fastmcp.FastMCP`,
    which is how HTTP mode supplies its transport, authorization and security
    settings. Called with no arguments it yields the stdio server.
    """
    server = FastMCP(SERVER_NAME, instructions=INSTRUCTIONS, **kwargs)
    _register_tools(server)
    return server


# Module-level server used by stdio mode and by the in-process tests.
mcp = build_server()


def run_server() -> None:
    """Run the MCP server using stdio transport."""
    mcp.run()
