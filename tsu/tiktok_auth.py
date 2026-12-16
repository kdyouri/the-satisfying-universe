"""TikTok creator connection: PKCE authorization, creator binding, encrypted tokens."""

import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

import requests
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select, update

from tsu.models import OAuthCredential, OAuthFlow, SocialAccount, utcnow
from tsu.security import digest

TIKTOK_PUBLISH_SCOPE = "video.publish"
TIKTOK_CONNECTION_SCOPES = (TIKTOK_PUBLISH_SCOPE,)


class TikTokConnectionError(ValueError):
    """Safe user-facing message only; upstream errors may contain secrets."""


def normalize_handle(value):
    return (value or "").strip().lstrip("@").casefold()


@dataclass(frozen=True)
class CreatorGrant:
    open_id: str
    handle: str
    credentials_json: str
    scopes: list[str]
    display_name: str = ""
    avatar_url: str = ""


@dataclass(frozen=True)
class TikTokEndpoints:
    # The application always uses these defaults. Explicit internal injection permits
    # local HTTP simulations without changing production configuration or TLS settings.
    authorize: str = "https://www.tiktok.com/v2/auth/authorize/"
    token: str = "https://open.tiktokapis.com/v2/oauth/token/"
    creator_info: str = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"
    user_info: str = (
        "https://open.tiktokapis.com/v2/user/info/?fields=open_id,display_name,avatar_url"
    )


def _official_or_loopback(value, allowed_hosts):
    parsed = urlsplit(value)
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return
    if parsed.scheme == "https" and parsed.hostname in allowed_hosts and not (
        parsed.username or parsed.password
    ):
        return
    raise ValueError("Only official TikTok or loopback simulation URLs are allowed")


class TikTokClient:
    def __init__(self, settings, http_timeout=(5, 15), endpoints: TikTokEndpoints | None = None):
        self.settings = settings
        self.http_timeout = http_timeout
        self.endpoints = endpoints or TikTokEndpoints()
        for endpoint in (
            self.endpoints.authorize,
            self.endpoints.token,
            self.endpoints.creator_info,
            self.endpoints.user_info,
        ):
            _official_or_loopback(
                endpoint, {"www.tiktok.com", "open.tiktokapis.com", "tiktokapis.com"}
            )

    def code_challenge(self, verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode()).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    def authorization_url(self, redirect_uri: str, state: str, verifier: str) -> str:
        query = urlencode(
            {
                "client_key": self.settings.tiktok_client_key.get_secret_value(),
                "scope": " ".join(TIKTOK_CONNECTION_SCOPES),
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": self.code_challenge(verifier),
                "code_challenge_method": "S256",
            }
        )
        return f"{self.endpoints.authorize}?{query}"

    def _token(self, form):
        try:
            response = requests.post(
                self.endpoints.token,
                data=form,
                timeout=self.http_timeout,
                allow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception:
            raise TikTokConnectionError(
                "TikTok could not complete the connection. "
                "Check API access and try connecting again."
            ) from None
        if not isinstance(payload, dict):
            raise TikTokConnectionError("TikTok returned an invalid token response.")
        error = payload.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            if code and code != "ok":
                raise TikTokConnectionError(
                    "TikTok refused the connection request; try connecting again."
                )
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise TikTokConnectionError("TikTok did not return an access token.")
        granted = payload.get("scope")
        if isinstance(granted, str):
            # TikTok separates granted scopes with commas in the token response.
            granted = [part for part in re.split(r"[,\s]+", granted) if part]
        if not set(TIKTOK_CONNECTION_SCOPES).issubset(granted or ()):
            raise TikTokConnectionError(
                "TikTok did not grant the required direct-post permission."
            )
        open_id = payload.get("open_id")
        if not isinstance(open_id, str) or not 1 <= len(open_id) <= 200:
            raise TikTokConnectionError("TikTok did not identify the connected account.")
        return payload, token, open_id, list(granted)

    def creator_info(self, token: str) -> dict:
        try:
            response = requests.post(
                self.endpoints.creator_info,
                headers={"Authorization": f"Bearer {token}"},
                json={},
                timeout=self.http_timeout,
                allow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception:
            raise TikTokConnectionError(
                "TikTok could not confirm the connected creator; try connecting again."
            ) from None
        data = payload.get("data") if isinstance(payload, dict) else None
        error = payload.get("error") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or (
            isinstance(error, dict) and error.get("code") not in (None, "ok")
        ):
            raise TikTokConnectionError(
                "TikTok did not confirm the connected creator; try connecting again."
            )
        return data

    def user_info(self, token: str) -> dict:
        try:
            response = requests.get(
                self.endpoints.user_info,
                headers={"Authorization": f"Bearer {token}"},
                timeout=self.http_timeout,
                allow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
        except Exception:
            # The display profile is helpful but never blocks a valid connection.
            return {}
        data = payload.get("data") if isinstance(payload, dict) else None
        user = data.get("user") if isinstance(data, dict) else None
        return user if isinstance(user, dict) else {}

    def exchange(
        self, code: str, redirect_uri: str, verifier: str, expected_handle: str
    ) -> CreatorGrant:
        payload, token, open_id, granted = self._token(
            {
                "client_key": self.settings.tiktok_client_key.get_secret_value(),
                "client_secret": self.settings.tiktok_client_secret.get_secret_value(),
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            }
        )
        creator = self.creator_info(token)
        handle = normalize_handle(creator.get("creator_username"))
        if not handle:
            raise TikTokConnectionError(
                "TikTok did not return the creator's username; try connecting again."
            )
        if expected_handle and handle != normalize_handle(expected_handle):
            raise TikTokConnectionError(
                "The selected TikTok account is not the configured TechnoInno account."
            )
        profile = self.user_info(token)
        credentials = {
            "access_token": token,
            "refresh_token": payload.get("refresh_token"),
            "open_id": open_id,
            "scope": granted,
            "expires_in": int(payload.get("expires_in") or 0),
            "token_type": payload.get("token_type") or "Bearer",
            "client_key": self.settings.tiktok_client_key.get_secret_value(),
            "obtained_at": utcnow().isoformat(),
            "display_name": profile.get("display_name") or "",
            "avatar_url": profile.get("avatar_url") or "",
        }
        return CreatorGrant(
            open_id=open_id,
            handle=handle,
            credentials_json=json.dumps(credentials),
            scopes=granted,
            display_name=credentials["display_name"],
            avatar_url=credentials["avatar_url"],
        )


class TikTokConnections:
    def __init__(self, settings, sessions, client=None):
        self.settings = settings
        self.sessions = sessions
        self.client = client or TikTokClient(settings)

    def cipher(self) -> Fernet:
        try:
            return Fernet(self.settings.token_encryption_key.get_secret_value().encode())
        except (ValueError, TypeError):
            raise TikTokConnectionError("Secure credential storage is not configured.") from None

    def redirect_uri(self) -> str:
        return f"{self.settings.public_origin}/auth/tiktok/callback"

    def start(self, owner_session_hash: str | None) -> str:
        if not owner_session_hash:
            raise TikTokConnectionError("Sign in through the owner login page to connect TikTok.")
        if not self.settings.gates()["tiktok_oauth_configured"]:
            raise TikTokConnectionError("TikTok OAuth configuration is incomplete.")
        state = secrets.token_urlsafe(40)
        verifier = secrets.token_urlsafe(64)
        cipher = self.cipher()
        with self.sessions.begin() as session:
            session.add(
                OAuthFlow(
                    state_hash=digest(state),
                    owner_session_hash=owner_session_hash,
                    verifier_encrypted=cipher.encrypt(verifier.encode()).decode(),
                    expected_channel_id=self.settings.tiktok_handle,
                    redirect_uri=self.redirect_uri(),
                    expires_at=utcnow() + timedelta(minutes=10),
                )
            )
        return self.client.authorization_url(self.redirect_uri(), state, verifier)

    def complete(
        self, owner_session_hash: str | None, state: str, code: str | None, denied: bool = False
    ) -> None:
        if not owner_session_hash or not state:
            raise TikTokConnectionError("The TikTok connection session is missing or invalid.")
        # Atomic compare/update consumes the state before any token request, including denials.
        with self.sessions.begin() as session:
            row = session.execute(
                update(OAuthFlow)
                .where(
                    OAuthFlow.state_hash == digest(state),
                    OAuthFlow.owner_session_hash == owner_session_hash,
                    OAuthFlow.expires_at > utcnow(),
                    OAuthFlow.consumed_at.is_(None),
                )
                .values(consumed_at=utcnow())
                .returning(
                    OAuthFlow.verifier_encrypted,
                    OAuthFlow.expected_channel_id,
                    OAuthFlow.redirect_uri,
                )
            ).first()
        if row is None:
            raise TikTokConnectionError("The TikTok connection link expired or was already used.")
        if denied:
            raise TikTokConnectionError(
                "TikTok authorization was cancelled. No connection was saved."
            )
        if not code or len(code) > 4096:
            raise TikTokConnectionError("TikTok did not return a valid authorization code.")
        if normalize_handle(row.expected_channel_id) != normalize_handle(
            self.settings.tiktok_handle
        ):
            raise TikTokConnectionError(
                "The configured TikTok account changed; start a new connection."
            )
        cipher = self.cipher()
        try:
            verifier = cipher.decrypt(row.verifier_encrypted.encode()).decode()
        except InvalidToken:
            raise TikTokConnectionError(
                "Secure storage configuration changed. Start a new TikTok connection."
            ) from None
        grant = self.client.exchange(code, row.redirect_uri, verifier, row.expected_channel_id)
        if normalize_handle(grant.handle) != normalize_handle(
            row.expected_channel_id
        ) or not set(TIKTOK_CONNECTION_SCOPES).issubset(grant.scopes):
            raise TikTokConnectionError(
                "The returned TikTok account or permission grant is invalid."
            )
        encrypted = cipher.encrypt(grant.credentials_json.encode()).decode()
        with self.sessions.begin() as session:
            account = session.scalar(
                select(SocialAccount).where(
                    SocialAccount.platform == "tiktok",
                    SocialAccount.external_id == grant.open_id,
                )
            )
            if account is None:
                account = SocialAccount(
                    platform="tiktok",
                    external_id=grant.open_id,
                    handle=grant.handle,
                    scopes=grant.scopes,
                    secret_reference=f"oauth:tiktok:{grant.open_id}",
                    approved_for_publication=False,
                )
                session.add(account)
                session.flush()
            account.handle = grant.handle
            account.scopes = grant.scopes
            account.approved_for_publication = False
            stored = session.get(OAuthCredential, account.id)
            if stored is None:
                session.add(OAuthCredential(account_id=account.id, credentials_encrypted=encrypted))
            else:
                stored.credentials_encrypted = encrypted
                stored.updated_at = utcnow()

    def status(self) -> dict:
        expected = normalize_handle(self.settings.tiktok_handle)
        with self.sessions() as session:
            accounts = session.scalars(
                select(SocialAccount).where(SocialAccount.platform == "tiktok")
            ).all()
            matching = next(
                (a for a in accounts if normalize_handle(a.handle) == expected), None
            )
            credential = session.get(OAuthCredential, matching.id) if matching else None
            connected = bool(credential)
            direct_post = connected and TIKTOK_PUBLISH_SCOPE in (matching.scopes or [])
            profile = {}
            if credential:
                try:
                    raw = json.loads(
                        self.cipher().decrypt(credential.credentials_encrypted.encode())
                    )
                    profile = {
                        "display_name": raw.get("display_name") or "",
                        "avatar_url": raw.get("avatar_url") or "",
                    }
                except (InvalidToken, ValueError, KeyError):
                    profile = {}
            return {
                "connected": connected,
                "expected_handle": self.settings.tiktok_handle,
                "handle": matching.handle if matching else None,
                **profile,
                "direct_post_available": direct_post,
                "publishing_enabled": self.settings.tiktok_publishing_authorized,
                "reason": (
                    "Publication remains owner-authorized per platform."
                    if connected
                    else "Connect the configured TikTok account from this control room."
                ),
            }
