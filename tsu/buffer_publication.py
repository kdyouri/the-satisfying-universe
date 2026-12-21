"""Buffer-backed TikTok public publication with durable state and safe errors."""

import base64
import hashlib
import json
import re
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

import requests
from sqlalchemy import select, text

from tsu.db import make_sessions
from tsu.media import inspect_final
from tsu.models import (
    Concept,
    ProductionJob,
    Publication,
    SocialAccount,
    SystemSetting,
    Video,
    VideoGeneration,
    utcnow,
)
from tsu.native_profile import SECONDS, is_native
from tsu.publication_policy import job_publication_eligible
from tsu.tiktok_job import tiktok_caption
from tsu.workflow import VERSION, ProductionBrief
from tsu.youtube_upload import UploadError

MAX_TITLE_WEIGHT = 2200


def weighted_length(value: str) -> int:
    # TikTok counts characters outside the Latin-1 range as two characters.
    return sum(2 if ord(c) > 127 else 1 for c in value)


@dataclass(frozen=True)
class BufferEndpoints:
    # The application always uses these defaults. Explicit internal injection permits
    # local HTTP simulations without changing production configuration or TLS settings.
    graphql: str = "https://api.buffer.com"
    uploads: str = "https://uploads.buffer.com/uploads"


class BufferHTTP:
    def __init__(self, endpoints=None, timeout=(10, 300)):
        self.endpoints = endpoints or BufferEndpoints()
        defaults = BufferEndpoints()
        for name in ("graphql", "uploads"):
            value = getattr(self.endpoints, name)
            parsed = urlsplit(value)
            if value != getattr(defaults, name) and not (
                parsed.scheme == "http" and parsed.hostname == "127.0.0.1"
            ):
                raise ValueError("Only official Buffer or loopback simulation URLs are allowed")
        self.timeout = timeout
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
            raise UploadError(
                "Buffer connection interrupted; reconcile the saved state"
            ) from None

    @staticmethod
    def data(response):
        """GraphQL envelope: a dict with data, or an errors list of user-safe messages."""
        if response.status_code not in (200, 201):
            reason = ""
            try:
                value = response.json().get("error")
                if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9 ._\-]{1,120}", value):
                    reason = f" ({value})"
            except (ValueError, TypeError):
                pass
            raise UploadError(f"Buffer HTTP {response.status_code}{reason}")
        try:
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            raise UploadError(
                "Buffer returned an invalid response; reconcile saved state"
            ) from None
        errors = body.get("errors") or []
        if errors:
            if isinstance(errors, list) and isinstance(errors[0], dict):
                message = str(errors[0].get("message", "unknown"))[:120]
            else:
                message = "unknown"
            raise UploadError(f"Buffer refused the request ({message})")
        return body

    @staticmethod
    def asset(response):
        """The tus upload service answers 201 with a plain asset JSON body."""
        if response.status_code not in (200, 201):
            raise UploadError(f"Buffer upload HTTP {response.status_code}")
        try:
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("id"), str):
                raise ValueError
        except ValueError:
            raise UploadError(
                "Buffer returned an invalid asset response; reconcile saved state"
            ) from None
        return payload


@contextmanager
def buffer_lock(engine):
    # Advisory lock IDs must stay unique per subsystem: 865190041 pilot, 865190042
    # YouTube, 865190043 TikTok, 865190045 Buffer. The workflow lock (865190044) is
    # held for the whole run(), so sharing an ID here made every automatic Buffer
    # publication refuse itself ("already active") from a second pooled connection.
    if engine.dialect.name != "postgresql":
        raise UploadError("Live Buffer publication state requires PostgreSQL")
    with engine.connect() as connection:
        if not connection.scalar(text("SELECT pg_try_advisory_lock(865190045)")):
            raise UploadError("This Buffer publication is already active")
        try:
            yield
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(865190045)"))


CREATE_POST_MUTATION_TEMPLATE = """
mutation CreatePost {{
  createPost(
    input: {{
      text: {text}
      channelId: {channel_id}
      schedulingType: automatic
      mode: customScheduled
      dueAt: {due_at}
      assets: [{{ video: {{ id: {asset_id} }} }}]
    }}
  ) {{
    ... on PostActionSuccess {{
      post {{
        id
        status
        dueAt
      }}
    }}
    ... on MutationError {{
      message
    }}
  }}
}}
"""

ACCOUNT_QUERY = "query { account { organizations { id } } }"


def _CHANNELS_QUERY(organization_id: str) -> str:
    return (
        "query { channels(input: { organizationId: "
        f"{_gql_string(organization_id)} }}) {{ id service type }} }}"
    )


def _POSTS_QUERY(organization_id: str, channel_id: str) -> str:
    return (
        "query { posts(first: 25, input: { organizationId: "
        f"{_gql_string(organization_id)}, filter: {{ channelIds: "
        f"[{_gql_string(channel_id)}] }} }}) {{ edges {{ node {{ id status dueAt }} }} }} }}"
    )


def _gql_string(value: str) -> str:
    # JSON string escaping is valid GraphQL; ids are pre-validated.
    return json.dumps(value)


def _safe_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,64}", value or ""):
        raise UploadError("The Buffer identifier has an unexpected shape; refusing to send")
    return value


class BufferPost:
    """One durable public TikTok post of a single local video through Buffer."""

    def __init__(self, settings, engine, job_id, result, http=None):
        self.settings, self.engine = settings, engine
        self.sessions = make_sessions(engine)
        self.http = http or BufferHTTP()
        self.http.token = settings.buffer_access_token.get_secret_value()
        self.job_id, self.video_id = job_id, result["video_id"]
        self.operation_key = "buffer:job:" + job_id
        self.native_seconds = None
        self.technical = None
        with self.sessions() as db:
            job = db.get(ProductionJob, job_id)
            video = db.get(Video, self.video_id)
            if not job or job.payload.get("workflow_version") != VERSION or not video:
                raise UploadError("Unknown production job/video")
            if video.concept_id != job.concept_id or video.sha256 != result["sha256"]:
                raise UploadError("The approved video does not belong to this production job")
            self.native = is_native(job.payload.get("production_profile"))
            self.native_seconds = None
            if self.native:
                profile = job.payload.get("production_profile", {})
                self.native_seconds = (
                    profile.get("duration_seconds") if isinstance(profile, dict) else None
                ) or SECONDS
            from tsu.native_production import NativeProductionBrief

            schema = NativeProductionBrief if self.native else ProductionBrief
            brief = schema.model_validate(db.get(Concept, video.concept_id).brief)
            self.brief = brief
            self.target = job.payload["visibility"]
            self.asset = Path(video.final_key)
            if not self.asset.resolve().is_relative_to(
                (settings.data_root / "jobs" / job_id).resolve()
            ):
                raise UploadError("Production media is outside its job directory")
            self.caption = tiktok_caption(
                brief.localizations.model_dump(by_alias=True), brief.hashtags
            )
            state = db.get(SystemSetting, self.operation_key)
            if state:
                # A saved publication intent must not silently change on a retry.
                self.caption = state.value["plan"]["caption"]

    def close(self):
        self.http.session.close()

    def inspect_asset(self):
        return inspect_final(self.asset, require_audio=True, native_seconds=self.native_seconds)

    def plan(self):
        if not self.asset.is_file() or not 0 < self.asset.stat().st_size <= 100 * 1024 * 1024:
            raise UploadError("The approved video is missing or exceeds the Buffer size limit")
        if not 1 <= weighted_length(self.caption) <= MAX_TITLE_WEIGHT:
            raise UploadError("The caption is empty or exceeds the platform limit")
        try:
            self.technical = self.inspect_asset()
        except (subprocess.SubprocessError, ValueError, KeyError):
            raise UploadError("The video file cannot be decoded; no upload started") from None
        if not self.technical["technical_pass"] and not getattr(self, "owner_fallback", False):
            raise UploadError("The video does not pass technical checks")
        with self.asset.open("rb") as media:
            digest = hashlib.file_digest(media, "sha256").hexdigest()
        return {"asset_sha256": digest, "caption": self.caption}

    def snapshot(self):
        with self.sessions() as db:
            state = db.get(SystemSetting, self.operation_key)
            if not state:
                return {"status": "not_uploaded", "url": None}
            publication_id = state.value.get("publication_id") if "plan" in state.value else None
            if not publication_id:
                raise UploadError(
                    "The saved Buffer operation state is incomplete; owner attention required"
                )
            pub = db.get(Publication, publication_id)
            return {
                "publication_id": pub.id,
                "buffer_id": pub.remote_id,
                "status": pub.status,
                "url": pub.url,
                "last_error": pub.last_error,
                "verified": state.value.get("verified"),
                "sha256": state.value["plan"].get("asset_sha256"),
            }

    def resolve_targets(self):
        configured_org = self.settings.buffer_organization_id
        configured_channel = self.settings.buffer_channel_id
        if configured_org and configured_channel:
            return _safe_id(configured_org), _safe_id(configured_channel)
        with self.sessions() as db:
            cached = db.get(SystemSetting, "buffer:account")
        if cached and cached.value.get("organization_id") and cached.value.get("channel_id"):
            return (
                _safe_id(cached.value["organization_id"]),
                _safe_id(cached.value["channel_id"]),
            )
        organization_id = _safe_id(configured_org) if configured_org else None
        if not organization_id:
            body = self.http.data(
                self.http.request(
                    "POST",
                    self.http.endpoints.graphql,
                    json={"query": ACCOUNT_QUERY},
                )
            )
            account = (body.get("data") or {}).get("account") or {}
            organizations = account.get("organizations") or []
            if not organizations:
                raise UploadError(
                    "Buffer did not return an organization; check the API key scopes"
                )
            organization_id = _safe_id(organizations[0]["id"])
        if not configured_channel:
            body = self.http.data(
                self.http.request(
                    "POST",
                    self.http.endpoints.graphql,
                    json={
                        "query": _CHANNELS_QUERY(organization_id),
                    },
                )
            )
            channels = (body.get("data") or {}).get("channels") or []
            tiktok = [c for c in channels if c.get("service") == "tiktok"]
            if len(tiktok) != 1:
                raise UploadError(
                    "Buffer returned no single TikTok channel; set BUFFER_CHANNEL_ID"
                )
            configured_channel = _safe_id(tiktok[0]["id"])
        with self.sessions.begin() as db:
            state = db.get(SystemSetting, "buffer:account")
            value = {"organization_id": organization_id, "channel_id": configured_channel}
            if state:
                state.value = value
            else:
                db.add(SystemSetting(key="buffer:account", value=value))
        return organization_id, configured_channel

    def account_id_for(self, channel_id):
        """Get-or-create the durable Buffer channel record for publications."""
        with self.sessions.begin() as db:
            account = db.scalar(
                select(SocialAccount).where(
                    SocialAccount.platform == "buffer",
                    SocialAccount.external_id == channel_id,
                )
            )
            if account is None:
                account = SocialAccount(
                    platform="buffer",
                    external_id=channel_id,
                    handle=self.settings.tiktok_handle,
                    secret_reference=f"buffer:api:{channel_id}",
                    scopes=["buffer.publish"],
                    approved_for_publication=True,
                )
                db.add(account)
                db.flush()
            return account.id

    def upload_asset(self):
        with self.asset.open("rb") as media:
            body = media.read()
        metadata = ",".join(
            f"{key} {base64.b64encode(value.encode()).decode()}"
            for key, value in (
                ("filename", "technoinno.mp4"),
                ("organizationId", self.organization_id),
            )
        )
        response = self.http.request(
            "POST",
            self.http.endpoints.uploads,
            data=body,
            headers={
                "Tus-Resumable": "1.0.0",
                "Content-Type": "application/offset+octet-stream",
                "Content-Length": str(len(body)),
                "Upload-Length": str(len(body)),
                "Upload-Metadata": metadata,
            },
        )
        asset = self.http.asset(response)
        if asset.get("status") != "ready":
            raise UploadError(
                "Buffer has not finished storing the asset; reconcile saved state"
            )
        return asset["id"]

    def create_post(self, asset_id, due_at):
        query = CREATE_POST_MUTATION_TEMPLATE.format(
            text=_gql_string(self.caption),
            channel_id=_gql_string(self.channel_id),
            asset_id=_gql_string(asset_id),
            due_at=_gql_string(due_at),
        )
        try:
            response = self.http.request(
                "POST",
                self.http.endpoints.graphql,
                json={"query": query},
            )
        except UploadError:
            # A lost create response is ambiguous: the post may exist in Buffer.
            with self.sessions.begin() as db:
                state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                state.value = {**state.value, "create_attempted": True}
                pub = db.get(
                    Publication, state.value["publication_id"], with_for_update=True
                )
                pub.status, pub.last_error = (
                    "publication_verification_required",
                    "The Buffer create response was lost; owner attention required",
                )
            raise
        payload = self.http.data(response)
        inner = (payload.get("data") or {}).get("createPost") or {}
        if inner.get("message"):
            # A definitive Buffer refusal: the asset is reusable, a retry may create.
            raise UploadError(f"Buffer refused the post ({inner['message'][:120]})")
        post = inner.get("post") or {}
        buffer_id = post.get("id")
        if not isinstance(buffer_id, str) or not 1 <= len(buffer_id) <= 250:
            raise UploadError(
                "Buffer did not return a usable post ID; reconcile saved state"
            )
        return buffer_id

    def reconcile(self):
        if not getattr(self, "organization_id", None) or not getattr(self, "channel_id", None):
            self.organization_id, self.channel_id = self.resolve_targets()
        current = self.snapshot()
        if not current.get("buffer_id"):
            return current
        payload = self.http.data(
            self.http.request(
                "POST",
                self.http.endpoints.graphql,
                json={
                    "query": _POSTS_QUERY(self.organization_id, self.channel_id),
                },
            )
        )
        edges = ((payload.get("data") or {}).get("posts") or {}).get("edges") or []
        post = next(
            (
                edge.get("node")
                for edge in edges
                if edge.get("node", {}).get("id") == current["buffer_id"]
            ),
            None,
        )
        if post is None:
            raise UploadError("Buffer no longer tracks this post; owner attention required")
        remote_state = (post.get("status") or "").strip().lower()
        if remote_state in ("", "scheduled", "buffered", "sending"):
            # "sending" is Buffer's transient in-flight state; wait for a terminal one.
            return current
        if remote_state not in ("sent", "failed", "error"):
            raise UploadError("Unexpected Buffer post state; owner attention required")
        with self.sessions.begin() as db:
            state = db.get(SystemSetting, self.operation_key)
            state.value = {**state.value, "verified": {"buffer_status": remote_state}}
            pub = db.get(Publication, state.value["publication_id"])
            if remote_state in ("failed", "error"):
                pub.status, pub.last_error = (
                    "processing_failed",
                    "Buffer reported the post failed; owner attention required",
                )
            else:
                pub.status = "processed_public"
                pub.last_error = None
        return self.snapshot()

    def approved(self):
        if not self.settings.buffer_publishing_authorized:
            raise UploadError("Buffer publication is not authorized")
        with self.sessions() as db:
            job = db.get(ProductionJob, self.job_id)
            if (
                job.status == "cancelled"
                or job.payload.get("owner_discarded")
                or job.payload.get("never_publish")
            ):
                raise UploadError("The owner discarded this video; publication is prohibited")
            if self.native:
                video = db.get(Video, self.video_id)
                generation = db.get(VideoGeneration, video.generation_id)
                source_hash = generation.parameters.get("sha256")
                source = Path(generation.parameters.get("local_key") or "")
                if (
                    not source_hash
                    or not source.is_file()
                    or hashlib.sha256(source.read_bytes()).hexdigest() != source_hash
                ):
                    raise UploadError(
                        "Native publication must preserve the provider download"
                    )
                if hashlib.sha256(self.asset.read_bytes()).hexdigest() != video.sha256:
                    raise UploadError(
                        "The leveled master must match the reviewed production record"
                    )
            check = job_publication_eligible(db, job, self.video_id)
            if not check:
                raise UploadError("Approved quality is required before public publication")

    def publish(self):
        with self.sessions() as db:
            if db.get(Video, self.video_id) is None:
                raise UploadError("Unknown production video")
        self.approved()
        with buffer_lock(self.engine):
            plan = self.plan()
            self.organization_id, self.channel_id = self.resolve_targets()
            self.account_id = self.account_id_for(self.channel_id)
            with self.sessions.begin() as db:
                state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                if state:
                    if state.value["plan"] != plan:
                        raise UploadError(
                            "The prepared video or caption changed; no duplicate post"
                        )
                    pub = db.get(
                        Publication, state.value["publication_id"], with_for_update=True
                    )
                else:
                    video = db.get(Video, self.video_id)
                    pub = Publication(
                        video_id=video.id,
                        social_account_id=self.account_id,
                        status="prepared",
                    )
                    db.add(pub)
                    db.flush()
                    state = SystemSetting(
                        key=self.operation_key,
                        value={"plan": plan, "publication_id": pub.id},
                    )
                    db.add(state)
                buffer_id, asset_id = (
                    state.value.get("buffer_id"),
                    state.value.get("asset_id"),
                )
            if buffer_id:
                current = self.reconcile()
            else:
                if not asset_id:
                    asset_id = self.upload_asset()
                    with self.sessions.begin() as db:
                        state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                        state.value = {**state.value, "asset_id": asset_id}
                        pub = db.get(
                            Publication,
                            state.value["publication_id"],
                            with_for_update=True,
                        )
                        pub.status = "uploading"
                if state.value.get("create_attempted"):
                    raise UploadError(
                        "An earlier Buffer create is ambiguous; owner attention required"
                    )
                due_at = (utcnow() + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                buffer_id = self.create_post(asset_id, due_at)
                with self.sessions.begin() as db:
                    state = db.get(SystemSetting, self.operation_key, with_for_update=True)
                    state.value = {**state.value, "buffer_id": buffer_id}
                    pub = db.get(
                        Publication, state.value["publication_id"], with_for_update=True
                    )
                    pub.remote_id, pub.status = buffer_id, "buffered"
                current = self.reconcile()
        if current["status"] in {"buffered", "processing_failed"}:
            summary = {**current, "platform": "buffer"}
            return summary
        if current["status"] != "processed_public":
            raise UploadError("The Buffer post did not complete successfully")
        with self.sessions.begin() as db:
            publication = db.get(Publication, current["publication_id"])
            publication.published_at = publication.published_at or utcnow()
        return {**current, "platform": "buffer"}
