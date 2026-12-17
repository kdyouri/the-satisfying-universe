"""TikTok Direct Post engine with durable chunked upload and safe reconciliation."""

import hashlib
import json
import re
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import requests
from sqlalchemy import select, text, update

from tsu.db import make_sessions
from tsu.media import inspect_final
from tsu.models import (
    OAuthCredential,
    Publication,
    SocialAccount,
    SystemSetting,
    Video,
    VideoGeneration,
    utcnow,
)
from tsu.tiktok_auth import TikTokConnectionError, TikTokConnections, normalize_handle
from tsu.youtube_upload import UploadError

CHUNK = 8 * 1024 * 1024
MAX_TITLE_WEIGHT = 2200


def weighted_length(value: str) -> int:
    # TikTok counts characters outside the Latin-1 range as two characters.
    return sum(2 if ord(c) > 127 else 1 for c in value)


def chunk_split(size: int) -> tuple[int, int]:
    """TikTok chunk rules: 5-64 MiB per chunk, a smaller video is sent whole,
    total_chunk_count is video_size divided by chunk_size rounded down, and the
    final chunk may exceed chunk_size up to 128 MiB."""
    chunk = min(size, 64 * 1024 * 1024)
    return chunk, max(1, size // chunk)


@dataclass(frozen=True)
class TikTokEndpoints:
    # The application always uses these defaults. Explicit internal injection permits
    # local HTTP simulations without changing production configuration or TLS settings.
    init: str = "https://open.tiktokapis.com/v2/post/publish/video/init/"
    status: str = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"
    token: str = "https://open.tiktokapis.com/v2/oauth/token/"
    creator_info: str = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"
    inbox_init: str = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"


class TikTokHTTP:
    def __init__(self, endpoints=None, timeout=(10, 120), chunk_size=CHUNK):
        self.endpoints = endpoints or TikTokEndpoints()
        defaults = TikTokEndpoints()
        for name in ("init", "status", "token", "creator_info", "inbox_init"):
            value = getattr(self.endpoints, name)
            parsed = urlsplit(value)
            if value != getattr(defaults, name) and not (
                parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
            ):
                raise ValueError("Only official TikTok or loopback simulation URLs are allowed")
        self.chunk_size, self.timeout = chunk_size, timeout
        self.session, self.token = requests.Session(), None

    def request(self, method, url, *, authenticated=True, **kwargs):
        headers = kwargs.pop("headers", {})
        if authenticated:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            return self.session.request(
                method, url, headers=headers, timeout=self.timeout, allow_redirects=False, **kwargs
            )
        except requests.RequestException:
            raise UploadError("TikTok connection interrupted; reconcile the saved upload") from None

    @staticmethod
    def data(response):
        if response.status_code not in (200, 201):
            reason = ""
            try:
                value = response.json()["error"]["code"]
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", value):
                    reason = f" ({value})"
            except (ValueError, KeyError, TypeError):
                pass
            raise UploadError(f"TikTok HTTP {response.status_code}{reason}")
        try:
            value = response.json()
            if not isinstance(value, dict):
                raise ValueError
        except ValueError:
            raise UploadError(
                "TikTok returned an invalid response; reconcile saved state"
            ) from None
        code = (value.get("error") or {}).get("code")
        if code not in (None, "", "ok"):
            raise UploadError(f"TikTok refused the request ({code}); reconcile saved state")
        if "data" not in value or not isinstance(value["data"], dict):
            raise UploadError(
                "TikTok returned an invalid response; reconcile saved state"
            ) from None
        return value["data"]

    @staticmethod
    def token_data(response):
        """TikTok's token endpoint answers with a flat JSON, not a data envelope."""
        if response.status_code not in (200, 201):
            raise UploadError(f"TikTok HTTP {response.status_code}")
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError
        except ValueError:
            raise UploadError(
                "TikTok returned an invalid token response; retry verification"
            ) from None
        error = payload.get("error")
        if isinstance(error, str) and error not in ("", "ok", "none"):
            raise UploadError(f"TikTok refused the token request ({error})")
        if isinstance(error, dict) and error.get("code") not in (None, "", "ok"):
            raise UploadError(f"TikTok refused the token request ({error.get('code')})")
        if not isinstance(payload.get("access_token"), str) or not payload["access_token"]:
            raise UploadError("TikTok did not return an access token; reconnect TikTok")
        return payload

    @staticmethod
    def upload_url(value):
        actual = urlsplit(value)
        loopback = actual.scheme == "http" and actual.hostname in ("127.0.0.1", "localhost")
        official = actual.scheme == "https" and (
            actual.hostname == "open-upload.tiktokapis.com"
            or (actual.hostname or "").endswith(".tiktokapis.com")
        )
        # Values are never logged: only the shape (scheme/host/path/param names).
        shape = f"{actual.scheme or 'none'}://{actual.hostname or 'none'}{actual.path or '/'}"
        if not (
            loopback
            or (
                official
                and actual.path
                and not actual.fragment
                and not actual.username
                and not actual.password
                and parse_qs(actual.query)
                and len(value) <= 8192
            )
        ):
            params = sorted(parse_qs(actual.query)) if actual.query else []
            raise UploadError(
                f"Untrusted TikTok upload URL (shape {shape}, params {params}); "
                "no video or credential was sent"
            )
        return value


@contextmanager
def tiktok_lock(engine):
    if engine.dialect.name != "postgresql":
        raise UploadError("Live TikTok publication state requires PostgreSQL")
    with engine.connect() as connection:
        if not connection.scalar(text("SELECT pg_try_advisory_lock(865190043)")):
            raise UploadError("This TikTok publication is already active")
        try:
            yield
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(865190043)"))


class TikTokDirectPost:
    """One durable direct post of a single local video to the configured TikTok account."""

    privacy_level = "SELF_ONLY"

    def __init__(self, settings, engine, asset, caption, http=None, draft=False):
        self.settings, self.engine = settings, engine
        self.sessions = make_sessions(engine)
        self.http = http or TikTokHTTP()
        self.asset = asset
        self.caption = caption
        self.draft = draft
        self.video_id = None
        self.operation_key = None
        self.native_seconds = None
        self.technical = None
        self.creator = {}
        self.interaction = {}
        self._cipher = None

    @property
    def cipher(self):
        if self._cipher is None:
            try:
                self._cipher = TikTokConnections(self.settings, self.sessions).cipher()
            except TikTokConnectionError:
                raise UploadError("Secure TikTok credential storage is not configured") from None
        return self._cipher

    def close(self):
        self.http.session.close()

    def inspect_asset(self):
        return inspect_final(self.asset, require_audio=True)

    def plan(self):
        if not self.asset.is_file() or not 0 < self.asset.stat().st_size <= 2 * 1024 * 1024 * 1024:
            raise UploadError("The approved video is missing or exceeds the TikTok size limit")
        if self.draft:
            # An inbox draft is finished inside TikTok: no caption or privacy is sent.
            caption = ""
        elif 1 <= weighted_length(self.caption) <= MAX_TITLE_WEIGHT:
            caption = self.caption
        else:
            raise UploadError("The TikTok caption is empty or exceeds the platform limit")
        try:
            self.technical = self.inspect_asset()
        except (subprocess.SubprocessError, ValueError, KeyError):
            raise UploadError("The video file cannot be decoded; no upload started") from None
        if not self.technical["technical_pass"] and not getattr(self, "owner_fallback", False):
            raise UploadError("The video does not pass technical checks")
        duration = self.technical_duration()
        if not 1 <= duration <= 600:
            raise UploadError("The video duration is outside the TikTok direct-post range")
        with self.asset.open("rb") as media:
            digest = hashlib.file_digest(media, "sha256").hexdigest()
        size = self.asset.stat().st_size
        chunk, total = chunk_split(size)
        return {
            "mode": "inbox" if self.draft else "direct",
            "asset_sha256": digest,
            "bytes": size,
            "duration_seconds": duration,
            "caption": caption,
            "privacy_level": self.privacy_level,
            "chunk_size": chunk,
            "total_chunk_count": total,
            "post_info": self.post_info(),
        }

    def post_info(self):
        if self.draft:
            return None
        interaction = getattr(self, "interaction", None) or {}
        return {
            "title": self.caption,
            "privacy_level": self.privacy_level,
            "disable_comment": bool(interaction.get("disable_comment", False)),
            "disable_duet": bool(interaction.get("disable_duet", False)),
            "disable_stitch": bool(interaction.get("disable_stitch", False)),
            "brand_content_toggle": bool(interaction.get("brand_content_toggle", False)),
            "brand_organic_toggle": bool(interaction.get("brand_organic_toggle", False)),
            "is_aigc": True,
        }

    def technical_duration(self):
        if not self.technical:
            return None
        return float(self.technical["metadata"]["format"]["duration"])

    def authorize(self):
        expected = normalize_handle(self.settings.tiktok_handle)
        with self.sessions() as db:
            account = next(
                (
                    a
                    for a in db.scalars(
                        select(SocialAccount).where(SocialAccount.platform == "tiktok")
                    ).all()
                    if normalize_handle(a.handle) == expected
                ),
                None,
            )
            credential = db.get(OAuthCredential, account.id) if account else None
            if not credential or "video.publish" not in (account.scopes or []):
                raise UploadError(
                    "Connect the expected TikTok account with direct-post permission"
                )
            original, account_id = credential.credentials_encrypted, account.id
        try:
            raw = json.loads(self.cipher.decrypt(original.encode()))
            if raw["client_key"] != self.settings.tiktok_client_key.get_secret_value():
                raise ValueError
            obtained = datetime.fromisoformat(raw.get("obtained_at", "1970-01-01T00:00:00+00:00"))
            if obtained.tzinfo is None:
                obtained = obtained.replace(tzinfo=UTC)
            expires = obtained + timedelta(seconds=int(raw.get("expires_in") or 0))
        except Exception:
            raise UploadError("Saved TikTok grant is invalid; reconnect TikTok") from None
        if not raw.get("access_token") or not raw.get("refresh_token") or (
            expires < utcnow() + timedelta(seconds=90)
        ):
            result = self.refresh(raw)
            raw.update(
                access_token=result["access_token"],
                expires_in=int(result.get("expires_in") or 0),
                obtained_at=utcnow().isoformat(),
            )
            if result.get("refresh_token"):
                raw["refresh_token"] = result["refresh_token"]
            with self.sessions.begin() as db:
                changed = db.execute(
                    update(OAuthCredential)
                    .where(
                        OAuthCredential.account_id == account_id,
                        OAuthCredential.credentials_encrypted == original,
                    )
                    .values(
                        credentials_encrypted=self.cipher.encrypt(json.dumps(raw).encode()).decode(),
                        updated_at=utcnow(),
                    )
                ).rowcount
                if changed != 1:
                    raise UploadError(
                        "TikTok connection changed during refresh; retry verification"
                    )
        self.http.token = raw["access_token"]
        creator = self.http.data(
            self.http.request("POST", self.http.endpoints.creator_info, json={})
        )
        self.creator = {
            "username": creator.get("creator_username"),
            "nickname": creator.get("creator_nickname"),
        }
        if self.technical_duration() is not None:
            maximum = creator.get("max_video_post_duration_sec")
            if isinstance(maximum, int) and maximum > 0 and self.technical_duration() > maximum:
                raise UploadError("The video exceeds this TikTok account's maximum post duration")
        self.account_id = account_id

    def refresh(self, raw):
        result = self.http.token_data(
            self.http.request(
                "POST",
                self.http.endpoints.token,
                authenticated=False,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": raw["refresh_token"],
                    "client_key": raw["client_key"],
                    "client_secret": self.settings.tiktok_client_secret.get_secret_value(),
                },
            )
        )
        return result

    def snapshot(self):
        with self.sessions() as db:
            state = db.get(SystemSetting, self.operation_key)
            if not state:
                return {"status": "not_uploaded", "privacy": self.privacy_level, "url": None}
            publication_id = state.value.get("publication_id") if "plan" in state.value else None
            if not publication_id:
                raise UploadError(
                    "The saved TikTok operation state is incomplete; owner attention required"
                )
            pub = db.get(Publication, publication_id)
            return {
                "publication_id": pub.id,
                "publish_id": pub.remote_id,
                "post_id": state.value.get("post_id"),
                "status": pub.status,
                "privacy": state.value.get("verified", {}).get("privacy", self.privacy_level),
                "url": pub.url,
                "last_error": pub.last_error,
                "verified": state.value.get("verified"),
                "sha256": state.value["plan"].get("asset_sha256"),
            }

    def init_post(self, plan):
        source_info = {
            "source": "FILE_UPLOAD",
            "video_size": plan["bytes"],
            "chunk_size": plan["chunk_size"],
            "total_chunk_count": plan["total_chunk_count"],
        }
        if self.draft:
            endpoint, body = self.http.endpoints.inbox_init, {"source_info": source_info}
        else:
            endpoint, body = self.http.endpoints.init, {
                "post_info": plan["post_info"],
                "source_info": source_info,
            }
        response = self.http.request("POST", endpoint, json=body)
        if response.status_code not in (200, 201):
            # A definitive TikTok refusal created no publish task; the initiation is
            # not ambiguous, so the saved intent returns to a retryable state.
            reason = ""
            try:
                value = response.json()["error"]["code"]
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", value):
                    reason = value
            except (ValueError, KeyError, TypeError):
                pass
            with self.sessions.begin() as db:
                state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                pub = db.get(Publication, state.value["publication_id"], with_for_update=True)
                pub.status = "prepared"
                pub.last_error = f"TikTok refused the initiation ({reason or response.status_code})"
            raise UploadError(
                f"TikTok refused the initiation ({reason or response.status_code})"
            )
        data = self.http.data(response)
        publish_id, upload_url = data.get("publish_id"), data.get("upload_url")

        def reject_locally(reason: str) -> UploadError:
            # The initiation response was fully received and rejected by a local
            # check: no bytes were sent, so a corrected retry may initiate again.
            with self.sessions.begin() as db:
                state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                pub = db.get(Publication, state.value["publication_id"], with_for_update=True)
                pub.status = "prepared"
                pub.last_error = reason
            return UploadError(reason)

        if not isinstance(publish_id, str) or not 1 <= len(publish_id) <= 250:
            raise reject_locally("TikTok did not return a usable publish ID; no upload started")
        try:
            validated = self.http.upload_url(upload_url or "")
        except UploadError as error:
            raise reject_locally(str(error)) from None
        return publish_id, validated

    def upload(self):
        with tiktok_lock(self.engine):
            plan = self.plan()
            self.authorize()
            with self.sessions.begin() as db:
                state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                if state:
                    if state.value["plan"] != plan:
                        raise UploadError(
                            "The prepared video or caption changed; no duplicate post"
                        )
                    pub = db.get(Publication, state.value["publication_id"], with_for_update=True)
                else:
                    video = self.video_record(db, plan)
                    pub = Publication(
                        video_id=video.id, social_account_id=self.account_id, status="prepared"
                    )
                    db.add(pub)
                    db.flush()
                    state = SystemSetting(
                        key=self.operation_key, value={"plan": plan, "publication_id": pub.id}
                    )
                    db.add(state)
                known_id, encrypted_url, prior = (
                    pub.remote_id,
                    pub.upload_session_reference,
                    pub.status,
                )
                if not known_id and not encrypted_url:
                    if prior != "prepared":
                        raise UploadError(
                            "An earlier initiation is ambiguous; do not start another"
                        )
                    pub.status = "starting"
            if known_id:
                return self.reconcile()
            if encrypted_url:
                upload_url = self.http.upload_url(
                    self.cipher.decrypt(encrypted_url.encode()).decode()
                )
            else:
                publish_id, upload_url = self.init_post(plan)
                with self.sessions.begin() as db:
                    state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                    pub = db.get(
                        Publication, state.value["publication_id"], with_for_update=True
                    )
                    pub.remote_id = publish_id
                    pub.upload_session_reference = self.cipher.encrypt(
                        upload_url.encode()
                    ).decode()
                    pub.status = "uploading"
            self.transfer(upload_url, plan)
        return self.reconcile()

    def transfer(self, upload_url, plan):
        size, chunk_size = plan["bytes"], plan["chunk_size"]
        total = plan["total_chunk_count"]
        offset = 0
        with self.asset.open("rb") as media:
            for index in range(total):
                remaining = size - offset
                length = remaining if index + 1 == total else min(chunk_size, remaining)
                chunk = media.read(length)
                if len(chunk) != length:
                    raise UploadError("The approved media changed during its TikTok upload")
                end = offset + length - 1
                response = self.http.request(
                    "PUT",
                    upload_url,
                    data=chunk,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Length": str(length),
                        "Content-Range": f"bytes {offset}-{end}/{size}",
                    },
                )
                # 201: the post process starts; 206: the chunk was accepted.
                if response.status_code not in (200, 201, 206):
                    reason = ""
                    try:
                        value = response.json()["error"]["code"]
                        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", value):
                            reason = f" ({value})"
                    except (ValueError, KeyError, TypeError):
                        pass
                    raise UploadError(f"TikTok upload HTTP {response.status_code}{reason}")
                offset += length
        with self.sessions.begin() as db:
            state = db.get(SystemSetting, self.operation_key, with_for_update=True)
            pub = db.get(Publication, state.value["publication_id"], with_for_update=True)
            pub.status = "processing_inbox" if self.draft else "processing_private"

    def video_record(self, db, plan):
        video = db.get(Video, self.video_id)
        if video is None or video.sha256 != plan["asset_sha256"]:
            raise UploadError("The approved video record does not match the prepared media")
        if db.get(VideoGeneration, video.generation_id) is None:
            raise UploadError("The video's production record is missing")
        return video

    def reconcile(self):
        current = self.snapshot()
        if not current.get("publish_id"):
            return current
        self.authorize()
        data = self.http.data(
            self.http.request(
                "POST",
                self.http.endpoints.status,
                json={"publish_id": current["publish_id"]},
            )
        )
        remote_state = (data.get("status") or "").strip().upper()
        if self.draft:
            # An inbox draft is finished inside TikTok; no public post is created here.
            if remote_state not in ("", "PROCESSING_UPLOAD", "PROCESSING_FEED", "SEND_TO_INBOX"):
                raise UploadError("Unexpected TikTok draft state; owner attention required")
            if remote_state != "SEND_TO_INBOX":
                return current
            with self.sessions.begin() as db:
                state = db.get(SystemSetting, self.operation_key)
                state.value = {
                    **state.value,
                    "verified": {
                        "tiktok_status": remote_state,
                        "mode": "inbox",
                        "creator": self.creator,
                    },
                }
                pub = db.get(Publication, state.value["publication_id"])
                pub.status, pub.last_error, pub.upload_session_reference = (
                    "sent_to_inbox",
                    None,
                    None,
                )
            return self.snapshot()
        post_id = data.get("publically_available_post_id") or data.get(
            "publicly_available_post_id"
        )
        if remote_state == "PUBLISHED" and not (
            isinstance(post_id, str) and 1 <= len(post_id) <= 250
        ):
            raise UploadError("TikTok published without a verifiable post ID; owner attention")
        if remote_state in ("", "PROCESSING_UPLOAD", "PROCESSING_FEED"):
            return current
        if remote_state not in (
            "PUBLISHED",
            "PUBLISH_COMPLETE",
            "FAILED",
            "PUBLISH_TASK_NOT_FOUND",
        ):
            raise UploadError("Unexpected TikTok post state; owner attention required")
        verified = {
            "tiktok_status": remote_state,
            "privacy": self.privacy_level,
            "creator": self.creator,
            "post_id": post_id,
        }
        with self.sessions.begin() as db:
            state = db.get(SystemSetting, self.operation_key)
            state.value = {**state.value, "verified": verified, "post_id": post_id}
            pub = db.get(Publication, state.value["publication_id"])
            pub.upload_session_reference = None
            if remote_state == "FAILED":
                pub.status, pub.last_error = (
                    "processing_failed",
                    "TikTok reported the post failed; owner attention required",
                )
            elif remote_state == "PUBLISH_TASK_NOT_FOUND":
                pub.status, pub.last_error = (
                    "publication_verification_required",
                    "TikTok no longer tracks this publish task; owner attention required",
                )
            else:
                # PUBLISH_COMPLETE is the terminal state TikTok reports; SELF_ONLY
                # posts carry no publicly available post ID, so the URL stays empty.
                pub.status = (
                    "processed_private"
                    if self.privacy_level == "SELF_ONLY"
                    else "processed_public"
                )
                pub.last_error = None
                if isinstance(post_id, str) and 1 <= len(post_id) <= 250:
                    pub.url = (
                        f"https://www.tiktok.com/@{normalize_handle(self.creator.get('username'))}"
                        f"/video/{post_id}"
                    )
        return self.snapshot()

    def publish(self):
        with self.sessions() as db:
            if db.get(Video, self.video_id) is None:
                raise UploadError("Unknown production video")
        current = self.reconcile() if self.snapshot().get("publish_id") else self.upload()
        if current["status"] in {"processing_private", "processing_inbox", "uploaded_unverified"}:
            return current
        expected_terminal = {"processed_private", "processed_public"}
        if self.draft:
            expected_terminal.add("sent_to_inbox")
        if current["status"] not in expected_terminal:
            raise UploadError("The TikTok post did not complete successfully")
        with self.sessions.begin() as db:
            publication = db.get(Publication, current["publication_id"])
            if self.privacy_level != "SELF_ONLY":
                publication.published_at = publication.published_at or utcnow()
        return current
