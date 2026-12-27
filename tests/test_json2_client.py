"""TDD tests for the Odoo 19+ JSON-2 API client (Json2Client).

All tests in this file MUST fail before Json2Client is implemented.
Run: pytest tests/test_json2_client.py -v
"""

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr

from odoo_mcp_multi.utils import (
    Json2Client,
    OdooAuthenticationError,
    OdooExecutionError,
    Protocol,
    create_client,
    detect_protocol,
    get_server_version,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

BASE_URL = "https://odoo19.example.com"
API_KEY = "6578616d706c65206a736f6e20617069206b6579"
DATABASE = "mycompany"


@pytest.fixture
def client():
    """Minimal Json2Client instance for unit tests."""
    return Json2Client(url=BASE_URL, database=DATABASE, api_key=API_KEY)


# ---------------------------------------------------------------------------
# T1 — Constructor
# ---------------------------------------------------------------------------


def test_json2_client_init_with_api_key():
    """T1: Json2Client accepts api_key, stores it as SecretStr."""
    c = Json2Client(url=BASE_URL, database=DATABASE, api_key=API_KEY)
    assert c._api_key == API_KEY or (
        hasattr(c._api_key, "get_secret_value") and c._api_key.get_secret_value() == API_KEY
    )
    assert c.url == BASE_URL
    assert c.database == DATABASE


def test_json2_client_accepts_secret_str():
    """T1b: Json2Client also accepts SecretStr directly."""
    c = Json2Client(url=BASE_URL, database=DATABASE, api_key=SecretStr(API_KEY))
    assert c._api_key == API_KEY or (
        hasattr(c._api_key, "get_secret_value") and c._api_key.get_secret_value() == API_KEY
    )


# ---------------------------------------------------------------------------
# T2 — authenticate() — no UID in JSON-2
# ---------------------------------------------------------------------------


def test_json2_client_authenticate_returns_none(client):
    """T2: authenticate() returns None — JSON-2 has no UID concept."""
    result = client.authenticate()
    assert result is None


# ---------------------------------------------------------------------------
# T3 — execute_kw() — correct URL
# ---------------------------------------------------------------------------


def test_json2_client_execute_kw_correct_url(httpx_mock, client):
    """T3: execute_kw() sends POST to /json/2/<model>/<method>."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/search_read",
        json=[{"id": 1, "name": "Test Partner"}],
    )
    result = client.execute_kw("res.partner", "search_read", args=[[]], kwargs={"fields": ["name"]})
    assert result == [{"id": 1, "name": "Test Partner"}]


# ---------------------------------------------------------------------------
# T4 — Bearer header
# ---------------------------------------------------------------------------


def test_json2_client_sends_bearer_header(httpx_mock, client):
    """T4: Authorization header is 'bearer <api_key>' (lowercase 'bearer')."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/search_read",
        json=[],
    )
    client.execute_kw("res.partner", "search_read", args=[[]], kwargs={})
    request = httpx_mock.get_requests()[0]
    assert request.headers["Authorization"] == f"bearer {API_KEY}"


# ---------------------------------------------------------------------------
# T5 — X-Odoo-Database header
# ---------------------------------------------------------------------------


def test_json2_client_sends_database_header(httpx_mock, client):
    """T5: X-Odoo-Database header is set to the configured database name."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/search_read",
        json=[],
    )
    client.execute_kw("res.partner", "search_read", args=[[]], kwargs={})
    request = httpx_mock.get_requests()[0]
    assert request.headers["X-Odoo-Database"] == DATABASE


# ---------------------------------------------------------------------------
# T6 — HTTP 401 → OdooAuthenticationError
# ---------------------------------------------------------------------------


def test_json2_client_401_raises_auth_error(httpx_mock, client):
    """T6: HTTP 401 from server raises OdooAuthenticationError."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/search_read",
        status_code=401,
        json={"name": "werkzeug.exceptions.Unauthorized", "message": "Invalid apikey"},
    )
    with pytest.raises(OdooAuthenticationError, match="Invalid apikey|401|Unauthorized"):
        client.execute_kw("res.partner", "search_read", args=[[]], kwargs={})


# ---------------------------------------------------------------------------
# T7 — HTTP 500 → OdooExecutionError
# ---------------------------------------------------------------------------


def test_json2_client_500_raises_execution_error(httpx_mock, client):
    """T7: HTTP 5xx from server raises OdooExecutionError."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/search_read",
        status_code=500,
        json={"name": "odoo.exceptions.UserError", "message": "Something went wrong"},
    )
    with pytest.raises(OdooExecutionError, match="Something went wrong|500"):
        client.execute_kw("res.partner", "search_read", args=[[]], kwargs={})


# ---------------------------------------------------------------------------
# T8 — args → named params translation (search_read)
# ---------------------------------------------------------------------------


def test_json2_client_converts_args_to_named_params_search_read(httpx_mock, client):
    """T8: [[domain], {fields, limit}] → {domain, fields, limit} in JSON body."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/search_read",
        json=[],
    )
    domain = [["is_company", "=", True]]
    client.execute_kw(
        "res.partner",
        "search_read",
        args=[domain],
        kwargs={"fields": ["name"], "limit": 10},
    )
    request = httpx_mock.get_requests()[0]
    body = json.loads(request.content)
    assert body["domain"] == domain
    assert body["fields"] == ["name"]
    assert body["limit"] == 10
    # ids should NOT be present for search_read (it's an @api.model method)
    assert "ids" not in body


# ---------------------------------------------------------------------------
# T9 — ids in body for instance methods (write, read)
# ---------------------------------------------------------------------------


def test_json2_client_ids_in_body_for_write(httpx_mock, client):
    """T9: For 'write', ids are extracted from args[0] and placed in body."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/write",
        json=True,
    )
    ids = [1, 2, 3]
    vals = {"name": "Updated"}
    client.execute_kw("res.partner", "write", args=[ids, vals], kwargs={})

    request = httpx_mock.get_requests()[0]
    body = json.loads(request.content)
    assert body["ids"] == ids
    assert body["vals"] == vals


# ---------------------------------------------------------------------------
# T10 — create: no ids, vals in body
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("response", [[42], 42])
def test_create_returns_single_id(httpx_mock, client, response):
    """A caller can use create()'s result as an ID without nesting lists."""
    httpx_mock.add_response(method="POST", url=f"{BASE_URL}/json/2/res.partner/create", json=response)
    assert client.create("res.partner", {"name": "New Partner"}) == 42


def test_execute_kw_preserves_batch_create_ids(httpx_mock, client):
    httpx_mock.add_response(method="POST", url=f"{BASE_URL}/json/2/res.partner/create", json=[42, 43])
    vals = [{"name": "First"}, {"name": "Second"}]
    assert client.execute_kw("res.partner", "create", args=[vals]) == [42, 43]


def test_json2_client_create_no_ids_in_body(httpx_mock, client):
    """T10: For 'create' (@api.model), no ids in body, vals is the first arg."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/create",
        json=42,
    )
    vals = {"name": "New Partner", "is_company": True}
    result = client.execute_kw("res.partner", "create", args=[[vals]], kwargs={})

    request = httpx_mock.get_requests()[0]
    body = json.loads(request.content)
    assert "ids" not in body
    assert body["vals_list"] == [vals]
    assert result == 42


# ---------------------------------------------------------------------------
# T11 — detect_protocol() returns JSON2S for v>=19
# ---------------------------------------------------------------------------


def test_detect_protocol_json2s_for_v19(httpx_mock):
    """T11: detect_protocol() returns Protocol.JSON2S for Odoo 19+."""
    httpx_mock.add_response(
        url=f"{BASE_URL}/web/version",
        json={"version_info": [19, 0, 0, "final", 0, ""], "version": "19.0"},
    )
    result = detect_protocol(BASE_URL)
    assert result == Protocol.JSON2S


# ---------------------------------------------------------------------------
# T12 — create_client() returns Json2Client for JSON2S
# ---------------------------------------------------------------------------


def test_create_client_returns_json2_client():
    """T12: create_client() returns Json2Client instance when protocol=JSON2S."""
    c = create_client(
        url=BASE_URL,
        database=DATABASE,
        user="",
        password="",
        api_key=API_KEY,
        protocol=Protocol.JSON2S,
    )
    assert isinstance(c, Json2Client)


# ---------------------------------------------------------------------------
# T13 — get_server_version() fallback to /web/version
# ---------------------------------------------------------------------------


def test_get_server_version_uses_web_version_endpoint(httpx_mock):
    """T13: get_server_version() can use /web/version as primary (for v19+)."""
    httpx_mock.add_response(
        url=f"{BASE_URL}/web/version",
        json={"version_info": [19, 0, 0, "final", 0, ""], "version": "19.0"},
    )
    result = get_server_version(BASE_URL)
    assert result is not None
    version = result.get("server_version", "") or result.get("version", "")
    assert "19" in str(version)


# ---------------------------------------------------------------------------
# T14 — search_count: domain must be a named parameter
# ---------------------------------------------------------------------------


def test_json2_client_search_count_sends_domain(httpx_mock, client):
    """T14: search_count translates args[0] → body.domain (not _arg0)."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/search_count",
        json=42,
    )
    domain = [["country_id.name", "=", "Mexico"]]
    result = client.execute_kw("res.partner", "search_count", args=[domain], kwargs={})

    request = httpx_mock.get_requests()[0]
    body = json.loads(request.content)
    assert body["domain"] == domain
    assert "_arg0" not in body
    assert result == 42


# ---------------------------------------------------------------------------
# T15 — default_get: fields_list must be a named parameter
# ---------------------------------------------------------------------------


def test_json2_client_default_get_sends_fields_list(httpx_mock, client):
    """T15: default_get translates args[0] → body.fields_list."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/default_get",
        json={"name": False, "email": False},
    )
    fields_list = ["name", "email"]
    result = client.execute_kw("res.partner", "default_get", args=[fields_list], kwargs={})

    request = httpx_mock.get_requests()[0]
    body = json.loads(request.content)
    assert body["fields_list"] == fields_list
    assert "_arg0" not in body
    assert result == {"name": False, "email": False}


# ---------------------------------------------------------------------------
# T16 — load: fields and data must be named parameters
# ---------------------------------------------------------------------------


def test_json2_client_load_sends_fields_and_data(httpx_mock, client):
    """T16: load translates args[0] → body.fields, args[1] → body.data."""
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/res.partner/load",
        json={"ids": [1, 2], "messages": []},
    )
    fields = ["name", "email"]
    data = [["John", "john@example.com"], ["Jane", "jane@example.com"]]
    result = client.execute_kw("res.partner", "load", args=[fields, data], kwargs={})

    request = httpx_mock.get_requests()[0]
    body = json.loads(request.content)
    assert body["fields"] == fields
    assert body["data"] == data
    assert "_arg0" not in body
    assert "_arg1" not in body
    assert result == {"ids": [1, 2], "messages": []}


# ---------------------------------------------------------------------------
# T17 — Dynamic Introspection via /doc-bearer and fallback Heuristics
# ---------------------------------------------------------------------------


def test_json2_client_introspection_success(httpx_mock, client):
    """T17a: Dynamic introspection successfully queries /doc-bearer and maps arguments."""
    # Mock /doc-bearer response
    httpx_mock.add_response(
        method="GET",
        url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
        json={
            "model": "helpdesk.ticket",
            "methods": {
                "custom_post": {
                    "parameters": {
                        "body": {"kind": "POSITIONAL_OR_KEYWORD"},
                        "subject": {"kind": "POSITIONAL_OR_KEYWORD"},
                    },
                    "api": ["readonly"],
                }
            },
        },
    )
    # Mock POST execute response
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/helpdesk.ticket/custom_post",
        json={"id": 32845},
    )

    result = client.execute_kw(
        "helpdesk.ticket",
        "custom_post",
        args=[[32845], "My message", "My subject"],
    )
    assert result == {"id": 32845}

    requests = httpx_mock.get_requests()
    assert len(requests) == 2

    # Verify GET doc request
    get_req = requests[0]
    assert get_req.method == "GET"
    assert get_req.url == f"{BASE_URL}/doc-bearer/helpdesk.ticket.json"

    # Verify POST execute request has perfectly mapped parameters
    post_req = requests[1]
    assert post_req.method == "POST"
    assert post_req.url == f"{BASE_URL}/json/2/helpdesk.ticket/custom_post"
    body = json.loads(post_req.content)
    assert body["ids"] == [32845]
    assert body["body"] == "My message"
    assert body["subject"] == "My subject"


def test_json2_client_introspection_caching(httpx_mock, client):
    """T17b: Dynamic introspection caches signatures to avoid redundant HTTP requests."""
    # Mock /doc-bearer response (should only be hit once)
    httpx_mock.add_response(
        method="GET",
        url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
        json={
            "model": "helpdesk.ticket",
            "methods": {
                "custom_post": {
                    "parameters": {
                        "body": {"kind": "POSITIONAL_OR_KEYWORD"},
                    },
                    "api": [],
                }
            },
        },
    )
    # Mock POST execute responses
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/helpdesk.ticket/custom_post",
        json={"id": 1},
    )
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/helpdesk.ticket/custom_post",
        json={"id": 2},
    )

    client.execute_kw("helpdesk.ticket", "custom_post", args=[[32845], "Msg 1"])
    client.execute_kw("helpdesk.ticket", "custom_post", args=[[32845], "Msg 2"])

    requests = httpx_mock.get_requests()
    # 1 GET request + 2 POST requests = 3 total requests
    assert len(requests) == 3
    assert requests[0].method == "GET"
    assert requests[1].method == "POST"
    assert requests[2].method == "POST"


def test_json2_client_introspection_fallback_404(httpx_mock, client):
    """T17c: If /doc-bearer returns 404/error, dynamic client falls back to smart local heuristic."""
    # Mock /doc-bearer failure
    httpx_mock.add_response(
        method="GET",
        url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
        status_code=404,
    )
    # Mock POST execute response
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/helpdesk.ticket/custom_post",
        json={"id": 32845},
    )

    # Call with args where args[0] is list of ints -> smart heuristic detects instance method
    result = client.execute_kw("helpdesk.ticket", "custom_post", args=[[32845], "fallback_message"])
    assert result == {"id": 32845}

    requests = httpx_mock.get_requests()
    assert len(requests) == 2

    # Verify smart heuristic mapping: args[0] -> ids, args[1] -> _arg0
    post_req = requests[1]
    body = json.loads(post_req.content)
    assert body["ids"] == [32845]
    assert body["_arg0"] == "fallback_message"


def test_json2_client_heuristic_non_instance(httpx_mock, client):
    """T17d: Local heuristic maps args directly to _argX when first argument is not an ID or ID list."""
    # Mock /doc-bearer failure
    httpx_mock.add_response(
        method="GET",
        url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
        status_code=404,
    )
    # Mock POST execute response
    httpx_mock.add_response(
        method="POST",
        url=f"{BASE_URL}/json/2/helpdesk.ticket/custom_post",
        json=True,
    )

    # Use list instead of tuple for domain to match JSON serialization/deserialization format
    domain = [["name", "=", "test"]]
    client.execute_kw("helpdesk.ticket", "custom_post", args=[domain, "second_val"])

    requests = httpx_mock.get_requests()
    post_req = requests[1]
    body = json.loads(post_req.content)
    assert "ids" not in body
    assert body["_arg0"] == domain
    assert body["_arg1"] == "second_val"


# ---------------------------------------------------------------------------
# T18 — Exponential Backoff Retries on Transient Failures
# ---------------------------------------------------------------------------


def test_json2_client_introspection_retries(httpx_mock, client):
    """T18: Introspection retries on transient errors and succeeds on third attempt."""
    from unittest.mock import patch

    with patch("time.sleep") as mock_sleep:
        # Mock 2 transient failures (503), followed by a success
        httpx_mock.add_response(
            method="GET",
            url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
            status_code=503,
        )
        httpx_mock.add_response(
            method="GET",
            url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
            status_code=503,
        )
        httpx_mock.add_response(
            method="GET",
            url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
            status_code=200,
            json={
                "model": "helpdesk.ticket",
                "methods": {
                    "custom_post": {
                        "parameters": {
                            "body": {"kind": "POSITIONAL_OR_KEYWORD"},
                        },
                        "api": [],
                    }
                },
            },
        )

        sig = client._fetch_method_signature("helpdesk.ticket", "custom_post")
        assert sig == (["ids", "body"], True)

        requests = httpx_mock.get_requests()
        assert len(requests) == 3
        # Ensure we slept with exponential delays (1.0s, 2.0s)
        assert mock_sleep.call_count == 2
        mock_sleep.assert_any_call(1.0)
        mock_sleep.assert_any_call(2.0)


# ---------------------------------------------------------------------------
# T19 — Retry Exhaustion Fallback
# ---------------------------------------------------------------------------


def test_json2_client_introspection_retry_exhaustion(httpx_mock, client):
    """T19: Introspection fails after 3 exhausted attempts and falls back to heuristic."""
    from unittest.mock import patch

    with patch("time.sleep") as mock_sleep:
        # Mock 3 transient errors
        for _ in range(3):
            httpx_mock.add_response(
                method="GET",
                url=f"{BASE_URL}/doc-bearer/helpdesk.ticket.json",
                status_code=503,
            )
        # Mock POST execute response
        httpx_mock.add_response(
            method="POST",
            url=f"{BASE_URL}/json/2/helpdesk.ticket/custom_post",
            json={"id": 32845},
        )

        result = client.execute_kw("helpdesk.ticket", "custom_post", args=[[32845], "msg"])
        assert result == {"id": 32845}

        requests = httpx_mock.get_requests()
        # 3 GETs to doc-bearer, 1 POST to custom_post = 4 total requests
        assert len(requests) == 4
        assert requests[0].method == "GET"
        assert requests[1].method == "GET"
        assert requests[2].method == "GET"
        assert requests[3].method == "POST"

        assert mock_sleep.call_count == 2


# ---------------------------------------------------------------------------
# T20 — SSL Verification Propagation (httpx)
# ---------------------------------------------------------------------------


def test_client_ssl_verification_propagation():
    """T20: verify parameter is correctly set and propagated to httpx client calls."""
    from unittest.mock import MagicMock, patch

    # 1. Json2Client
    c2 = Json2Client(url=BASE_URL, database=DATABASE, api_key=API_KEY, verify=False)
    assert c2.verify is False

    with patch("httpx.get") as mock_get, patch("httpx.post") as mock_post:
        # Mock responses
        mock_get.return_value = MagicMock(status_code=404)
        mock_post.return_value = MagicMock(status_code=200, json=lambda: [])

        c2.execute_kw("res.partner", "custom_method", args=[[]])

        # Verify httpx.get and httpx.post were called with verify=False
        assert mock_get.call_count == 1
        assert mock_get.call_args[1]["verify"] is False

        assert mock_post.call_count == 1
        assert mock_post.call_args[1]["verify"] is False

    # 2. JsonRpcClient
    crpc = create_client(
        url=BASE_URL,
        database=DATABASE,
        user="admin",
        password="pwd",
        protocol=Protocol.JSONRPCS,
        verify=False,
    )
    assert crpc.verify is False

    with patch("httpx.post") as mock_post:
        mock_post.side_effect = [
            MagicMock(status_code=200, json=lambda: {"result": 42}),
            MagicMock(status_code=200, json=lambda: {"result": []}),
        ]
        crpc.execute_kw("res.partner", "search_read", args=[[]])

        assert mock_post.call_count == 2  # 1 for auth, 1 for execute
        for call in mock_post.call_args_list:
            assert call[1]["verify"] is False

    # 3. detect_protocol and get_server_version propagation
    with patch("httpx.get") as mock_get, patch("httpx.post") as mock_post:
        mock_get.return_value = MagicMock(status_code=500)
        mock_post.return_value = MagicMock(status_code=500)

        detect_protocol(BASE_URL, verify=False)

        assert mock_get.call_count == 1
        assert mock_get.call_args[1]["verify"] is False

        assert mock_post.call_count == 1
        assert mock_post.call_args[1]["verify"] is False


# ---------------------------------------------------------------------------
# T21 — SSL Verification Propagation (xmlrpc SafeTransport)
# ---------------------------------------------------------------------------


def test_xmlrpc_client_ssl_verification_propagation():
    """T21: XmlRpcClient uses unverified SSL context when verify=False."""
    import xmlrpc.client

    cxml = create_client(
        url="https://localhost:8069",
        database=DATABASE,
        user="admin",
        password="pwd",
        protocol=Protocol.XMLRPCS,
        verify=False,
    )
    assert cxml.verify is False
    transport = cxml._get_transport()
    assert isinstance(transport, xmlrpc.client.SafeTransport)
