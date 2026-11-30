"""Download the Odoo Studio customizations archive for a profile.

Odoo builds this archive in a web controller (``/web_studio/export``,
``auth='user'``), not in an RPC method, so ``execute_kw`` cannot return it.
The controller needs two things RPC does not give:

* a browser-style session, opened with ``/web/session/authenticate``. Odoo
  checks that login as *interactive*, and interactive logins accept the user's
  password only: an API key is refused there even though RPC accepts it;
* an existing ``studio.export.wizard`` record, whose id the controller reads.

This module keeps both inside the package. The password is read from the
profile here and goes nowhere else: callers get a path and a byte count, never
a credential or a session cookie. Every message that leaves this module is
fixed text plus redacted, length-bounded values; Odoo response bodies are
never copied into it.

NOT READ-ONLY. Creating the wizard makes Odoo fill it with transient
``studio.export.wizard.data`` rows, one per Studio record to export. The
command deletes the wizard and exactly those rows afterwards, and opens and
closes a web session. Before writing anything it refuses a database without
a ``studio_customization`` module: Studio then holds nothing to export, and
the export controller would create that module. No business data is written.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

import httpx

from odoo_mcp_multi import operations

WIZARD_MODEL = "studio.export.wizard"
WIZARD_DATA_MODEL = "studio.export.wizard.data"
WIZARD_DATA_FIELD = "default_export_data"
STUDIO_MODULE = "studio_customization"
EXPORT_ROUTE = "/web_studio/export"
# The controller declares a ``token`` parameter and never reads it; it must
# still be present or the route answers 400.
EXPORT_TOKEN = "odoo-mcp-studio-export"
DEFAULT_TIMEOUT = 120
MAX_DETAIL = 200
REDACTED = "[redacted]"
WITHHELD = "[details withheld]"
# Below this length a secret is too likely to occur inside ordinary words to be
# replaced in place; text containing it is withheld whole instead.
SHORT_SECRET = 4

# Web session states after the login attempt.
NO_SESSION = "none"  # no answer, or Odoo refused the login
FULL_SESSION = "full"  # logged in
PRE_SESSION = "pre-login"  # Odoo waits for a second factor
UNKNOWN_SESSION = "unknown"  # an answer this module cannot read


# DEBUG/INFO records of the HTTP stack and of this package carry request data:
# URLs, reason phrases, response headers (Set-Cookie) and server answers. A
# logger's own level does not stop an explicitly configured child logger, so
# the command uses the process-wide switch instead (see _quiet_transport_logs).
QUIET_BELOW = logging.WARNING

# The profile loader's own errors that name only what the caller typed.
_SAFE_RESOLUTION_ERRORS = (
    re.compile(r"Profile '[^']*' not found\."),
    re.compile(r"No Odoo profile specified or configured as default\."),
    re.compile(r"Profile '[^']*' is not available over HTTP\. .*"),
)


def resolution_error(profile: Optional[str], exc: BaseException) -> str:
    """A message for a profile that could not be resolved, without its contents.

    Validation errors of a malformed profile quote the rejected values, which
    can be a credential. Only the loader's fixed messages pass through.
    """
    text = str(exc)
    if isinstance(exc, ValueError) and any(p.fullmatch(text) for p in _SAFE_RESOLUTION_ERRORS):
        return text
    name = f"'{profile}'" if profile else "the default profile"
    return (
        f"Could not load {name}: its configuration is invalid. Check it with "
        "'odoo-mcp list-profiles' and fix it with 'odoo-mcp edit-profile'."
    )


@contextlib.contextmanager
def _quiet_transport_logs() -> Iterator[None]:
    """Drop every DEBUG and INFO record of the process while the export runs.

    ``logging.disable`` is checked by every logger before a record exists, so
    it also covers child loggers set to DEBUG on their own, loggers with their
    own handlers and ``propagate=False``, and loggers created during the call;
    a level on the ``httpx`` or ``httpcore`` parent covers none of those. The
    previous setting is restored afterwards. Being process-wide, it also
    silences other threads' sub-WARNING records for that time; the command is
    CLI-only, where nothing else runs.
    """
    previous = logging.root.manager.disable
    logging.disable(max(previous, QUIET_BELOW - 1))
    try:
        yield
    finally:
        logging.disable(previous)


class _Redactor:
    """Remove known secrets from any text that leaves this module."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._secrets: set[str] = set()
        self.add(secrets)

    def add(self, secrets: Iterable[str]) -> None:
        self._secrets.update(s for s in secrets if s)

    def __call__(self, text: Any, limit: int = MAX_DETAIL) -> str:
        """Sanitize untrusted text: known secrets out, whitespace folded, bounded."""
        value = str(text)
        if self.contains_short_secret(value):
            return WITHHELD
        value = self.scrub(value)
        value = re.sub(r"\s+", " ", value).strip()
        if len(value) > limit:
            value = value[: limit - 1].rstrip() + "…"
        return value

    def scrub(self, value: str) -> str:
        """Replace every known secret long enough to be replaced in place."""
        for secret in sorted(self._secrets, key=len, reverse=True):
            if len(secret) >= SHORT_SECRET:
                value = value.replace(secret, REDACTED)
        return value

    def contains_short_secret(self, value: str) -> bool:
        return any(secret in value for secret in self._secrets if len(secret) < SHORT_SECRET)

    def exception(self, exc: BaseException) -> str:
        detail = self(exc)
        return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _cookie_values(session: httpx.Client) -> list[str]:
    return [cookie.value for cookie in session.cookies.jar if cookie.value]


def _jsonrpc(session: httpx.Client, url: str, params: dict) -> Any:
    """POST a JSON-RPC ``call`` and return the decoded body."""
    response = session.post(url, json={"jsonrpc": "2.0", "method": "call", "params": params})
    response.raise_for_status()
    return response.json()


def _open_session(
    session: httpx.Client, base_url: str, database: str, login: str, password: str, redact: _Redactor
) -> tuple[Optional[str], str]:
    """Open a web session. Return (safe error or None, session state)."""
    state = UNKNOWN_SESSION
    try:
        body = _jsonrpc(
            session,
            f"{base_url}/web/session/authenticate",
            {"db": database, "login": login, "password": password},
        )
    except httpx.TransportError as exc:
        redact.add(_cookie_values(session))
        state = UNKNOWN_SESSION if _cookie_values(session) else NO_SESSION
        return f"Could not reach Odoo for the web login: {redact.exception(exc)}", state
    except Exception as exc:  # noqa: BLE001 - HTTP status or a body that is not JSON
        return f"Odoo answered the web login with an unexpected response ({type(exc).__name__}).", state
    finally:
        redact.add(_cookie_values(session))
    if (
        not isinstance(body, dict)
        or body.get("jsonrpc") != "2.0"
        or not set(body) <= {"jsonrpc", "id", "result", "error"}
    ):
        return "Odoo answered the web login with an unexpected response.", state
    if "error" in body:
        message = _native_error_message(body)
        if message is None or "result" in body:
            return "Odoo answered the web login with an unexpected response.", state
        return f"Odoo refused the web login: {redact(message)}", NO_SESSION
    result = body.get("result")
    uid = result.get("uid") if isinstance(result, dict) else None
    if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
        return None, FULL_SESSION
    if result == {"uid": None}:
        # Odoo's exact answer when the login needs a second factor, which a
        # non-interactive session cannot provide.
        return (
            "Odoo opened no full session for this user. A user with two-factor "
            "authentication cannot log in through /web/session/authenticate; "
            "use a profile whose user logs in with a password alone."
        ), PRE_SESSION
    # Every other shape is not one of Odoo's answers: the session state is unknown.
    return "Odoo answered the web login with an unexpected response.", state


def _native_error_message(body: dict) -> Optional[str]:
    """The message of an Odoo JSON-RPC error envelope, or None if it is not one.

    Odoo answers a refused login with ``{"error": {"code", "message", "data":
    {"name", "message", ...}}}``; a null, empty or foreign error is not that.
    """
    error = body.get("error")
    if not isinstance(error, dict) or not isinstance(error.get("message"), str) or not error["message"]:
        return None
    # "data" absent is fine; present, it must be an object (null is not).
    if "data" in error and not isinstance(error["data"], dict):
        return None
    detail = error.get("data", {}).get("message")
    return detail if isinstance(detail, str) and detail else error["message"]


def _close_session(session: httpx.Client, base_url: str) -> bool:
    """Destroy the web session. Return True only when Odoo confirms it."""
    try:
        body = _jsonrpc(session, f"{base_url}/web/session/destroy", {})
    except Exception:  # noqa: BLE001 - the caller reports an unconfirmed close
        return False
    # Odoo's destroy route returns None. Odoo 20 answers {"jsonrpc": "2.0",
    # "id": null, "result": null}; Odoo 19 leaves the null result out. Any
    # other shape, or any other result, proves nothing.
    return (
        isinstance(body, dict)
        and body.get("jsonrpc") == "2.0"
        and "error" not in body
        and body.get("result") is None
        and set(body) <= {"jsonrpc", "id", "result"}
    )


def _session_warning(state: str, closed: bool) -> Optional[str]:
    """Say truthfully what became of the web session."""
    if state == PRE_SESSION:
        # /web/session/destroy needs a logged-in user, so it cannot end a
        # pre-login session; that session grants no access.
        return (
            "Odoo keeps a pre-login session waiting for the second factor; it grants no "
            "access and ends when its lifetime on the server expires."
        )
    if state in (FULL_SESSION, UNKNOWN_SESSION) and not closed:
        return "Odoo did not confirm that the web session was closed; it ends when its lifetime on the server expires."
    return None


def _content_kind(content_type: str) -> str:
    """A fixed category for a Content-Type header; the header is never quoted."""
    value = content_type.lower()
    for marker, kind in (("zip", "a ZIP type"), ("html", "an HTML page"), ("json", "JSON"), ("text", "text")):
        if marker in value:
            return kind
    return "no known content type" if not value.strip() else "another content type"


def _describe_refusal(status: int, content_type: str) -> str:
    """Explain a non-archive answer from fixed text only: no body, no header."""
    kind = _content_kind(content_type)
    status = int(status)
    if status == 403:
        reason = "the user lacks Odoo administrator rights"
    elif status == 404:
        reason = "Odoo did not find the export wizard"
    elif status >= 500:
        reason = "Odoo failed while building the archive; the server log has the details"
    elif status == 200 and kind == "an HTML page":
        reason = "Odoo sent a web page instead of the archive, so the web session was not accepted"
    else:
        reason = "the answer is not a ZIP archive"
    return f"{EXPORT_ROUTE} answered HTTP {status} ({kind}): {reason}."


def _download(session: httpx.Client, base_url: str, wizard_id: int, output: Path) -> tuple[Optional[str], int]:
    """Stream the archive into ``output``. Return (safe error, bytes written)."""
    params = {"token": EXPORT_TOKEN, "active_id": wizard_id}
    with session.stream("GET", f"{base_url}{EXPORT_ROUTE}", params=params) as response:
        content_type = response.headers.get("content-type", "")
        if response.status_code != 200 or "zip" not in content_type:
            # An expired or missing session answers 200 with the HTML login
            # page, and a non-admin user gets 403: neither may become a .zip.
            return (_describe_refusal(response.status_code, content_type), 0)

        output.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".studio-export-", suffix=".zip", dir=output.parent)
        written = 0
        try:
            with os.fdopen(fd, "wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
                    written += len(chunk)
            if not zipfile.is_zipfile(tmp_name):
                return (f"{EXPORT_ROUTE} sent {written} bytes that are not a ZIP archive.", 0)
            os.replace(tmp_name, output)
            tmp_name = ""
        finally:
            if tmp_name and os.path.exists(tmp_name):
                os.unlink(tmp_name)
    return (None, written)


def _web_export(
    active: Any, password: str, wizard_id: int, output: Path, timeout: int, redact: _Redactor
) -> tuple[dict, list[str]]:
    """Log in, download and log out. Return the result and its warnings."""
    base_url = active.url.rstrip("/")
    warnings: list[str] = []
    written = 0
    error: Optional[str] = None
    state = NO_SESSION

    def remember_cookies(response: httpx.Response) -> None:
        # Every answer, not only the login, may set or rotate a cookie.
        redact.add(response.cookies.values())

    with httpx.Client(
        verify=active.ssl_verify(),
        timeout=timeout,
        follow_redirects=False,
        event_hooks={"response": [remember_cookies]},
    ) as session:
        try:
            error, state = _open_session(session, base_url, active.database, active.user, password, redact)
            if error is None:
                error, written = _download(session, base_url, wizard_id, output)
        except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised
            redact.add(_cookie_values(session))
            error = f"Studio export from '{active.database}' failed: {redact.exception(exc)}"
        finally:
            closed = state in (FULL_SESSION, UNKNOWN_SESSION) and _close_session(session, base_url)
            warning = _session_warning(state, closed)
            if warning:
                warnings.append(warning)
            redact.add(_cookie_values(session))
    if error:
        return {"success": False, "error": error}, warnings
    return {"success": True, "output": str(output), "bytes": written, "database": active.database}, warnings


def _wizard_data_ids(client: Any, wizard_id: int) -> list[int]:
    """Ids of the transient data rows Odoo created for this wizard."""
    rows = client.execute_kw(WIZARD_MODEL, "read", [[wizard_id]], {"fields": [WIZARD_DATA_FIELD]})
    if not rows:
        return []
    return [int(i) for i in rows[0].get(WIZARD_DATA_FIELD) or []]


def _cleanup(client: Any, wizard_id: int, data_ids: Optional[list[int]], redact: _Redactor) -> tuple[dict, list[str]]:
    """Delete this run's wizard and its data rows. Return extra fields, warnings."""
    extra: dict[str, Any] = {}
    warnings: list[str] = []
    try:
        client.unlink(WIZARD_MODEL, [wizard_id])
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised
        extra["leftover_wizard_id"] = wizard_id
        warnings.append(
            f"Could not delete {WIZARD_MODEL} {wizard_id} ({redact.exception(exc)}). It is a transient "
            "record that Odoo's vacuum normally removes; delete it by hand if the database is audited."
        )
    if data_ids is None:
        warnings.append(
            f"Could not read which {WIZARD_DATA_MODEL} rows Odoo created for wizard {wizard_id}; "
            "they are transient and Odoo's vacuum removes them."
        )
    elif data_ids:
        try:
            client.unlink(WIZARD_DATA_MODEL, data_ids)
        except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised
            extra["leftover_wizard_data_ids"] = data_ids
            warnings.append(
                f"Could not delete {len(data_ids)} {WIZARD_DATA_MODEL} rows ({redact.exception(exc)}). "
                "They are transient and Odoo's vacuum removes them."
            )
    return extra, warnings


def op_studio_export(output: str, profile: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Save the Studio customizations of the profile's database as a ZIP file.

    Args:
        output: Path of the ZIP file to write. Written atomically: a failed
            download never leaves a partial or HTML file at this path.
        profile: Profile name; the default profile when omitted.
        timeout: Seconds allowed for each HTTP request.

    Returns:
        ``{"success": True, "output", "bytes", "database"}``, or an error dict
        with ``success=False``. On success and on failure alike, cleanup
        problems add ``warning``, plus ``leftover_wizard_id`` and
        ``leftover_wizard_data_ids`` when rows could not be deleted.
    """
    try:
        active = operations.resolve_active_profile(profile)
    except Exception as exc:  # noqa: BLE001 - a malformed profile must not raise its values either
        return {"success": False, "error": resolution_error(profile, exc)}

    password = active.password.get_secret_value() if active.password else ""
    api_key = active.api_key.get_secret_value() if active.api_key else ""
    redact = _Redactor([password, api_key])
    # Single exit once the secrets are known: whatever _export() returns, on
    # any path, crosses the same outbound boundary.
    with _quiet_transport_logs():
        return _outbound(_export(active, profile, password, Path(output), timeout, redact), redact)


def _export(active: Any, profile: Optional[str], password: str, output: Path, timeout: int, redact: _Redactor) -> dict:
    """Everything after the profile is resolved; the caller sanitizes the result."""
    denied = operations.check_permission("studio_export", profile)
    if denied:
        return denied
    if not password:
        return {
            "success": False,
            "error": (
                f"Profile '{active.name}' has no password. The Studio export is served to a web "
                "session, and Odoo accepts only the user's password for that login (an API key "
                "works for RPC, not for a web session). Add a password with "
                f"'odoo-mcp edit-profile {active.name}' or use another profile."
            ),
        }

    try:
        client = operations._get_client(profile)
        if not client.execute_kw("ir.model", "search_count", [[("model", "=", WIZARD_MODEL)]], {}):
            return {
                "success": False,
                "error": (
                    f"'{WIZARD_MODEL}' does not exist on '{active.database}': "
                    "Odoo Studio (web_studio) is not installed."
                ),
            }
        if not client.execute_kw("ir.module.module", "search_count", [[("name", "=", STUDIO_MODULE)]], {}):
            return {
                "success": False,
                "error": (
                    f"'{active.database}' has no '{STUDIO_MODULE}' module, so Studio holds no "
                    "customizations to export. Nothing was written."
                ),
            }
        wizard_id = client.create(WIZARD_MODEL, {})
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised
        return {
            "success": False,
            "error": f"Could not prepare the Studio export on '{active.database}': {redact.exception(exc)}",
        }

    data_ids: Optional[list[int]] = None
    warnings: list[str] = []
    result: dict[str, Any] = {"success": False, "error": "Studio export did not run."}
    try:
        try:
            data_ids = _wizard_data_ids(client, wizard_id)
        except Exception:  # noqa: BLE001 - reported as a cleanup warning
            data_ids = None
        result, web_warnings = _web_export(active, password, wizard_id, output, timeout, redact)
        warnings.extend(web_warnings)
    except Exception as exc:  # noqa: BLE001 - reported to the caller, never raised
        result = {"success": False, "error": f"Studio export from '{active.database}' failed: {redact.exception(exc)}"}
    finally:
        extra, cleanup_warnings = _cleanup(client, wizard_id, data_ids, redact)
        result.update(extra)
        warnings.extend(cleanup_warnings)

    client_warning = getattr(client, "last_warning", None)
    if client_warning:
        warnings.insert(0, redact(client_warning, limit=500))
    if warnings:
        result["warning"] = " ".join(warnings)
    return result


def _outbound(result: dict, redact: _Redactor) -> dict:
    """The last boundary: op_studio_export() returns every result through it.

    Secrets learned late (a cookie set by the logout answer) may sit in text
    built earlier, so the same policy runs again here: long secrets are
    replaced in place, and an error or warning holding a short one is
    withheld whole.
    """
    for key, value in list(result.items()):
        if not isinstance(value, str):
            continue
        if key in ("error", "warning") and redact.contains_short_secret(value):
            result[key] = (
                f"Studio export {'failed' if key == 'error' else 'warning'}: {WITHHELD}, "
                "because the text held a credential."
            )
        else:
            result[key] = redact.scrub(value)
    return result
