import json
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from tsu.api import create_app
from tsu.config import Settings
from tsu.models import OAuthCredential, SocialAccount
from tsu.tiktok_auth import (
    TIKTOK_CONNECTION_SCOPES,
    CreatorGrant,
    TikTokClient,
    TikTokConnectionError,
)

PASSWORD = "unit-test-owner-password-over-32-characters"
HANDLE = "@technoinno"
ORIGIN = "https://studio.technoinno.live"


class FakeTikTok:
    """Local security logic only. HTTP client verification is in a separate simulation."""

    fail = False
    wrong_handle = False

    def authorization_url(self, redirect_uri, state, verifier):
        from urllib.parse import urlencode

        self.state, self.verifier = state, verifier
        return "https://www.tiktok.com/v2/auth/authorize/?" + urlencode({"state": state})

    def exchange(self, code, redirect_uri, verifier, expected_handle):
        self.calls = getattr(self, "calls", 0) + 1
        assert verifier == self.verifier
        if self.fail:
            raise TikTokConnectionError("TikTok connection failed safely.")
        return CreatorGrant(
            open_id="open-id-123",
            handle="othercreator" if self.wrong_handle else "technoinno",
            scopes=list(TIKTOK_CONNECTION_SCOPES),
            credentials_json=json.dumps(
                {
                    "access_token": "fake-access",
                    "refresh_token": "fake-refresh",
                    "open_id": "open-id-123",
                    "client_key": "fake-key",
                    "display_name": "TechnoInno",
                    "avatar_url": "https://p16-sign-va.tiktokcdn.com/avatar.jpg",
                }
            ),
            display_name="TechnoInno",
            avatar_url="https://p16-sign-va.tiktokcdn.com/avatar.jpg",
        )


def configured(**overrides):
    return Settings(
        _env_file=None,
        **{
            "admin_token": PASSWORD,
            "public_origin": ORIGIN,
            "tiktok_client_key": "fake-key",
            "tiktok_client_secret": "fake-secret",
            "tiktok_handle": HANDLE,
            "token_encryption_key": Fernet.generate_key().decode(),
            **overrides,
        },
    )


def field(html, name="csrf"):
    return re.search(rf'name="{name}" value="([^"]+)"', html).group(1)


def sign_in(client):
    page = client.get("/login")
    response = client.post(
        "/login",
        data={"csrf": field(page.text), "password": PASSWORD},
        headers={"Origin": ORIGIN},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return field(client.get("/admin").text)


@pytest.fixture
def tiktok_app(local_engine):
    config, fake = configured(), FakeTikTok()
    app = create_app(config, local_engine, tiktok_client=fake)
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, config, fake


def begin(client, csrf):
    response = client.post("/auth/tiktok/start", data={"csrf": csrf}, follow_redirects=False)
    assert response.status_code == 303
    return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]


def test_tiktok_oauth_configured_requires_handle_and_keys(local_engine):
    base = {
        "admin_token": PASSWORD,
        "public_origin": ORIGIN,
        "tiktok_client_key": "k",
        "tiktok_client_secret": "s",
        "tiktok_handle": HANDLE,
        "token_encryption_key": Fernet.generate_key().decode(),
    }
    assert configured().gates()["tiktok_oauth_configured"] is True
    assert configured(**{**base, "tiktok_handle": ""}).gates()[
        "tiktok_oauth_configured"
    ] is False
    assert configured(**{**base, "tiktok_client_secret": ""}).gates()[
        "tiktok_oauth_configured"
    ] is False
    assert configured().gates()["tiktok_publishing_available"] is False


def test_authorization_url_uses_pkce_and_publish_scope():
    client = TikTokClient(configured())
    url = client.authorization_url(f"{ORIGIN}/auth/tiktok/callback", "state-x", "v" * 64)
    params = parse_qs(urlsplit(url).query)
    assert urlsplit(url).netloc == "www.tiktok.com"
    assert params["client_key"] == ["fake-key"]
    assert params["scope"] == ["video.publish"]
    assert params["response_type"] == ["code"]
    assert params["code_challenge_method"] == ["S256"]
    expected = (
        __import__("base64")
        .urlsafe_b64encode(__import__("hashlib").sha256(b"v" * 64).digest())
        .decode()
        .rstrip("=")
    )
    assert params["code_challenge"] == [expected]


def test_csp_allows_the_tiktok_oauth_redirect(tiktok_app):
    client, _, _ = tiktok_app
    policy = client.get("/login").headers["content-security-policy"]
    assert "form-action 'self' https://accounts.google.com https://www.tiktok.com" in policy


def test_admin_offers_tiktok_connection_and_status_endpoint(tiktok_app):
    client, config, _ = tiktok_app
    sign_in(client)
    assert "Connect TikTok" in client.get("/admin").text
    response = client.get("/api/tiktok/status")
    assert response.status_code == 200
    body = response.json()
    assert body["connected"] is False
    assert body["expected_handle"] == HANDLE
    assert body["oauth_configured"] is True
    assert body["publishing_available"] is False


def test_connection_flow_stores_encrypted_tiktok_account(tiktok_app, local_engine):
    client, config, _ = tiktok_app
    csrf = sign_in(client)
    state = begin(client, csrf)
    response = client.get(
        "/auth/tiktok/callback",
        params={"state": state, "code": "valid-code"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    from tsu.db import make_sessions

    with make_sessions(local_engine).begin() as session:
        account = session.scalar(
            select(SocialAccount).where(SocialAccount.platform == "tiktok")
        )
        assert account is not None
        assert account.handle == "technoinno"
        assert account.external_id == "open-id-123"
        assert account.secret_reference == "oauth:tiktok:open-id-123"
        assert account.approved_for_publication is False
        credential = session.get(OAuthCredential, account.id)
        stored = Fernet(config.token_encryption_key.get_secret_value().encode()).decrypt(
            credential.credentials_encrypted.encode()
        )
        assert json.loads(stored)["open_id"] == "open-id-123"
    status = client.get("/api/tiktok/status").json()
    assert status["connected"] is True
    assert status["handle"] == "technoinno"
    assert status["direct_post_available"] is True
    assert status["display_name"] == "TechnoInno"
    assert status["avatar_url"].endswith(".jpg")


def test_connection_rejects_unexpected_creator_account(tiktok_app):
    client, _, fake = tiktok_app
    fake.wrong_handle = True
    csrf = sign_in(client)
    state = begin(client, csrf)
    response = client.get(
        "/auth/tiktok/callback",
        params={"state": state, "code": "valid-code"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "permission grant is invalid" in response.text


def test_connection_denial_and_state_reuse_are_refused(tiktok_app):
    client, _, _ = tiktok_app
    csrf = sign_in(client)
    state = begin(client, csrf)
    denied = client.get("/auth/tiktok/callback", params={"state": state})
    assert denied.status_code == 400
    reused = client.get(
        "/auth/tiktok/callback", params={"state": state, "code": "valid-code"}
    )
    assert reused.status_code == 400
    fresh = begin(client, csrf)
    assert (
        client.get(
            "/auth/tiktok/callback",
            params={"state": fresh, "code": "valid-code"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    again = client.get(
        "/auth/tiktok/callback", params={"state": fresh, "code": "valid-code"}
    )
    assert again.status_code == 400


def test_exchange_accepts_comma_separated_token_scope(monkeypatch):
    from tsu.tiktok_auth import requests as tiktok_requests

    class FakeReply:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    def fake_post(url, **kwargs):
        if "/oauth/token" in url:
            return FakeReply(
                {
                    "access_token": "act-token",
                    "refresh_token": "ref-token",
                    "open_id": "open-id-123",
                    "scope": "user.info.basic,video.publish",
                    "expires_in": 86400,
                    "token_type": "Bearer",
                    "error": {"code": "ok"},
                }
            )
        if "/creator_info/" in url:
            return FakeReply(
                {
                    "data": {
                        "creator_username": "technoinno",
                        "creator_nickname": "TechnoInno",
                    },
                    "error": {"code": "ok"},
                }
            )
        if "/user/info" in url:
            return FakeReply(
                {
                    "data": {
                        "user": {
                            "open_id": "open-id-123",
                            "display_name": "TechnoInno",
                            "avatar_url": "https://p16-sign-va.tiktokcdn.com/a.jpg",
                        }
                    },
                    "error": {"code": "ok"},
                }
            )
        raise AssertionError(f"Unexpected simulated POST {url}")

    monkeypatch.setattr(tiktok_requests, "post", fake_post)
    monkeypatch.setattr(
        tiktok_requests,
        "get",
        lambda *args, **kwargs: FakeReply(
            {
                "data": {
                    "user": {
                        "open_id": "open-id-123",
                        "display_name": "TechnoInno",
                        "avatar_url": "https://p16-sign-va.tiktokcdn.com/a.jpg",
                    }
                },
                "error": {"code": "ok"},
            }
        ),
    )
    grant = TikTokClient(configured()).exchange(
        "some-code",
        f"{ORIGIN}/auth/tiktok/callback",
        "v" * 64,
        HANDLE,
    )
    assert "video.publish" in grant.scopes
    assert grant.handle == "technoinno"
    assert grant.display_name == "TechnoInno"
    assert grant.open_id == "open-id-123"


def test_user_info_parsing_and_non_failure(monkeypatch):
    from tsu.tiktok_auth import requests as tiktok_requests

    client = TikTokClient(configured())

    class FakeReply:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    def ok(*args, **kwargs):
        return FakeReply(
            {
                "data": {
                    "user": {
                        "open_id": "open-id-123",
                        "display_name": "TechnoInno",
                        "avatar_url": "https://p16-sign-va.tiktokcdn.com/avatar.jpg",
                    }
                },
                "error": {"code": "ok"},
            }
        )

    def broken(*args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(tiktok_requests, "get", ok)
    assert client.user_info("token")["display_name"] == "TechnoInno"
    monkeypatch.setattr(tiktok_requests, "get", broken)
    assert client.user_info("token") == {}


def test_tiktok_start_requires_owner_and_configuration(tiktok_app):
    client, config, _ = tiktok_app
    assert client.post("/auth/tiktok/start", data={"csrf": "x"}).status_code in (401, 403)
    sign_in(client)
    unconfigured = configured(
        tiktok_client_key="", tiktok_client_secret="", tiktok_handle=""
    )
    from tsu.tiktok_auth import TikTokConnections

    bare = TikTokConnections(unconfigured, client.app.state.sessions)
    with pytest.raises(TikTokConnectionError):
        bare.start("unused")


def test_unknown_states_do_not_leak(tiktok_app):
    client, _, _ = tiktok_app
    sign_in(client)
    response = client.get(
        "/auth/tiktok/callback",
        params={"state": "a" * 43, "code": "valid-code"},
    )
    assert response.status_code == 400
