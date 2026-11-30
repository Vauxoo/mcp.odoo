"""studio-export: the Studio archive comes from a web session, never over RPC.

The Odoo RPC client is mocked; the web session is served by pytest-httpx, so
every request the operation sends to Odoo's web controllers is asserted.
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import logging
import threading
import zipfile
from unittest.mock import MagicMock, call, patch

import httpx
import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from odoo_mcp_multi.cli import main
from odoo_mcp_multi.config import OdooProfile, ProfilePermissions
from odoo_mcp_multi.studio_export import op_studio_export

URL = "https://odoo.example.com"
PASSWORD = "s3cret-pass"
COOKIE = "sid-0123456789abcdef"
API_KEY = "k" * 40
AUTH = f"{URL}/web/session/authenticate"
DESTROY = f"{URL}/web/session/destroy"
EXPORT_PREFIX = f"{URL}/web_studio/export"


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("studio_customization/__manifest__.py", "{'name': 'Studio customizations'}")
    return buf.getvalue()


def _profile(**overrides) -> OdooProfile:
    data = {
        "name": "acme",
        "url": URL,
        "database": "acme-prod",
        "user": "admin",
        "password": SecretStr(PASSWORD),
    }
    data.update(overrides)
    return OdooProfile(**data)


WIZARD_DATA_IDS = [11, 12]


@pytest.fixture
def rpc():
    """RPC client: Studio installed with customizations, wizard 7 created with
    data rows 11 and 12, deletion succeeds."""
    client = MagicMock()
    client.last_warning = None
    client.counts = {"ir.model": 1, "ir.module.module": 1}

    def execute_kw(model, method, args, kwargs):
        if method == "search_count":
            return client.counts[model]
        if (model, method) == ("studio.export.wizard", "read"):
            return [{"id": args[0][0], "default_export_data": list(WIZARD_DATA_IDS)}]
        raise AssertionError(f"unexpected RPC {model}.{method}")

    client.execute_kw.side_effect = execute_kw
    client.create.return_value = 7
    client.unlink.return_value = True
    return client


@pytest.fixture
def wired(rpc):
    """Route profile resolution and the RPC client to the fakes."""

    def _wire(profile: OdooProfile):
        return (
            patch("odoo_mcp_multi.operations.resolve_active_profile", return_value=profile),
            patch("odoo_mcp_multi.operations._get_client", return_value=rpc),
        )

    return _wire


def _run(wired, profile, tmp_path, name="out/customizations.zip"):
    p1, p2 = wired(profile)
    with p1, p2:
        return op_studio_export(output=str(tmp_path / name), profile=profile.name)


def _nothing_left(directory) -> bool:
    """No archive and no temporary file survived a failed download."""
    return not directory.exists() or list(directory.iterdir()) == []


def _ok_session(httpx_mock, destroy=None):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        headers={"set-cookie": f"session_id={COOKIE}; Path=/"},
        json={"jsonrpc": "2.0", "result": {"uid": 2}},
    )
    httpx_mock.add_response(url=DESTROY, method="POST", **(destroy or {"json": {"jsonrpc": "2.0", "result": None}}))


EXPORT = f"{EXPORT_PREFIX}?token=odoo-mcp-studio-export&active_id=7"


def test_downloads_the_archive_and_deletes_the_wizard(httpx_mock, wired, rpc, tmp_path):
    _ok_session(httpx_mock)
    payload = _zip_bytes()
    httpx_mock.add_response(
        url=f"{EXPORT_PREFIX}?token=odoo-mcp-studio-export&active_id=7",
        headers={"content-type": "application/zip"},
        content=payload,
    )

    result = _run(wired, _profile(), tmp_path)

    assert result == {
        "success": True,
        "output": str(tmp_path / "out/customizations.zip"),
        "bytes": len(payload),
        "database": "acme-prod",
    }
    assert (tmp_path / "out/customizations.zip").read_bytes() == payload
    rpc.create.assert_called_once_with("studio.export.wizard", {})
    # The wizard and exactly the data rows Odoo created for it are deleted.
    assert rpc.unlink.call_args_list == [
        call("studio.export.wizard", [7]),
        call("studio.export.wizard.data", WIZARD_DATA_IDS),
    ]
    login = json.loads(httpx_mock.get_requests(url=AUTH)[0].content)
    assert login["params"] == {"db": "acme-prod", "login": "admin", "password": PASSWORD}
    # The web session is closed, and the credential is nowhere in the result.
    assert httpx_mock.get_requests(url=DESTROY)
    assert PASSWORD not in json.dumps(result)


def test_api_key_only_profile_is_refused_before_any_write(httpx_mock, wired, rpc, tmp_path):
    profile = _profile(password=None, api_key=SecretStr("k" * 40), protocol="json2")

    result = _run(wired, profile, tmp_path)

    assert result["success"] is False
    assert "API key" in result["error"] and "edit-profile acme" in result["error"]
    rpc.create.assert_not_called()
    assert httpx_mock.get_requests() == []


def test_missing_studio_writes_nothing(httpx_mock, wired, rpc, tmp_path):
    rpc.counts["ir.model"] = 0

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "web_studio" in result["error"]
    rpc.create.assert_not_called()
    assert httpx_mock.get_requests() == []


def test_login_page_is_never_saved_as_a_zip(httpx_mock, wired, rpc, tmp_path):
    """An expired session answers 200 with HTML; the target path stays absent."""
    _ok_session(httpx_mock)
    httpx_mock.add_response(
        url=f"{EXPORT_PREFIX}?token=odoo-mcp-studio-export&active_id=7",
        headers={"content-type": "text/html; charset=utf-8"},
        text="<html><form action='/web/login'></form></html>",
    )

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "an HTML page" in result["error"] and "web page" in result["error"]
    assert "<form" not in result["error"]
    assert not (tmp_path / "out/customizations.zip").exists()
    assert _nothing_left(tmp_path / "out")
    assert call("studio.export.wizard.data", WIZARD_DATA_IDS) in rpc.unlink.call_args_list


def test_body_that_is_not_a_zip_is_discarded(httpx_mock, wired, rpc, tmp_path):
    _ok_session(httpx_mock)
    httpx_mock.add_response(
        url=f"{EXPORT_PREFIX}?token=odoo-mcp-studio-export&active_id=7",
        headers={"content-type": "application/zip"},
        content=b"not a zip",
    )

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "not a ZIP" in result["error"]
    assert _nothing_left(tmp_path / "out")
    assert httpx_mock.get_requests(url=DESTROY)


def test_two_factor_user_gets_a_clear_error_and_the_wizard_is_removed(httpx_mock, wired, rpc, tmp_path):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        headers={"set-cookie": f"session_id={COOKIE}; Path=/"},
        json={"jsonrpc": "2.0", "result": {"uid": None}},
    )

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "two-factor" in result["error"]
    # destroy needs a logged-in user, so it is not sent; the pre-login
    # session left behind is reported instead of claimed closed.
    assert httpx_mock.get_requests(url=DESTROY) == []
    assert "pre-login session" in result["warning"]
    assert COOKIE not in json.dumps(result)
    assert call("studio.export.wizard", [7]) in rpc.unlink.call_args_list


def test_rejected_login_reports_odoo_message(httpx_mock, wired, rpc, tmp_path):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        json={"jsonrpc": "2.0", "error": {"message": "Odoo Server Error", "data": {"message": "Access Denied"}}},
    )

    result = _run(wired, _profile(), tmp_path)

    assert result == {"success": False, "error": "Odoo refused the web login: Access Denied"}
    assert httpx_mock.get_requests(url=DESTROY) == []
    assert call("studio.export.wizard", [7]) in rpc.unlink.call_args_list


def test_failed_cleanup_reports_the_leftover_wizard(httpx_mock, wired, rpc, tmp_path):
    _ok_session(httpx_mock)
    httpx_mock.add_response(
        url=f"{EXPORT_PREFIX}?token=odoo-mcp-studio-export&active_id=7",
        headers={"content-type": "application/zip"},
        content=_zip_bytes(),
    )
    rpc.unlink.side_effect = RuntimeError("access denied")

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is True
    assert result["leftover_wizard_id"] == 7
    assert result["leftover_wizard_data_ids"] == WIZARD_DATA_IDS
    assert "studio.export.wizard 7" in result["warning"]


def test_granular_profile_needs_studio_export_permission(httpx_mock, wired, rpc, tmp_path):
    profile = _profile(permissions=ProfilePermissions(mode="granular", allowed_operations=["create", "unlink"]))

    with patch("odoo_mcp_multi.operations.resolve_active_profile", return_value=profile):
        result = op_studio_export(output=str(tmp_path / "x.zip"), profile="acme")

    assert result == {"success": False, "error": "Operation 'studio_export' is not allowed for profile 'acme'."}
    rpc.create.assert_not_called()


def test_database_without_studio_customizations_writes_nothing(httpx_mock, wired, rpc, tmp_path):
    """The export controller creates studio_customization when it is absent."""
    rpc.counts["ir.module.module"] = 0

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "studio_customization" in result["error"] and "Nothing was written" in result["error"]
    rpc.create.assert_not_called()
    rpc.unlink.assert_not_called()
    assert httpx_mock.get_requests() == []


# --- No credential crosses the error boundary -------------------------------


def _assert_no_secret(*texts):
    for text in texts:
        assert PASSWORD not in text
        assert COOKIE not in text
        assert API_KEY not in text


def test_login_error_echoing_the_password_is_redacted(httpx_mock, wired, rpc, tmp_path, caplog):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        json={"jsonrpc": "2.0", "error": {"message": "x", "data": {"message": f"bad password {PASSWORD}"}}},
    )

    result = _run(wired, _profile(api_key=SecretStr(API_KEY)), tmp_path)

    assert result["success"] is False
    assert "[redacted]" in result["error"]
    _assert_no_secret(json.dumps(result), caplog.text)


def test_refusal_body_is_never_quoted(httpx_mock, wired, rpc, tmp_path, caplog):
    _ok_session(httpx_mock)
    httpx_mock.add_response(
        url=EXPORT,
        status_code=403,
        headers={"content-type": "text/html"},
        text=f"<p>Forbidden session_id={COOKIE} password={PASSWORD}</p>",
    )

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "HTTP 403" in result["error"] and "administrator" in result["error"]
    assert "Forbidden" not in result["error"]
    _assert_no_secret(json.dumps(result), caplog.text)


def test_exceptions_during_download_and_cleanup_are_redacted(httpx_mock, wired, rpc, tmp_path, caplog):
    _ok_session(httpx_mock)
    httpx_mock.add_exception(httpx.ReadError(f"reset while sending cookie {COOKIE}"), url=EXPORT)
    rpc.unlink.side_effect = RuntimeError(f"cannot delete, login {PASSWORD}")

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "ReadError" in result["error"]
    assert result["leftover_wizard_id"] == 7
    _assert_no_secret(json.dumps(result), caplog.text)
    # The session was logged in, so it is still destroyed.
    assert httpx_mock.get_requests(url=DESTROY)


def test_preparation_error_is_redacted(httpx_mock, wired, rpc, tmp_path):
    rpc.create.side_effect = RuntimeError(f"Access Denied for {PASSWORD}")

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "Could not prepare" in result["error"]
    _assert_no_secret(json.dumps(result))


def test_refusal_headers_are_never_quoted(httpx_mock, wired, rpc, tmp_path):
    _ok_session(httpx_mock)
    httpx_mock.add_response(
        url=EXPORT,
        status_code=403,
        headers={"content-type": f"text/html; p={PASSWORD}; k={API_KEY}; s={COOKIE}; pad={'x' * 20000}"},
        text="no",
    )
    p1, p2 = wired(_profile(api_key=SecretStr(API_KEY)))

    with p1, p2:
        result = runner.invoke(main, ["studio-export", "-p", "acme", "-o", str(tmp_path / "c.zip"), "--yes"])

    assert result.exit_code == 1
    assert "HTTP 403 (an HTML page)" in result.output
    assert len(result.output) < 1000
    _assert_no_secret(result.output)


def test_short_password_is_never_printed(httpx_mock, wired, rpc, tmp_path):
    rpc.create.side_effect = RuntimeError("login xyz refused")

    result = _run(wired, _profile(password=SecretStr("xyz")), tmp_path)

    assert result["success"] is False
    assert "xyz" not in json.dumps(result)
    assert "[details withheld]" in result["error"]


def test_cookie_set_after_the_login_is_redacted_too(httpx_mock, wired, rpc, tmp_path):
    rotated = "rotated-sid-77777777"
    _ok_session(httpx_mock)
    httpx_mock.add_response(
        url=EXPORT,
        headers={"content-type": "application/zip", "set-cookie": f"session_id={rotated}; Path=/"},
        content=_zip_bytes(),
    )
    rpc.unlink.side_effect = RuntimeError(f"cannot delete with session {rotated}")

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is True
    assert rotated not in json.dumps(result)
    assert "[redacted]" in result["warning"]


@pytest.mark.parametrize(
    "body",
    [{}, {"status": "proxy-ok"}, {"jsonrpc": "2.0", "result": False}],
    ids=["empty", "unrelated", "result-false"],
)
def test_destroy_answer_that_is_not_odoos_is_not_a_confirmation(httpx_mock, wired, rpc, tmp_path, body):
    _ok_session(httpx_mock, destroy={"json": body})
    httpx_mock.add_response(url=EXPORT, headers={"content-type": "application/zip"}, content=_zip_bytes())

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is True
    assert "did not confirm that the web session was closed" in result["warning"]


@pytest.mark.parametrize(
    "body",
    [{}, {"jsonrpc": "2.0"}, {"jsonrpc": "2.0", "result": "ok"}, {"jsonrpc": "2.0", "result": {"uid": "2"}}],
    ids=["empty", "no-result", "string-result", "string-uid"],
)
def test_malformed_login_answer_is_unknown_not_pre_login(httpx_mock, wired, rpc, tmp_path, body):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        headers={"set-cookie": f"session_id={COOKIE}; Path=/"},
        json=body,
    )
    httpx_mock.add_response(url=DESTROY, method="POST", json={"jsonrpc": "2.0", "result": None})

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "unexpected response" in result["error"]
    assert httpx_mock.get_requests(url=DESTROY)
    assert "pre-login" not in json.dumps(result)


@pytest.mark.parametrize("cookie", ["q7z", "late-cookie-88888888"], ids=["short", "long"])
def test_cookie_learned_at_logout_is_kept_out_of_earlier_errors(httpx_mock, wired, rpc, tmp_path, cookie):
    """The download error is built before the logout answer sets this cookie."""
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        headers={"set-cookie": f"session_id={COOKIE}; Path=/"},
        json={"jsonrpc": "2.0", "result": {"uid": 2}},
    )
    httpx_mock.add_exception(httpx.ReadError(f"reset near {cookie}"), url=EXPORT)
    httpx_mock.add_response(
        url=DESTROY,
        method="POST",
        headers={"set-cookie": f"session_id={cookie}; Path=/"},
        json={"jsonrpc": "2.0", "result": None},
    )
    p1, p2 = wired(_profile())

    with p1, p2:
        result = runner.invoke(main, ["studio-export", "-p", "acme", "-o", str(tmp_path / "c.zip"), "--yes"])

    assert result.exit_code == 1
    assert cookie not in result.output
    assert ("withheld" if len(cookie) < 4 else "[redacted]") in result.output
    assert call("studio.export.wizard", [7]) in rpc.unlink.call_args_list


@pytest.mark.parametrize(
    "body",
    [
        {"jsonrpc": "2.0", "result": {"uid": None, "status": "proxy-ok"}},
        {"jsonrpc": "2.0", "error": None},
        {"jsonrpc": "2.0", "error": {}},
        {"jsonrpc": "2.0", "error": {"reason": "proxy"}},
        {"jsonrpc": "1.0", "error": {"message": "Odoo Server Error"}},
    ],
    ids=["uid-none-extra-key", "error-null", "error-empty", "error-unrelated", "wrong-version"],
)
@pytest.mark.parametrize("destroy_ok", [True, False], ids=["destroy-ok", "destroy-unconfirmed"])
def test_login_answer_close_to_odoos_is_still_unknown(httpx_mock, wired, rpc, tmp_path, body, destroy_ok):
    httpx_mock.add_response(url=AUTH, method="POST", headers={"set-cookie": f"session_id={COOKIE}; Path=/"}, json=body)
    httpx_mock.add_response(url=DESTROY, method="POST", json={"jsonrpc": "2.0", "result": None} if destroy_ok else {})

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "unexpected response" in result["error"]
    assert len(httpx_mock.get_requests(url=DESTROY)) == 1
    assert "pre-login" not in json.dumps(result)
    if destroy_ok:
        assert "warning" not in result
    else:
        assert "did not confirm that the web session was closed" in result["warning"]


def test_odoo_refused_login_keeps_its_message(httpx_mock, wired, rpc, tmp_path):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        json={
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": 200,
                "message": "Odoo Server Error",
                "data": {"name": "odoo.exceptions.AccessDenied", "message": "Access Denied"},
            },
        },
    )

    result = _run(wired, _profile(), tmp_path)

    assert result["error"] == "Odoo refused the web login: Access Denied"
    assert httpx_mock.get_requests(url=DESTROY) == []


@pytest.mark.parametrize("length", ["short", "long"])
@pytest.mark.parametrize(
    "guard",
    [
        "denied",
        "no-password",
        "missing-studio-password",
        "missing-studio-key",
        "missing-module-password",
        "missing-module-key",
    ],
)
def test_guard_messages_cross_the_same_boundary(httpx_mock, wired, rpc, tmp_path, guard, length):
    """Every return after the secrets are known goes through one sanitizer."""
    secret = "k9q" if length == "short" else "credential-marker-424242"
    key = SecretStr(secret if guard.endswith("key") or guard == "no-password" else API_KEY)
    if guard == "denied":
        permissions = ProfilePermissions(mode="granular", allowed_operations=["search_read"])
        profile = _profile(name=f"acme-{secret}", password=SecretStr(secret), permissions=permissions)
    elif guard == "no-password":
        profile = _profile(name=f"acme-{secret}", password=None, api_key=key, protocol="json2")
    else:
        password = SecretStr(secret) if guard.endswith("password") else SecretStr(PASSWORD)
        profile = _profile(database=f"db-{secret}", password=password, api_key=key)
        rpc.counts["ir.model" if "studio" in guard else "ir.module.module"] = 0
    old = tmp_path / "c.zip"
    old.write_bytes(b"old archive")
    p1, p2 = wired(profile)

    with p1, p2:
        op = op_studio_export(output=str(old), profile=profile.name)
        cli = runner.invoke(main, ["studio-export", "-p", profile.name, "-o", str(old), "--yes"])

    assert op["success"] is False and cli.exit_code == 1
    assert secret not in json.dumps(op) and secret not in cli.output
    rpc.create.assert_not_called()
    rpc.unlink.assert_not_called()
    assert httpx_mock.get_requests() == []
    assert old.read_bytes() == b"old archive"


@pytest.mark.parametrize(
    "error, recognized",
    [
        ({"message": "Odoo Server Error"}, True),
        ({"message": "Odoo Server Error", "data": {}}, True),
        ({"message": "Odoo Server Error", "data": {"message": "Access Denied"}}, True),
        ({"message": "Odoo Server Error", "data": None}, False),
        ({"message": "Odoo Server Error", "data": False}, False),
        ({"message": "Odoo Server Error", "data": 0}, False),
        ({"message": "Odoo Server Error", "data": ""}, False),
        ({"message": "Odoo Server Error", "data": []}, False),
    ],
    ids=["absent", "empty-dict", "dict", "null", "false", "zero", "string", "list"],
)
@pytest.mark.parametrize("destroy_ok", [True, False], ids=["destroy-ok", "destroy-unconfirmed"])
def test_refusal_data_member_presence_and_type(httpx_mock, wired, rpc, tmp_path, error, recognized, destroy_ok):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        headers={"set-cookie": f"session_id={COOKIE}; Path=/"},
        json={"jsonrpc": "2.0", "id": None, "error": error},
    )
    if not recognized:
        httpx_mock.add_response(
            url=DESTROY, method="POST", json={"jsonrpc": "2.0", "result": None} if destroy_ok else {}
        )

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    if recognized:
        assert result["error"].startswith("Odoo refused the web login:")
        assert httpx_mock.get_requests(url=DESTROY) == []
        assert "warning" not in result
    else:
        assert "unexpected response" in result["error"]
        assert len(httpx_mock.get_requests(url=DESTROY)) == 1
        assert ("warning" in result) is (not destroy_ok)


# --- The web session is closed, or the result says it may not be ------------


@pytest.mark.parametrize(
    "destroy",
    [
        {"status_code": 403, "text": "Forbidden"},
        {"json": {"jsonrpc": "2.0", "error": {"message": "Session expired"}}},
        {"text": "<html>not json</html>"},
    ],
    ids=["http-403", "rpc-error", "not-json"],
)
def test_unconfirmed_session_close_is_reported(httpx_mock, wired, rpc, tmp_path, destroy):
    _ok_session(httpx_mock, destroy=destroy)
    httpx_mock.add_response(url=EXPORT, headers={"content-type": "application/zip"}, content=_zip_bytes())

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is True
    assert "did not confirm that the web session was closed" in result["warning"]


def test_session_close_timeout_is_reported(httpx_mock, wired, rpc, tmp_path):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        headers={"set-cookie": f"session_id={COOKIE}; Path=/"},
        json={"jsonrpc": "2.0", "result": {"uid": 2}},
    )
    httpx_mock.add_response(url=EXPORT, headers={"content-type": "application/zip"}, content=_zip_bytes())
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=DESTROY)

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is True
    assert "did not confirm" in result["warning"]


@pytest.mark.parametrize(
    "body",
    [{"jsonrpc": "2.0", "id": None, "result": None}, {"jsonrpc": "2.0", "id": None}],
    ids=["odoo-20", "odoo-19"],
)
def test_confirmed_session_close_adds_no_warning(httpx_mock, wired, rpc, tmp_path, body):
    """Odoo 19 omits the null result of /web/session/destroy; 20 sends it."""
    _ok_session(httpx_mock, destroy={"json": body})
    httpx_mock.add_response(url=EXPORT, headers={"content-type": "application/zip"}, content=_zip_bytes())

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is True
    assert "warning" not in result


def test_unreadable_login_answer_still_closes_the_session(httpx_mock, wired, rpc, tmp_path):
    """A cookie arrived with a body that is not JSON: the session may exist."""
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        headers={"set-cookie": f"session_id={COOKIE}; Path=/"},
        text="<html>proxy page</html>",
    )
    httpx_mock.add_response(url=DESTROY, method="POST", json={"jsonrpc": "2.0", "result": None})

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is False
    assert "unexpected response" in result["error"]
    assert httpx_mock.get_requests(url=DESTROY)
    assert "warning" not in result
    _assert_no_secret(json.dumps(result))


def test_unreadable_wizard_data_is_reported_not_guessed(httpx_mock, wired, rpc, tmp_path):
    _ok_session(httpx_mock)
    httpx_mock.add_response(url=EXPORT, headers={"content-type": "application/zip"}, content=_zip_bytes())
    original = rpc.execute_kw.side_effect

    def execute_kw(model, method, args, kwargs):
        if method == "read":
            raise RuntimeError("read denied")
        return original(model, method, args, kwargs)

    rpc.execute_kw.side_effect = execute_kw

    result = _run(wired, _profile(), tmp_path)

    assert result["success"] is True
    assert rpc.unlink.call_args_list == [call("studio.export.wizard", [7])]
    assert "studio.export.wizard.data" in result["warning"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

runner = CliRunner()


@patch("odoo_mcp_multi.cli.op_studio_export")
def test_cli_with_yes_runs_the_export(mock_op):
    mock_op.return_value = {"success": True, "output": "c.zip", "bytes": 10, "database": "acme-prod"}

    result = runner.invoke(main, ["studio-export", "-p", "acme", "-o", "c.zip", "--yes"])

    assert result.exit_code == 0
    assert json.loads(result.output)["bytes"] == 10
    mock_op.assert_called_once_with(output="c.zip", profile="acme")


@patch("odoo_mcp_multi.cli.op_studio_export")
@patch("odoo_mcp_multi.cli.resolve_profile", return_value=_profile())
def test_cli_without_terminal_requires_yes(_resolve, mock_op):
    result = runner.invoke(main, ["studio-export", "-p", "acme"])

    assert result.exit_code == 1
    assert "--yes" in result.output
    mock_op.assert_not_called()


@patch("odoo_mcp_multi.cli.op_studio_export")
def test_cli_reports_failure_with_exit_code_1(mock_op):
    mock_op.return_value = {"success": False, "error": "Odoo refused the web login: Access Denied"}

    result = runner.invoke(main, ["studio-export", "--yes"])

    assert result.exit_code == 1
    assert "Access Denied" in result.output


@pytest.mark.parametrize("download_fails", [True, False], ids=["download-fails", "download-ok"])
def test_cli_keeps_cleanup_facts_when_the_wizard_survives(httpx_mock, wired, rpc, tmp_path, download_fails):
    _ok_session(httpx_mock)
    if download_fails:
        httpx_mock.add_response(url=EXPORT, status_code=403, headers={"content-type": "text/html"}, text="no")
    else:
        httpx_mock.add_response(url=EXPORT, headers={"content-type": "application/zip"}, content=_zip_bytes())
    rpc.unlink.side_effect = RuntimeError(f"denied {PASSWORD}")
    p1, p2 = wired(_profile())

    with p1, p2:
        result = runner.invoke(main, ["studio-export", "-p", "acme", "-o", str(tmp_path / "c.zip"), "--yes"])

    assert result.exit_code == (1 if download_fails else 0)
    assert "studio.export.wizard 7" in result.output
    if download_fails:
        assert '"leftover_wizard_id": 7' in result.output
    else:
        assert json.loads(result.stdout)["leftover_wizard_id"] == 7
    _assert_no_secret(result.output)


def test_cli_keeps_cleanup_facts_when_login_fails(httpx_mock, wired, rpc, tmp_path):
    httpx_mock.add_response(
        url=AUTH,
        method="POST",
        json={"jsonrpc": "2.0", "error": {"message": "x", "data": {"message": "Access Denied"}}},
    )
    rpc.unlink.side_effect = RuntimeError("denied")
    p1, p2 = wired(_profile())

    with p1, p2:
        result = runner.invoke(main, ["studio-export", "-p", "acme", "-o", str(tmp_path / "c.zip"), "--yes"])

    assert result.exit_code == 1
    assert "Access Denied" in result.output
    assert '"leftover_wizard_id": 7' in result.output


# ---------------------------------------------------------------------------
# Channels outside the result: the profile loader and dependency logs
# ---------------------------------------------------------------------------


def _write_profiles(home, profile: dict):
    config_dir = home / ".config" / "odoo-mcp"
    config_dir.mkdir(parents=True)
    (config_dir / "profiles.json").write_text(
        json.dumps({"default_profile": profile["name"], "profiles": {profile["name"]: profile}})
    )


@pytest.mark.parametrize("secret", ["q8w", "loader-marker-5150"], ids=["short", "long"])
@pytest.mark.parametrize("field", ["verify", "permissions"])
@pytest.mark.parametrize("yes", [True, False], ids=["yes", "confirm"])
def test_malformed_profile_values_are_never_echoed(tmp_path, monkeypatch, secret, field, yes):
    """Validation errors quote rejected values; one of them is the password here."""
    monkeypatch.setenv("HOME", str(tmp_path))
    profile = {"name": "bad", "url": "http://127.0.0.1:9", "database": "db", "user": "u", "password": secret}
    if field == "verify":
        profile["verify"] = f"not-a-bool-{secret}"
    else:
        profile["permissions"] = {"mode": "granular", "allowed_operations": [secret]}
    _write_profiles(tmp_path, profile)

    with patch("odoo_mcp_multi.operations.create_client") as create_client:
        op = op_studio_export(output=str(tmp_path / "c.zip"), profile="bad")
        cli = runner.invoke(main, ["studio-export", "-p", "bad", *(["--yes"] if yes else [])])

    assert op["success"] is False and "configuration is invalid" in op["error"]
    assert cli.exit_code == 1 and "configuration is invalid" in cli.output
    assert secret not in op["error"] and secret not in cli.output
    create_client.assert_not_called()


def test_missing_profile_keeps_its_plain_message(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_profiles(tmp_path, {"name": "ok", "url": "http://127.0.0.1:9", "database": "db", "password": "pw-1234"})

    op = op_studio_export(output=str(tmp_path / "c.zip"), profile="nope")

    assert op == {"success": False, "error": "Profile 'nope' not found."}


class _FakeOdoo(http.server.BaseHTTPRequestHandler):
    """A real HTTP server for the web session: real httpx and httpcore run."""

    cookie = "loopback-session-31337"

    def log_message(self, *args):  # keep test output quiet
        pass

    def _json(self, body, cookie=False):
        data = json.dumps(body).encode()
        self.send_response(200, "OK")
        self.send_header("Content-Type", "application/json")
        if cookie:
            self.send_header("Set-Cookie", f"session_id={self.cookie}; Path=/")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/web/session/authenticate":
            self._json({"jsonrpc": "2.0", "id": None, "result": {"uid": 2}}, cookie=True)
        else:
            self._json({"jsonrpc": "2.0", "id": None, "result": None})

    def do_GET(self):
        data = _zip_bytes()
        self.send_response(200, "OK")
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def loopback():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeOdoo)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.mark.parametrize("root_level", [logging.WARNING, logging.DEBUG], ids=["root-warning", "root-debug"])
@pytest.mark.parametrize(
    "setup",
    ["inherit", "parent-debug", "child-debug", "child-own-handler", "version-child-debug"],
)
def test_transport_logs_never_carry_secrets(loopback, wired, rpc, tmp_path, root_level, setup):
    """Real httpx/httpcore against a loopback server that sets a session cookie."""
    root = logging.getLogger()
    collect = _Collect()
    names = ["httpcore", "httpcore.http11", "odoo_mcp_multi.version"]
    saved = {n: (logging.getLogger(n).level, logging.getLogger(n).propagate) for n in names}
    saved_root, saved_disable = root.level, logging.root.manager.disable
    root.setLevel(root_level)
    root.addHandler(collect)
    child = logging.getLogger("httpcore.http11")
    if setup == "parent-debug":
        logging.getLogger("httpcore").setLevel(logging.DEBUG)
    elif setup in ("child-debug", "child-own-handler"):
        child.setLevel(logging.DEBUG)
    if setup == "child-own-handler":
        child.addHandler(collect)
        child.propagate = False
    if setup == "version-child-debug":
        logging.getLogger("odoo_mcp_multi.version").setLevel(logging.DEBUG)

        def detect(*_args, **_kwargs):
            # What the real client does while it is built: version detection logs at DEBUG.
            logging.getLogger("odoo_mcp_multi.version").debug("Detected Odoo v%s %s", PASSWORD, API_KEY)
            return rpc

        rpc_patch = patch("odoo_mcp_multi.operations._get_client", side_effect=detect)
    else:
        rpc_patch = contextlib.nullcontext()
    p1, p2 = wired(_profile(url=loopback, api_key=SecretStr(API_KEY)))
    try:
        with p1, p2, rpc_patch:
            cli = runner.invoke(main, ["studio-export", "-p", "acme", "-o", str(tmp_path / "c.zip"), "--yes"])
        after_disable = logging.root.manager.disable
    finally:
        root.removeHandler(collect)
        child.removeHandler(collect)
        root.setLevel(saved_root)
        for n, (level, propagate) in saved.items():
            logging.getLogger(n).setLevel(level)
            logging.getLogger(n).propagate = propagate

    logs = "\n".join(collect.lines)
    assert cli.exit_code == 0, cli.output
    assert json.loads(cli.stdout)["bytes"] == len(_zip_bytes())
    for secret in (_FakeOdoo.cookie, PASSWORD, API_KEY):
        assert secret not in logs and secret not in cli.output
    assert after_disable == saved_disable


def test_logging_switch_is_restored_when_the_export_raises(wired, rpc, tmp_path):
    before = logging.root.manager.disable
    p1, p2 = wired(_profile())
    with p1, p2, patch("odoo_mcp_multi.studio_export._export", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            op_studio_export(output=str(tmp_path / "c.zip"), profile="acme")
    assert logging.root.manager.disable == before
