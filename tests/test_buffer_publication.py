import hashlib
import shutil
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from tsu.api import create_app
from tsu.buffer_publication import BufferHTTP
from tsu.config import Settings
from tsu.db import make_sessions
from tsu.jobs import create_job
from tsu.models import (
    Alert,
    Concept,
    ProductionJob,
    Prompt,
    Publication,
    QualityCheck,
    SystemSetting,
    Video,
    VideoGeneration,
)
from tsu.tiktok_upload import UploadError
from tsu.workflow import VERSION

PASSWORD = "unit-test-owner-password-over-32-characters"
ORIGIN = "https://studio.technoinno.live"

EN_TITLE = "This Golden Spiral Is Hypnotic"
EN_DESC = (
    "Gentle motion, golden textures, and a few seconds to unwind.\n\n"
    "AI-generated visuals created for TechnoInno."
)


def brief_json():
    text = {"title": EN_TITLE, "description": EN_DESC}
    return {
        "concept": "A slow golden spiral macro scene.",
        "title": EN_TITLE,
        "description": EN_DESC,
        "hashtags": ["#satisfying", "#viral", "#WaterRipples"],
        "prompts": [
            "A continuous fixed macro view of a golden spiral turning slowly in soft light.",
            "The same golden spiral scene continues with gentle motion and no cuts or transitions.",
        ],
        "localizations": {
            "en": text,
            "fr": text,
            "es": text,
            "it": text,
            "ru": text,
            "zh-CN": text,
        },
    }


def configured(**overrides):
    base = {
        "admin_token": PASSWORD,
        "public_origin": ORIGIN,
        "buffer_access_token": "buffer-api-key",
        "tiktok_handle": "@technoinno",
        "token_encryption_key": Fernet.generate_key().decode(),
    }
    return Settings(_env_file=None, **{**base, **overrides})


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeBufferHTTP:
    """Loopback-only simulation of the Buffer GraphQL and upload services."""

    data = staticmethod(BufferHTTP.data)
    asset = staticmethod(BufferHTTP.asset)

    def __init__(self, mode="success"):
        import requests as _requests

        self.session = _requests.Session()
        from tsu.buffer_publication import BufferEndpoints

        self.endpoints = BufferEndpoints(
            graphql="http://127.0.0.1/graphql",
            uploads="http://127.0.0.1/uploads",
        )
        self.mode = mode
        self.create_calls = 0
        self.uploads = []
        self.post_queries = 0

    def request(self, method, url, *, authenticated=True, **kwargs):
        body = kwargs.get("json") or {}
        query = body.get("query", "")
        if url.endswith("/uploads"):
            self.uploads.append(len(kwargs.get("data") or b""))
            return FakeResponse(201, {"id": "asset-1", "type": "video", "status": "ready"})
        if "account { organizations" in query:
            return FakeResponse(
                200, {"data": {"account": {"organizations": [{"id": "org-1"}]}}}
            )
        if "channels(input:" in query:
            return FakeResponse(
                200,
                {"data": {"channels": [{"id": "channel-1", "service": "tiktok"}]}},
            )
        if "CreatePost" in query:
            self.create_calls += 1
            if self.mode == "create_error" and self.create_calls == 1:
                return FakeResponse(
                    200, {"data": {"createPost": {"message": "Asset missing."}}}
                )
            if self.mode == "create_lost" and self.create_calls == 1:
                raise UploadError("Buffer connection interrupted; reconcile the saved state")
            return FakeResponse(
                200,
                {
                    "data": {
                        "createPost": {
                            "post": {
                                "id": "buf-1",
                                "status": "scheduled",
                                "dueAt": "2026-12-18T12:02:00.000Z",
                            }
                        }
                    }
                },
            )
        if "posts(first:" in query:
            self.post_queries += 1
            state = {
                "success": "scheduled" if self.post_queries < 2 else "sent",
                "failed": "failed",
                "create_error": "sent",
                "create_lost": "sent",
            }.get(self.mode, "sent")
            if self.mode == "sending":
                state = "sending" if self.post_queries < 2 else "sent"
            return FakeResponse(
                200,
                {"data": {"posts": {"edges": [{"node": {"id": "buf-1", "status": state}}]}}},
            )
        raise AssertionError(f"Unexpected simulated request {method} {url}")


def digest_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def seed_job(db, tmp_path, job_key="buffer-test-job", visibility="private"):
    concept = Concept(
        name="Synthetic Buffer fixture", category="test", fingerprint=job_key, brief=brief_json()
    )
    db.add(concept)
    db.flush()
    prompt = Prompt(concept_id=concept.id, version=1, text="Synthetic fixture, never publish")
    db.add(prompt)
    db.flush()
    job, _ = create_job(db, job_key, {"workflow_version": VERSION, "visibility": visibility})
    job.concept_id = concept.id
    db.flush()
    job_dir = tmp_path / "jobs" / job.id
    job_dir.mkdir(parents=True, exist_ok=True)
    target = job_dir / "approved.mp4"
    shutil.copyfile(Path(".runtime/youtube-synthetic-test.mp4"), target)
    digest = digest_of(target)
    generation = VideoGeneration(
        concept_id=concept.id,
        prompt_id=prompt.id,
        job_id=job.id,
        attempt=1,
        clip_index=0,
        provider="synthetic",
        model="synthetic",
        parameters={},
        status="completed",
    )
    db.add(generation)
    db.flush()
    video = Video(
        concept_id=concept.id,
        generation_id=generation.id,
        original_key=str(target),
        final_key=str(target),
        sha256=digest,
        status="generated",
    )
    db.add(video)
    db.flush()
    db.add(
        QualityCheck(
            video_id=video.id,
            score=90,
            technical_pass=True,
            approved=True,
            details={"fixture": True},
        )
    )
    return job, video


def build_service(pg_sessions, postgres_engine, tmp_path, settings, mode="success",
                  visibility="private"):
    from tsu.buffer_publication import BufferPost

    with pg_sessions.begin() as db:
        job, video = seed_job(db, tmp_path, visibility=visibility)
        db.add(
            SystemSetting(
                key="buffer:account",
                value={"organization_id": "org-1", "channel_id": "channel-1"},
            )
        )
    http = FakeBufferHTTP(mode=mode)
    service = BufferPost(
        settings,
        postgres_engine,
        job.id,
        {"video_id": video.id, "sha256": digest_of(video.final_key)},
        http=http,
    )
    return service, job, http


def test_buffer_gates():
    gates = configured().gates()
    assert gates["buffer_oauth_configured"] is True
    assert gates["buffer_publishing_available"] is False
    assert configured(buffer_access_token="").gates()["buffer_oauth_configured"] is False
    assert configured(buffer_publishing_authorized=True).gates()[
        "buffer_publishing_available"
    ] is True


def test_buffer_status_endpoint(local_engine):
    app = create_app(configured(buffer_publishing_authorized=True), local_engine)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/buffer/status").status_code == 401
        client.headers["Authorization"] = "Bearer " + PASSWORD
        body = client.get("/api/buffer/status").json()
        assert body["configured"] is True
        assert body["publishing_available"] is True


@pytest.mark.postgres
def test_full_buffer_publication_then_sent(pg_sessions, postgres_engine, tmp_path):
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    service, job, http = build_service(pg_sessions, postgres_engine, tmp_path, settings)
    result = service.publish()
    assert result["status"] == "buffered"
    assert result["buffer_id"] == "buf-1"
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(select(Publication))
        assert publication.status == "buffered"
        assert publication.published_at is None
    completed = service.publish()
    assert completed["status"] == "processed_public"
    assert completed["platform"] == "buffer"
    assert completed["verified"]["buffer_status"] == "sent"
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(select(Publication))
        assert publication.status == "processed_public"
        assert publication.published_at is not None
        state = db.get(SystemSetting, "buffer:job:" + job.id)
        assert state.value["verified"]["buffer_status"] == "sent"
        assert http.uploads and http.uploads[0] > 0


@pytest.mark.postgres
def test_reconcile_during_sending_waits_for_the_terminal_state(
    pg_sessions, postgres_engine, tmp_path
):
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    service, job, http = build_service(pg_sessions, postgres_engine, tmp_path, settings)
    assert service.publish()["status"] == "buffered"
    http.mode = "sending"
    http.post_queries = 0
    assert service.reconcile()["status"] == "buffered"
    completed = service.reconcile()
    assert completed["status"] == "processed_public"
    assert completed["verified"]["buffer_status"] == "sent"


@pytest.mark.postgres
def test_buffer_publication_works_while_workflow_lock_is_held(
    pg_sessions, postgres_engine, tmp_path
):
    # Regression: the workflow lock (865190044) is held for the whole run(), so the
    # Buffer publication must use its own advisory lock ID, not share it.
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    service, job, http = build_service(pg_sessions, postgres_engine, tmp_path, settings)
    with postgres_engine.connect() as workflow:
        workflow.execute(text("SELECT pg_advisory_lock(865190044)"))
        try:
            result = service.publish()
        finally:
            workflow.execute(text("SELECT pg_advisory_unlock(865190044)"))
    assert result["status"] == "buffered"
    assert result["buffer_id"] == "buf-1"


@pytest.mark.postgres
def test_second_buffer_publication_stays_refused_while_active(
    pg_sessions, postgres_engine, tmp_path
):
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    service, job, http = build_service(pg_sessions, postgres_engine, tmp_path, settings)
    with postgres_engine.connect() as holder:
        holder.execute(text("SELECT pg_advisory_lock(865190045)"))
        try:
            with pytest.raises(UploadError, match="already active"):
                service.publish()
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(865190045)"))
    with make_sessions(postgres_engine)() as db:
        assert db.scalar(select(Publication)) is None


@pytest.mark.postgres
def test_buffer_failure_is_recorded_for_owner(pg_sessions, postgres_engine, tmp_path):
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    service, job, http = build_service(
        pg_sessions, postgres_engine, tmp_path, settings, mode="failed"
    )
    result = service.publish()
    assert result["status"] == "processing_failed"
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(select(Publication))
        assert publication.status == "processing_failed"
        assert "owner attention" in publication.last_error


@pytest.mark.postgres
def test_create_error_keeps_asset_and_allows_retry(pg_sessions, postgres_engine, tmp_path):
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    service, job, http = build_service(
        pg_sessions, postgres_engine, tmp_path, settings, mode="create_error"
    )
    with pytest.raises(UploadError, match="Buffer refused the post"):
        service.publish()
    assert service.snapshot()["status"] in {"prepared", "uploading"}
    completed = service.publish()
    assert completed["status"] == "processed_public"
    assert http.create_calls == 2
    assert len(http.uploads) == 1


@pytest.mark.postgres
def test_lost_create_response_requires_owner_attention(pg_sessions, postgres_engine, tmp_path):
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    service, job, http = build_service(
        pg_sessions, postgres_engine, tmp_path, settings, mode="create_lost"
    )
    with pytest.raises(UploadError, match="connection interrupted"):
        service.publish()
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(select(Publication))
        assert publication.status == "publication_verification_required"
        state = db.get(SystemSetting, "buffer:job:" + job.id)
        assert state.value.get("create_attempted") is True
    with pytest.raises(UploadError, match="ambiguous"):
        service.publish()


@pytest.mark.postgres
def test_changed_caption_refuses_duplicate_post(pg_sessions, postgres_engine, tmp_path):
    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    with pg_sessions.begin() as db:
        job, video = seed_job(db, tmp_path)
        db.add(
            SystemSetting(
                key="buffer:job:" + job.id,
                value={
                    "plan": {
                        "asset_sha256": "0" * 64,
                        "caption": "Saved caption.",
                    },
                    "publication_id": "00000000-0000-0000-0000-000000000000",
                },
            )
        )
    from tsu.buffer_publication import BufferPost

    http = FakeBufferHTTP(mode="success")
    service = BufferPost(
        settings,
        postgres_engine,
        job.id,
        {"video_id": video.id, "sha256": digest_of(video.final_key)},
        http=http,
    )
    service.caption = "A different caption."
    with pytest.raises(UploadError, match="no duplicate post"):
        service.publish()


def test_workflow_routes_public_to_buffer(local_engine, tmp_path):
    from tsu.workflow import ProductionWorkflow

    settings = configured(
        buffer_publishing_authorized=False,
        tiktok_publishing_authorized=False,
        data_root=tmp_path,
    )
    with make_sessions(local_engine).begin() as db:
        job, video = seed_job(db, tmp_path, visibility="public")
    workflow = ProductionWorkflow(settings, local_engine)
    result = workflow.publish_tiktok(job.id, {"video_id": video.id, "sha256": "x"})
    assert result is None
    with make_sessions(local_engine)() as db:
        job = db.get(ProductionJob, job.id)
        assert "Buffer publishing is not authorized" in job.payload["buffer_publication_error"]
        alert = db.scalar(select(Alert).where(Alert.kind == "buffer_owner_attention"))
        assert alert is not None
        assert "tiktok_publication_error" not in job.payload


@pytest.mark.postgres
def test_workflow_records_buffer_publication_result(pg_sessions, postgres_engine, tmp_path):
    from tsu.buffer_publication import BufferPost
    from tsu.workflow import ProductionWorkflow

    settings = configured(buffer_publishing_authorized=True, data_root=tmp_path)
    shared = {}

    class Factory:
        def __call__(self, job_id, result):
            if "http" not in shared:
                shared["http"] = FakeBufferHTTP(mode="success")
            return BufferPost(
                settings,
                postgres_engine,
                job_id,
                result,
                http=shared["http"],
            )

    with pg_sessions.begin() as db:
        job, video = seed_job(db, tmp_path, visibility="public")
    workflow = ProductionWorkflow(settings, postgres_engine, buffer_factory=Factory())
    published = workflow.publish_tiktok(
        job.id, {"video_id": video.id, "sha256": digest_of(video.final_key)}
    )
    assert published["status"] == "buffered"
    assert published["platform"] == "buffer"
    assert published["buffer_id"] == "buf-1"
