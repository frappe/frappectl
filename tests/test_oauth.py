"""OAuth login engine: discovery, PKCE wiring, exchange, refresh, and DCR.

The browser leg is driven by posting the authorization code straight to the
loopback server (no real browser), exactly as the plan describes. respx mocks
the httpx2-backed server calls; the loopback callback is hit with urllib so it
bypasses respx and reaches the real one-shot server.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable

import httpx
import httpx2
import pytest

from frappectl import oauth

SITE = "https://site.test"
WELL_KNOWN = f"{SITE}/.well-known/oauth-authorization-server"
AUTHORIZE = f"{SITE}/authorize"
TOKEN = f"{SITE}/token"
REGISTER = f"{SITE}/register"
REVOKE = f"{SITE}/revoke"

# Each test uses a distinct loopback port to avoid TIME_WAIT rebind races.
_next_port = iter(range(9840, 9899))


def _metadata(*, with_registration: bool = True) -> dict[str, str]:
    doc = {
        "authorization_endpoint": AUTHORIZE,
        "token_endpoint": TOKEN,
        "revocation_endpoint": REVOKE,
    }
    if with_registration:
        doc["registration_endpoint"] = REGISTER
    return doc


def _token_response(**overrides: object) -> httpx.Response:
    body = {
        "access_token": "AT",
        "refresh_token": "RT",
        "expires_in": 3600,
        "token_type": "Bearer",
        "scope": "openid all",
    }
    body.update(overrides)
    return httpx.Response(200, json=body)


def _drive_login(**login_kwargs: object) -> tuple[oauth.Tokens, str, dict[str, str]]:
    """Run oauth.login, posting the code to the loopback once it is listening.

    Returns ``(tokens, client_id, captured)`` where ``captured`` holds the
    authorize URL query params so tests can assert on PKCE etc.
    """
    port = next(_next_port)
    captured: dict[str, str] = {}

    def announce(url: str) -> None:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        captured.update({k: v[0] for k, v in params.items()})

        def post() -> None:
            # Give the server loop a moment to start handling requests.
            time.sleep(0.2)
            cb = f"http://127.0.0.1:{port}/callback?" + urllib.parse.urlencode(
                {"code": "AUTHCODE", "state": captured["state"]}
            )
            urllib.request.urlopen(cb, timeout=5).read()  # noqa: S310 (loopback)

        threading.Thread(target=post, daemon=True).start()

    tokens, client_id = oauth.login(
        SITE,
        port=port,
        open_browser=False,
        announce=announce,
        timeout=10,
        **login_kwargs,  # type: ignore[arg-type]
    )
    return tokens, client_id, captured


def test_discover_reads_metadata(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    meta = oauth.discover(SITE)
    assert meta.authorization_endpoint == AUTHORIZE
    assert meta.token_endpoint == TOKEN
    assert meta.registration_endpoint == REGISTER


def test_discover_falls_back_on_404(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(404)
    meta = oauth.discover(SITE)
    assert meta.token_endpoint.endswith("frappe.integrations.oauth2.get_token")
    assert meta.authorization_endpoint.endswith("frappe.integrations.oauth2.authorize")
    assert meta.registration_endpoint == ""


def test_discover_raises_on_server_error(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(500)
    with pytest.raises(oauth.OAuthError):
        oauth.discover(SITE)


def test_refuses_oauth_over_plain_http_remote():
    with pytest.raises(oauth.OAuthError, match="cleartext"):
        oauth.discover("http://erp.example.com")


def test_allows_plain_http_on_localhost(httpx2_mock):
    well_known = "http://dev.localhost:8000/.well-known/oauth-authorization-server"
    httpx2_mock.get(well_known).mock(
        return_value=httpx.Response(
            200,
            json={
                "authorization_endpoint": "http://dev.localhost:8000/authorize",
                "token_endpoint": "http://dev.localhost:8000/token",
            },
        )
    )
    meta = oauth.discover("http://dev.localhost:8000")
    assert meta.token_endpoint == "http://dev.localhost:8000/token"


def test_login_dcr_registers_and_exchanges(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    reg = httpx2_mock.post(REGISTER).mock(
        return_value=httpx.Response(200, json={"client_id": "dcr-client"})
    )
    token_route = httpx2_mock.post(TOKEN).mock(return_value=_token_response())

    tokens, client_id, captured = _drive_login()

    assert client_id == "dcr-client"
    assert tokens.access_token == "AT"
    assert tokens.refresh_token == "RT"
    assert tokens.token_type == "bearer"
    assert tokens.expires_at > time.time()
    assert reg.called
    assert captured["code_challenge_method"] == "S256"
    assert captured["code_challenge"]
    assert captured["response_type"] == "code"
    assert token_route.called


def _drive_paste_login(
    make_line: Callable[[str], str], *, then_eof: bool = False
) -> oauth.Tokens:
    """Run oauth.login with nothing on the loopback; paste a line instead.

    ``make_line`` gets the authorize URL's ``state`` and returns what the user
    pastes, as when the browser runs on another machine over SSH. With
    ``then_eof`` the paste stream closes right after, as when the user presses
    Ctrl-D instead of Enter.
    """
    port = next(_next_port)
    read_fd, write_fd = os.pipe()
    write_open = True

    def announce(url: str) -> None:
        nonlocal write_open
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        os.write(write_fd, make_line(state).encode())
        if then_eof:
            os.close(write_fd)
            write_open = False

    with os.fdopen(read_fd) as paste:
        try:
            tokens, _ = oauth.login(
                SITE,
                client_id="fixed-pub",
                port=port,
                open_browser=False,
                announce=announce,
                timeout=10,
                paste=paste,
            )
        finally:
            if write_open:
                os.close(write_fd)
    return tokens


def test_login_accepts_pasted_redirect_url(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    token_route = httpx2_mock.post(TOKEN).mock(return_value=_token_response())

    tokens = _drive_paste_login(
        lambda state: oauth.redirect_uri(9876)
        + "?"
        + urllib.parse.urlencode({"code": "PASTED", "state": state})
        + "\n"
    )

    assert tokens.access_token == "AT"
    assert "code=PASTED" in token_route.calls.last.request.content.decode()


def test_login_accepts_pasted_redirect_url_ended_by_eof(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    token_route = httpx2_mock.post(TOKEN).mock(return_value=_token_response())

    tokens = _drive_paste_login(
        lambda state: oauth.redirect_uri(9876)
        + "?"
        + urllib.parse.urlencode({"code": "PASTED", "state": state}),
        then_eof=True,
    )

    assert tokens.access_token == "AT"
    assert "code=PASTED" in token_route.calls.last.request.content.decode()


def test_login_rejects_pasted_text_that_is_not_a_redirect(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())

    with pytest.raises(oauth.OAuthError, match="not the redirect URL"):
        _drive_paste_login(lambda state: "hello\n")


@pytest.mark.httpx2(assert_all_called=False)
def test_login_rejects_pasted_redirect_from_another_attempt(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    token_route = httpx2_mock.post(TOKEN).mock(return_value=_token_response())

    with pytest.raises(oauth.OAuthError, match="mismatching_state"):
        _drive_paste_login(
            lambda state: oauth.redirect_uri(9876) + "?code=X&state=WRONG\n"
        )

    assert not token_route.called


@pytest.mark.httpx2(assert_all_called=False)
def test_login_uses_configured_client_without_dcr(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).mock(
        return_value=httpx.Response(200, json=_metadata(with_registration=False))
    )
    reg = httpx2_mock.post(REGISTER).respond(200)
    httpx2_mock.post(TOKEN).mock(return_value=_token_response())

    tokens, client_id, _ = _drive_login(client_id="fixed-pub")

    assert client_id == "fixed-pub"
    assert tokens.access_token == "AT"
    assert not reg.called


def _unknown_client(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, json={"error": "invalid_client"})


def _unknown_client_up_to_v16(request: httpx.Request) -> httpx.Response:
    """The answer of a German site, which speaks English only when asked to."""
    if request.headers.get("accept-language") == "en":
        message = (
            "User <strong>Guest</strong> does not have doctype access via role "
            "permission for document <strong>OAuth Client</strong>"
        )
    else:
        message = (
            "Benutzer <strong>Guest</strong> hat keinen Doctype-Zugriff über die "
            "Rollenberechtigung für Dokument <strong>OAuth-Client</strong>."
        )
    return httpx.Response(
        403,
        json={
            "exc_type": "PermissionError",
            "_server_messages": json.dumps([json.dumps({"message": message})]),
        },
    )


def _token_endpoint_knowing(
    *client_ids: str,
    unknown_client: Callable[[httpx.Request], httpx.Response] = _unknown_client,
) -> Callable[[httpx.Request], httpx.Response]:
    """A token endpoint that, like Frappe's, checks the client before the code."""

    def respond(request: httpx.Request) -> httpx.Response:
        form = dict(urllib.parse.parse_qsl(request.content.decode()))
        if form["client_id"] not in client_ids:
            return unknown_client(request)
        if form["code"] != "AUTHCODE":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return _token_response()

    return respond


@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.parametrize(
    ("known_to_site", "unknown_client", "expected"),
    [
        (("saved", "new"), _unknown_client, "saved"),
        (("new",), _unknown_client, "new"),
        (("new",), _unknown_client_up_to_v16, "new"),
    ],
    ids=["reuses-live", "replaces-deleted", "replaces-deleted-up-to-v16"],
)
def test_login_with_saved_client(httpx2_mock, known_to_site, unknown_client, expected):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    reg = httpx2_mock.post(REGISTER).respond(200, json={"client_id": "new"})
    httpx2_mock.post(TOKEN).mock(
        side_effect=_token_endpoint_knowing(
            *known_to_site, unknown_client=unknown_client
        )
    )

    tokens, client_id, captured = _drive_login(saved_client_id="saved")

    assert tokens.access_token == "AT"
    assert client_id == captured["client_id"] == expected
    assert reg.called == (expected == "new")


@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(403, text="<html>"),
        httpx.Response(403, json={"exc_type": "PermissionError"}),
        httpx2.ConnectError("unreachable"),
    ],
    ids=["html", "other-permission-error", "unreachable"],
)
def test_login_keeps_saved_client_when_check_is_inconclusive(httpx2_mock, answer):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    reg = httpx2_mock.post(REGISTER).respond(200, json={"client_id": "new"})
    httpx2_mock.post(TOKEN).mock(side_effect=[answer, _token_response()])

    _, client_id, _ = _drive_login(saved_client_id="saved")

    assert client_id == "saved"
    assert not reg.called


def test_login_with_deleted_client_and_no_dcr_errors(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata(with_registration=False))
    httpx2_mock.post(TOKEN).mock(side_effect=_token_endpoint_knowing())

    with pytest.raises(oauth.OAuthError, match="--client-id"):
        oauth.login(
            SITE,
            port=next(_next_port),
            saved_client_id="saved",
            open_browser=False,
            timeout=5,
        )


def test_login_without_client_or_dcr_errors(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).mock(
        return_value=httpx.Response(200, json=_metadata(with_registration=False))
    )
    with pytest.raises(oauth.OAuthError, match="dynamic client registration"):
        oauth.login(SITE, port=next(_next_port), open_browser=False, timeout=5)


def test_login_surfaces_token_error(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    httpx2_mock.post(REGISTER).mock(
        return_value=httpx.Response(200, json={"client_id": "dcr-client"})
    )
    httpx2_mock.post(TOKEN).mock(
        return_value=httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "bad code"}
        )
    )
    with pytest.raises(oauth.OAuthError, match="invalid_grant"):
        _drive_login()


def test_refresh_exchanges_refresh_token(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    route = httpx2_mock.post(TOKEN).mock(
        return_value=_token_response(access_token="AT2", refresh_token="RT2")
    )
    tokens = oauth.refresh(SITE, "dcr-client", "RT")
    assert tokens.access_token == "AT2"
    assert tokens.refresh_token == "RT2"
    body = route.calls.last.request.content.decode()
    assert "grant_type=refresh_token" in body
    assert "refresh_token=RT" in body


def test_refresh_without_token_errors():
    with pytest.raises(oauth.OAuthError):
        oauth.refresh(SITE, "cid", "")


def test_register_client_posts_public_client(httpx2_mock):
    route = httpx2_mock.post(REGISTER).mock(
        return_value=httpx.Response(201, json={"client_id": "new-client"})
    )
    meta = oauth.Metadata(
        authorization_endpoint=AUTHORIZE,
        token_endpoint=TOKEN,
        revocation_endpoint=REVOKE,
        userinfo_endpoint="",
        registration_endpoint=REGISTER,
    )
    redirect = oauth.redirect_uri(9876)
    client_id = oauth.register_client(meta, redirect)
    assert client_id == "new-client"
    sent = route.calls.last.request
    import json

    payload = json.loads(sent.content)
    assert payload["token_endpoint_auth_method"] == "none"
    assert payload["redirect_uris"] == [redirect]
    assert set(payload["grant_types"]) == {"authorization_code", "refresh_token"}


def test_register_client_error_surfaces(httpx2_mock):
    httpx2_mock.post(REGISTER).mock(
        return_value=httpx.Response(400, json={"error": "invalid_redirect_uri"})
    )
    meta = oauth.Metadata(AUTHORIZE, TOKEN, REVOKE, "", REGISTER)
    with pytest.raises(oauth.OAuthError, match="invalid_redirect_uri"):
        oauth.register_client(meta, oauth.redirect_uri())


def test_revoke_posts_token_and_swallows_errors(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(200, json=_metadata())
    route = httpx2_mock.post(REVOKE).respond(200)
    oauth.revoke(SITE, "AT")
    assert route.called
    assert "token=AT" in route.calls.last.request.content.decode()


def test_revoke_never_raises_on_failure(httpx2_mock):
    httpx2_mock.get(WELL_KNOWN).respond(500)
    oauth.revoke(SITE, "AT")
