import importlib.util
import pathlib
from unittest.mock import MagicMock

import pytest

# ansible-core stubbing (AnsibleModule stand-in, etc.) lives in conftest.py,
# shared with test_ah_pulp_object_update.py, and runs before this file is
# collected.

_module_path = pathlib.Path(__file__).resolve().parents[2] / "plugins" / "module_utils" / "ah_api_module.py"
spec = importlib.util.spec_from_file_location("ah_api_module", str(_module_path))
mod = importlib.util.module_from_spec(spec)
mod.__package__ = "plugins.module_utils"
spec.loader.exec_module(mod)

AHAPIModule = mod.AHAPIModule
AHAPIModuleError = mod.AHAPIModuleError


def _make_api(raw_response):
    """Build an AHAPIModule instance without running its heavy __init__.

    make_request() only needs make_request_raw_reponse() to return a response;
    it doesn't touch anything else __init__ would normally set up, so a bare
    instance with that one method stubbed is enough to exercise it in
    isolation.
    """
    api = object.__new__(AHAPIModule)
    api.make_request_raw_reponse = MagicMock(return_value=raw_response)
    api.no_log_values = set()
    return api


def test_make_request_surfaces_unrecognized_error_shape():
    """An API error body in a shape make_request() doesn't special-case should
    still surface its real content, not a generic "response has no read"
    message that hides what the server actually said.
    """
    api = _make_api({"status_code": 400, "json": {"content_guard": ["Invalid hyperlink - Incorrect URL match."]}})

    with pytest.raises(AHAPIModuleError) as exc_info:
        api.make_request("PATCH", "https://hub.example.com/pulp/api/v3/thing/1/", data={"description": "x"})

    assert "content_guard" in str(exc_info.value)
    assert "Invalid hyperlink" in str(exc_info.value)


def test_make_request_handles_text_only_error_body():
    """A non-JSON error body (no "json" key, only "text") must not crash the
    fallback logic that looks for "non_field_errors" or "errors" keys.
    """
    api = _make_api({"status_code": 400, "text": "plain text error"})

    with pytest.raises(AHAPIModuleError) as exc_info:
        api.make_request("PATCH", "https://hub.example.com/pulp/api/v3/thing/1/", data={"description": "x"})

    assert "plain text error" in str(exc_info.value)


def test_make_request_handles_null_json_error_body():
    """A JSON null error body must use the fallback instead of crashing while
    looking for dictionary-only error keys.
    """
    api = _make_api({"status_code": 400, "json": None})

    with pytest.raises(AHAPIModuleError) as exc_info:
        api.make_request("PATCH", "https://hub.example.com/pulp/api/v3/thing/1/", data={"description": "x"})

    assert "HTTP 400" in str(exc_info.value)
    assert "None" in str(exc_info.value)


def test_make_request_reports_the_real_status_code_for_non_field_errors():
    """The non_field_errors branch hardcoded "HTTP 400" regardless of the
    response's actual status code. A 409 (or any non-400 error the server
    returns through this same code path) should be reported as 409, not a
    fabricated 400.
    """
    api = _make_api({"status_code": 409, "json": {"non_field_errors": ["conflict"]}})

    with pytest.raises(AHAPIModuleError) as exc_info:
        api.make_request("PATCH", "https://hub.example.com/pulp/api/v3/thing/1/", data={"description": "x"})

    assert "409" in str(exc_info.value)
    assert "400" not in str(exc_info.value)


def test_make_request_reports_unknown_status_when_missing():
    """response.get("status_code") with no default renders as the literal
    string "None" when the key is absent, which reads like a bug in the
    error message itself. "unknown" is clearer.
    """
    api = _make_api({"json": {"weird_shape": True}})

    with pytest.raises(AHAPIModuleError) as exc_info:
        api.make_request("PATCH", "https://hub.example.com/pulp/api/v3/thing/1/", data={"description": "x"})

    assert "unknown" in str(exc_info.value)
    assert "None" not in str(exc_info.value)


def test_make_request_truncates_per_field_and_marks_it():
    """Per-field truncation keeps each value intact up to the limit so
    Ansible's no_log substring matching can still find and redact it.
    Truncating the whole stringified dict could split a credential value
    in half, defeating no_log.
    """
    huge_value = "x" * 5000
    api = _make_api({"status_code": 400, "json": {"some_field": huge_value}})

    with pytest.raises(AHAPIModuleError) as exc_info:
        api.make_request("PATCH", "https://hub.example.com/pulp/api/v3/thing/1/", data={"description": "x"})

    msg = str(exc_info.value)
    assert len(msg) < 1000
    assert "...(truncated)" in msg


def test_make_request_redacts_long_secret_before_truncating_error_body():
    """Redaction must happen before truncation so a long secret cannot leak a
    prefix that Ansible's complete-secret matching would miss.
    """
    secret = "s" * 300
    api = _make_api({"status_code": 400, "json": {"detail": "Token {0}".format(secret)}})
    api.no_log_values = {secret}

    with pytest.raises(AHAPIModuleError) as exc_info:
        api.make_request("PATCH", "https://hub.example.com/pulp/api/v3/thing/1/", data={"description": "x"})

    msg = str(exc_info.value)
    assert secret[:200] not in msg
    assert "********" in msg


class _Loose(tuple):
    """Numeric version stand-in. The unit environment mocks LooseVersion."""

    def __new__(cls, raw):
        parts = tuple(int(part) for part in str(raw).split(".") if part.isdigit())
        return super().__new__(cls, parts)


def _auth_api(version):
    api = object.__new__(AHAPIModule)
    api.oauth_token = "gateway-token"
    api.username = None
    api.password = None
    api.authenticated = False
    api.gateway_token_auth = False
    api.session = MagicMock()
    api.session.headers = {}
    api.get_server_version = MagicMock(return_value=version)
    api.build_ui_url = MagicMock(return_value="https://hub.example.com/api/galaxy/_ui/v1/auth/login/")
    response = MagicMock()
    response.getheaders.return_value = []
    api.make_request_raw_reponse = MagicMock(return_value=response)
    return api


def test_hub_4_12_token_skips_ui_login_and_uses_bearer():
    """A Gateway token on Hub 4.12 must not call the legacy UI login."""
    original = mod.Version
    mod.Version = _Loose
    try:
        api = _auth_api(_Loose("4.12.0"))
        api.authenticate()
    finally:
        mod.Version = original

    assert api.gateway_token_auth is True
    assert api.authenticated is True
    assert api.server_version == _Loose("4.12.0")
    assert api.session.headers["Authorization"] == "Bearer gateway-token"
    api.build_ui_url.assert_not_called()
    api.make_request_raw_reponse.assert_not_called()


def test_older_hub_token_keeps_the_ui_login_and_token_header():
    """Hub releases before 4.12 keep the login request and the Token scheme."""
    original = mod.Version
    mod.Version = _Loose
    try:
        api = _auth_api(_Loose("4.11.1"))
        api.authenticate()
    finally:
        mod.Version = original

    assert api.gateway_token_auth is False
    assert api.authenticated is True
    assert api.session.headers["Authorization"] == "Token gateway-token"
    api.make_request_raw_reponse.assert_called_once()


def test_unreadable_version_keeps_the_existing_login():
    """A failed version probe must not change authentication for older callers."""
    api = _auth_api(None)
    api.authenticate()

    assert api.gateway_token_auth is False
    assert "Bearer gateway-token" not in api.session.headers.values()
    api.make_request_raw_reponse.assert_called_once()


def test_password_login_does_not_probe_gateway_auth():
    """Username and password authentication stays on the legacy login path."""
    api = _auth_api(_Loose("4.12.0"))
    api.oauth_token = None
    api.username = "admin"
    api.password = "secret"
    api.make_request = MagicMock()
    api.authenticate()

    api.get_server_version.assert_not_called()
    api.make_request_raw_reponse.assert_called_once()
    assert api.gateway_token_auth is False


def test_gateway_logout_does_not_call_the_ui():
    """Closing a Gateway token session must not POST to the legacy UI logout."""
    api = object.__new__(AHAPIModule)
    api.authenticated = True
    api.gateway_token_auth = True
    api.host = "https://hub.example.com"
    api.verify_ssl = True
    api.request_timeout = 10
    api.make_request_raw_reponse = MagicMock(side_effect=AssertionError("logout must not be called"))
    api.logout()

    assert api.authenticated is False
    api.make_request_raw_reponse.assert_not_called()


def test_optional_server_version_returns_none_instead_of_failing():
    """The auth probe has to tolerate a version endpoint it cannot read."""
    api = object.__new__(AHAPIModule)
    api.galaxy_path_prefix = "api/galaxy"
    api._build_url = MagicMock(return_value="https://hub.example.com/api/galaxy/")
    api.make_request = MagicMock(side_effect=AHAPIModuleError("HTTP 401"))
    api.fail_json = MagicMock(side_effect=AssertionError("must not fail"))

    assert api.get_server_version(required=False) is None
    api.fail_json.assert_not_called()
