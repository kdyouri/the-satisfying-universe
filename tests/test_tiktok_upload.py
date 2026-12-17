import hashlib
import json
import shutil
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from tsu.api import create_app
from tsu.config import Settings
from tsu.db import make_sessions
from tsu.jobs import create_job
from tsu.models import (
    Concept,
    OAuthCredential,
    ProductionJob,
    Prompt,
    Publication,
    QualityCheck,
    SocialAccount,
    SystemSetting,
    Video,
    VideoGeneration,
)
from tsu.tiktok_job import TikTokJob, tiktok_caption, weighted_truncate
from tsu.tiktok_upload import (
    TikTokDirectPost,
    TikTokEndpoints,
    TikTokHTTP,
    UploadError,
    chunk_split,
    weighted_length,
)
from tsu.workflow import VERSION

PASSWORD = "unit-test-owner-password-over-32-characters"
HANDLE = "@technoinno"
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
    return Settings(
        _env_file=None,
        admin_token=PASSWORD,
        public_origin=ORIGIN,
        tiktok_client_key="fake-key",
        tiktok_client_secret="fake-secret",
        tiktok_handle=HANDLE,
        token_encryption_key=Fernet.generate_key().decode(),
        **overrides,
    )


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class FakeTikTokHTTP(TikTokHTTP):
    """Loopback-only simulation of the Content Posting API sequence."""

    def __init__(self, mode="success", chunk_size=262144):
        super().__init__(
            TikTokEndpoints(
                init="http://127.0.0.1/v2/post/publish/video/init/",
                status="http://127.0.0.1/v2/post/publish/status/fetch/",
                token="http://127.0.0.1/v2/oauth/token/",
                creator_info="http://127.0.0.1/v2/post/publish/creator_info/query/",
                inbox_init="http://127.0.0.1/v2/post/publish/inbox/video/init/",
            ),
            timeout=(1, 1),
            chunk_size=chunk_size,
        )
        self.mode = mode
        self.init_calls = 0
        self.inbox_calls = 0
        self.init_body = None
        self.chunks = []
        self.status_calls = 0
        self.refresh_calls = 0

    def request(self, method, url, *, authenticated=True, **kwargs):
        if url.endswith("/creator_info/query/"):
            return FakeResponse(
                200,
                {
                    "data": {
                        "creator_username": "technoinno",
                        "creator_nickname": "TechnoInno",
                        "max_video_post_duration_sec": 600,
                    },
                    "error": {"code": "ok", "message": ""},
                },
            )
        if url.endswith("/oauth/token/"):
            self.refresh_calls += 1
            return FakeResponse(
                200,
                {
                    "access_token": "fresh-access",
                    "expires_in": 7200,
                    "open_id": "open-id-123",
                    "scope": "user.info.basic,video.publish",
                    "token_type": "Bearer",
                    "refresh_token": "rotated-refresh",
                },
            )
        if url.endswith("/inbox/video/init/"):
            self.inbox_calls += 1
            return FakeResponse(
                200,
                {
                    "data": {
                        "publish_id": "v_pub_inbox-01",
                        "upload_url": "http://127.0.0.1/video/?upload_id=9&upload_token=x",
                    },
                    "error": {"code": "ok", "message": ""},
                },
            )
        if url.endswith("/video/init/"):
            self.init_calls += 1
            self.init_body = kwargs.get("json")
            if self.mode == "init_error":
                return FakeResponse(200, {"error": {"code": "rate_limit_exceeded"}})
            if self.mode == "init_refused" and self.init_calls == 1:
                return FakeResponse(
                    403,
                    {"error": {"code": "unaudited_client_can_only_post_to_private_accounts"}},
                )
            return FakeResponse(
                200,
                {
                    "data": {
                        "publish_id": "v_pub_sim-0001",
                        "upload_url": "http://127.0.0.1/video/?upload_id=7&upload_token=x",
                    },
                    "error": {"code": "ok", "message": ""},
                },
            )
        if method == "PUT":
            self.chunks.append((kwargs["headers"]["Content-Range"], kwargs["data"]))
            return FakeResponse(200, {"data": {}, "error": {"code": "ok", "message": ""}})
        if url.endswith("/status/fetch/"):
            self.status_calls += 1
            state = {
                "success": "PUBLISHED",
                "processing": "PROCESSING_UPLOAD" if self.status_calls == 1 else "PUBLISHED",
                "failed": "FAILED",
                "missing": "PUBLISH_TASK_NOT_FOUND",
                "draft": "SEND_TO_INBOX",
                "complete": "PUBLISH_COMPLETE",
            }.get(self.mode, "PUBLISHED")
            body = {"data": {"status": state}, "error": {"code": "ok", "message": ""}}
            if state == "PUBLISHED":
                body["data"]["publically_available_post_id"] = "7300000000000000001"
            return FakeResponse(200, body)
        raise AssertionError(f"Unexpected simulated request {method} {url}")


def job_service(settings, engine, job, video, http=None, draft=False, privacy_level=None):
    return TikTokJob(
        settings,
        engine,
        job.id,
        {"video_id": video.id, "sha256": video.sha256},
        http=http,
        draft=draft,
        privacy_level=privacy_level,
    )


def asset_bytes(tmp_path):
    target = tmp_path / "asset.mp4"
    shutil.copyfile(Path(".runtime/youtube-synthetic-test.mp4"), target)
    return target, hashlib.sha256(target.read_bytes()).hexdigest()


def seed_job(db, tmp_path, job_key="tiktok-test-job", visibility="private"):
    concept = Concept(
        name="Synthetic TikTok fixture", category="test", fingerprint=job_key, brief=brief_json()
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
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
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
    return job, video, digest


def seed_tiktok_account(db, cipher, approved=False):
    account = SocialAccount(
        platform="tiktok",
        external_id="open-id-123",
        handle="technoinno",
        secret_reference="oauth:tiktok:open-id-123",
        scopes=["video.publish"],
        approved_for_publication=approved,
    )
    db.add(account)
    db.flush()
    db.add(
        OAuthCredential(
            account_id=account.id,
            credentials_encrypted=cipher.encrypt(
                json.dumps(
                    {
                        "access_token": "expired-access",
                        "refresh_token": "fake-refresh",
                        "open_id": "open-id-123",
                        "expires_in": 0,
                        "obtained_at": "2026-01-01T00:00:00+00:00",
                        "client_key": "fake-key",
                        "display_name": "TechnoInno",
                        "avatar_url": "https://p19-common-sign.tiktokcdn.com/a.jpg",
                    }
                ).encode()
            ).decode(),
        )
    )
    return account


def test_weighted_length_and_truncation():
    assert weighted_length("abc") == 3
    assert weighted_length("中文") == 4
    assert weighted_length("") == 0
    assert weighted_length(weighted_truncate("a" * 3000, 100)) == 100


def test_caption_builder_excludes_forbidden_hashtags():
    caption = tiktok_caption(brief_json()["localizations"], brief_json()["hashtags"])
    assert EN_TITLE in caption
    assert "TechnoInno" in caption
    assert "#WaterRipples" in caption
    assert "#viral" not in caption
    assert caption.count("#Satisfying") == 1
    assert weighted_length(caption) <= 2200


def test_caption_builder_truncates_overlong_descriptions():
    localizations = {"en": {"title": EN_TITLE, "description": "Généreuse " * 400 + "TechnoInno."}}
    caption = tiktok_caption(localizations, [])
    assert weighted_length(caption) <= 2200


def test_plan_rejects_missing_asset_and_bad_caption(tmp_path):
    settings = configured()
    publisher = TikTokDirectPost(settings, object(), tmp_path / "missing.mp4", "Caption")
    with pytest.raises(UploadError, match="missing or exceeds"):
        publisher.plan()
    asset, _ = asset_bytes(tmp_path)
    with pytest.raises(UploadError, match="exceeds the platform limit"):
        TikTokDirectPost(settings, object(), asset, "x" * 3000).plan()
    with pytest.raises(UploadError, match="empty or exceeds"):
        TikTokDirectPost(settings, object(), asset, "").plan()


def test_chunk_split_follows_tiktok_rules():
    # A video under 5 MiB is sent whole.
    assert chunk_split(500_000) == (500_000, 1)
    # 5-64 MiB: one chunk sized to the video.
    assert chunk_split(30 * 1024 * 1024) == (30 * 1024 * 1024, 1)
    # Above 64 MiB: full 64 MiB chunks; the floor leaves the remainder to the final chunk.
    assert chunk_split(70 * 1024 * 1024) == (64 * 1024 * 1024, 1)
    assert chunk_split(200 * 1024 * 1024) == (64 * 1024 * 1024, 3)


def test_plan_builds_chunked_source_info(tmp_path):
    settings = configured()
    asset, digest = asset_bytes(tmp_path)
    http = FakeTikTokHTTP(chunk_size=262144)
    publisher = TikTokDirectPost(settings, object(), asset, "A calming golden spiral.", http)
    plan = publisher.plan()
    assert plan["asset_sha256"] == digest
    assert plan["chunk_size"] == plan["bytes"]
    assert plan["total_chunk_count"] == 1
    assert plan["post_info"]["privacy_level"] == "SELF_ONLY"
    assert plan["post_info"]["is_aigc"] is True
    assert plan["caption"] == "A calming golden spiral."
    assert plan["mode"] == "direct"


def test_plan_draft_mode_omits_caption_and_uses_inbox(tmp_path):
    settings = configured()
    asset, _ = asset_bytes(tmp_path)
    http = FakeTikTokHTTP()
    publisher = TikTokDirectPost(settings, object(), asset, "", http, draft=True)
    plan = publisher.plan()
    assert plan["mode"] == "inbox"
    assert plan["post_info"] is None
    assert plan["caption"] == ""


def test_tiktok_job_requires_connected_account(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path)
    service = job_service(settings, local_engine, job, video)
    with pytest.raises(UploadError, match="Connect the expected TikTok account"):
        service.approved()
    service.close()


def test_tiktok_job_requires_authorized_setting(local_engine, tmp_path):
    settings = configured(data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path)
        seed_tiktok_account(db, Fernet(settings.token_encryption_key.get_secret_value().encode()))
    service = job_service(settings, local_engine, job, video)
    with pytest.raises(UploadError, match="not authorized"):
        service.approved()
    service.close()


def test_tiktok_job_requires_approved_quality(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path)
        db.scalar(select(QualityCheck)).approved = False
        seed_tiktok_account(db, Fernet(settings.token_encryption_key.get_secret_value().encode()))
    service = job_service(settings, local_engine, job, video)
    with pytest.raises(UploadError, match="Approved quality"):
        service.approved()
    service.close()


def test_tiktok_job_pins_saved_caption_and_privacy(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path)
        db.add(
            SystemSetting(
                key="tiktok:job:" + job.id,
                value={"plan": {"caption": "Pinned caption.", "privacy_level": "SELF_ONLY"}},
            )
        )
    service = job_service(settings, local_engine, job, video)
    assert service.caption == "Pinned caption."
    assert service.privacy_level == "SELF_ONLY"
    assert service.draft is False
    service.close()


def test_tiktok_job_pins_saved_inbox_mode(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path)
        db.add(
            SystemSetting(
                key="tiktok:job:" + job.id,
                value={
                    "plan": {
                        "mode": "inbox",
                        "caption": "",
                        "privacy_level": "SELF_ONLY",
                        "asset_sha256": "0" * 64,
                        "bytes": 1,
                        "duration_seconds": 15.0,
                        "chunk_size": 1,
                        "total_chunk_count": 1,
                        "post_info": None,
                    }
                },
            )
        )
    service = job_service(settings, local_engine, job, video)
    assert service.draft is True
    service.close()


def test_public_job_targets_public_privacy(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path, job_key="public-job", visibility="public")
    service = job_service(settings, local_engine, job, video)
    assert service.privacy_level == "PUBLIC_TO_EVERYONE"
    service.close()


def test_api_job_view_and_sqlite_post_guard(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path)
        seed_tiktok_account(db, Fernet(settings.token_encryption_key.get_secret_value().encode()))
    app = create_app(settings, local_engine)
    with TestClient(app, base_url=ORIGIN) as client:
        client.headers["Authorization"] = "Bearer " + PASSWORD
        view = client.get(f"/api/tiktok/jobs/{job.id}")
        assert view.status_code == 200
        body = view.json()
        assert EN_TITLE in body["caption"]
        assert body["privacy_level"] == "SELF_ONLY"
        assert body["mode"] == "direct"
        assert body["status"] == "not_uploaded"
        blocked = client.post(f"/api/tiktok/jobs/{job.id}", json={"confirm_tiktok_post": True})
        assert blocked.status_code == 409
        assert (
            client.post(
                f"/api/tiktok/jobs/{job.id}",
                json={"confirm_tiktok_post": True, "mode": "inbox"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/api/tiktok/jobs/{job.id}", json={"confirm_tiktok_post": True, "mode": "weird"}
            ).status_code
            == 422
        )
        assert client.post(f"/api/tiktok/jobs/{job.id}", json={}).status_code == 422
        assert client.get("/api/tiktok/jobs/unknown-job").status_code == 404


def test_workflow_tiktok_dispatch_disabled_by_default(local_engine, tmp_path):
    settings = configured(data_root=tmp_path)
    from tsu.workflow import ProductionWorkflow

    workflow = ProductionWorkflow(settings, local_engine)
    with make_sessions(local_engine).begin() as db:
        job, video, digest = seed_job(db, tmp_path)
    result = workflow.publish_tiktok(job.id, {"video_id": video.id, "sha256": digest})
    assert result is None
    with make_sessions(local_engine)() as db:
        assert "tiktok_publication_error" not in db.get(ProductionJob, job.id).payload


def test_workflow_tiktok_failure_records_alert_without_failing_job(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    from tsu.models import Alert
    from tsu.workflow import ProductionWorkflow

    workflow = ProductionWorkflow(settings, local_engine)
    with make_sessions(local_engine).begin() as db:
        job, video, digest = seed_job(db, tmp_path)
    result = workflow.publish_tiktok(
        job.id, {"video_id": video.id, "sha256": digest}, quality_pass=True
    )
    assert result is None
    with make_sessions(local_engine)() as db:
        job = db.get(ProductionJob, job.id)
        assert "Connect the expected TikTok account" in job.payload["tiktok_publication_error"]
        alert = db.scalar(select(Alert).where(Alert.kind == "tiktok_owner_attention"))
        assert alert is not None
        assert job.status != "cancelled"


def test_token_data_parses_flat_tiktok_token_response():
    ok = FakeResponse(
        200,
        {
            "access_token": "new-access",
            "expires_in": 7200,
            "refresh_token": "maybe-rotated",
            "scope": "user.info.basic,video.publish",
        },
    )
    assert TikTokHTTP.token_data(ok)["access_token"] == "new-access"
    refused = FakeResponse(200, {"error": "invalid_grant", "error_description": "stale token"})
    with pytest.raises(UploadError, match="invalid_grant"):
        TikTokHTTP.token_data(refused)
    missing = FakeResponse(200, {"error": {"code": "ok"}, "message": "unexpected"})
    with pytest.raises(UploadError, match="did not return an access token"):
        TikTokHTTP.token_data(missing)
    broken = FakeResponse(500, {})
    with pytest.raises(UploadError, match="TikTok HTTP 500"):
        TikTokHTTP.token_data(broken)


def test_tiktok_confirmation_page_renders_for_owner(local_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    with make_sessions(local_engine).begin() as db:
        job, video, _ = seed_job(db, tmp_path)
        seed_tiktok_account(db, Fernet(settings.token_encryption_key.get_secret_value().encode()))
    app = create_app(settings, local_engine)
    with TestClient(app, base_url=ORIGIN) as client:
        client.headers["Authorization"] = "Bearer " + PASSWORD
        page = client.get(f"/tiktok/post/{job.id}")
        assert page.status_code == 200
        assert EN_TITLE in page.text
        assert "Publier sur TikTok" in page.text
        assert 'value="SELF_ONLY"' in page.text
        assert "tiktokcdn.com" in page.text
        assert 'name="csrf"' in page.text
        assert client.get("/tiktok/post/unknown-job").status_code == 404
        redirect = client.post(
            f"/tiktok/post/{job.id}",
            data={"mode": "direct", "privacy": "SELF_ONLY", "allow_comment": "on"},
            follow_redirects=False,
        )
        assert redirect.status_code == 303
        assert "error=" in redirect.headers["location"]
        follow = client.get(f"/tiktok/post/{job.id}", params={"error": "sqlite guard"})
        assert follow.status_code == 200
        assert "Échec" in follow.text


@pytest.mark.postgres
def test_self_only_choice_is_allowed_for_public_target_jobs(
    pg_sessions, postgres_engine, tmp_path
):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    _, _, factory = build_pg_fixture(
        pg_sessions, postgres_engine, tmp_path, settings, visibility="public"
    )
    service = factory()
    # The confirmation screen applies the owner's SELF_ONLY choice before planning.
    service.privacy_level = "SELF_ONLY"
    result = service.publish()
    service.close()
    assert result["status"] == "processed_private"
    assert result["privacy_level"] == "SELF_ONLY"


@pytest.mark.postgres
def test_confirmation_page_publishes_with_owner_choices(pg_sessions, postgres_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    cipher = Fernet(settings.token_encryption_key.get_secret_value().encode())
    with pg_sessions.begin() as db:
        job, video, _ = seed_job(db, tmp_path)
        seed_tiktok_account(db, cipher)
    captured = {}

    def factory(job_id, video, mode="direct", privacy_level=None, interaction=None):
        http = FakeTikTokHTTP(mode="success")
        captured.setdefault("http", http)
        return TikTokJob(
            settings,
            postgres_engine,
            job_id,
            {"video_id": video.id, "sha256": video.sha256},
            http=http,
            draft=mode == "inbox",
            privacy_level=privacy_level,
            interaction=interaction,
        )

    app = create_app(settings, postgres_engine, tiktok_job_factory=factory)
    with TestClient(app, base_url=ORIGIN) as client:
        client.headers["Authorization"] = "Bearer " + PASSWORD
        response = client.post(
            f"/tiktok/post/{job.id}",
            data={
                "mode": "direct",
                "privacy": "SELF_ONLY",
                "allow_comment": "on",
                "allow_duet": "on",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"].endswith("?posted=1")
        follow = client.get(f"/tiktok/post/{job.id}")
        assert follow.status_code == 200
        assert "Publié en privé sur TikTok" in follow.text
    post_info = captured["http"].init_body["post_info"]
    assert post_info["privacy_level"] == "SELF_ONLY"
    assert post_info["disable_comment"] is False
    assert post_info["disable_duet"] is False
    assert post_info["disable_stitch"] is True
    assert post_info["brand_content_toggle"] is False
    assert post_info["is_aigc"] is True


def build_pg_fixture(
    pg_sessions, postgres_engine, tmp_path, settings, mode="success", draft=False,
    visibility="private",
):
    cipher = Fernet(settings.token_encryption_key.get_secret_value().encode())
    with pg_sessions.begin() as db:
        job, video, digest = seed_job(db, tmp_path, visibility=visibility)
        seed_tiktok_account(db, cipher)
    http = FakeTikTokHTTP(mode=mode)

    def factory():
        return TikTokJob(
            settings,
            postgres_engine,
            job.id,
            {"video_id": video.id, "sha256": digest},
            http=http,
            draft=draft,
        )

    return job, video, factory


@pytest.mark.postgres
def test_full_direct_post_success_and_idempotent_reconcile(
    pg_sessions, postgres_engine, tmp_path
):
    settings = configured(
        tiktok_publishing_authorized=True,
        data_root=tmp_path,
        tiktok_long_lived_grant_confirmed=True,
    )
    job, _, factory = build_pg_fixture(pg_sessions, postgres_engine, tmp_path, settings)
    service = factory()
    result = service.publish()
    service.close()
    assert result["status"] == "processed_private"
    assert result["publish_id"] == "v_pub_sim-0001"
    assert result["post_id"] == "7300000000000000001"
    assert result["url"] == "https://www.tiktok.com/@technoinno/video/7300000000000000001"
    assert result["verified"]["creator"]["username"] == "technoinno"
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(
            select(Publication).where(Publication.video_id == _video_id(db, job.id))
        )
        assert publication.status == "processed_private"
        assert publication.published_at is None
        state = db.get(SystemSetting, "tiktok:job:" + job.id)
        assert state.value["post_id"] == "7300000000000000001"
    # A retry reconciles the same post instead of creating a second upload.
    again = factory()
    second = again.publish()
    again.close()
    assert second["status"] == "processed_private"
    assert second["publication_id"] == result["publication_id"]


def _video_id(db, job_id):
    generation = db.scalar(select(VideoGeneration).where(VideoGeneration.job_id == job_id))
    return db.scalar(select(Video.id).where(Video.generation_id == generation.id))


@pytest.mark.postgres
def test_changed_saved_plan_refuses_duplicate_post(pg_sessions, postgres_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    job, video, factory = build_pg_fixture(pg_sessions, postgres_engine, tmp_path, settings)
    with pg_sessions.begin() as db:
        publication = Publication(
            video_id=video.id,
            social_account_id=db.scalar(select(SocialAccount.id)),
            status="prepared",
        )
        db.add(publication)
        db.flush()
        db.add(
            SystemSetting(
                key="tiktok:job:" + job.id,
                value={
                    "plan": {
                        "caption": "Saved caption.",
                        "privacy_level": "SELF_ONLY",
                        "asset_sha256": "0" * 64,
                        "bytes": 1000,
                        "duration_seconds": 15.0,
                        "chunk_size": 1000,
                        "total_chunk_count": 1,
                        "post_info": {"title": "Saved caption."},
                    },
                    "publication_id": publication.id,
                },
            )
        )
    service = factory()
    # Drift after construction must never reach TikTok; the saved intent governs.
    service.caption = "A different caption."
    with pytest.raises(UploadError, match="no duplicate post"):
        service.publish()
    service.close()


@pytest.mark.postgres
def test_incomplete_saved_state_requires_owner_attention(
    pg_sessions, postgres_engine, tmp_path
):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    job, _, factory = build_pg_fixture(pg_sessions, postgres_engine, tmp_path, settings)
    with pg_sessions.begin() as db:
        db.add(
            SystemSetting(
                key="tiktok:job:" + job.id,
                value={"plan": {"caption": "Saved caption.", "privacy_level": "SELF_ONLY"}},
            )
        )
    service = factory()
    with pytest.raises(UploadError, match="incomplete"):
        service.publish()
    service.close()


@pytest.mark.postgres
def test_full_inbox_draft_flow(pg_sessions, postgres_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    _, _, factory = build_pg_fixture(
        pg_sessions, postgres_engine, tmp_path, settings, mode="draft", draft=True
    )
    service = factory()
    result = service.publish()
    service.close()
    assert result["status"] == "sent_to_inbox"
    assert result["mode"] == "inbox"
    assert result["publish_id"] == "v_pub_inbox-01"
    assert "caption_weighted_length" not in result
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(select(Publication))
        assert publication.status == "sent_to_inbox"
        assert publication.url is None
        assert publication.published_at is None
        assert publication.upload_session_reference is None
        state = db.get(SystemSetting, "tiktok:job:" + _job_id(db, publication.video_id))
        assert state.value["verified"]["tiktok_status"] == "SEND_TO_INBOX"


def _job_id(db, video_id):
    generation_id = db.scalar(select(Video.generation_id).where(Video.id == video_id))
    return db.scalar(select(VideoGeneration.job_id).where(VideoGeneration.id == generation_id))


@pytest.mark.postgres
def test_publish_complete_without_public_post_id_is_terminal(
    pg_sessions, postgres_engine, tmp_path
):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    _, _, factory = build_pg_fixture(
        pg_sessions, postgres_engine, tmp_path, settings, mode="complete"
    )
    service = factory()
    result = service.publish()
    service.close()
    assert result["status"] == "processed_private"
    assert result["post_id"] is None
    assert result["url"] is None
    assert result["verified"]["tiktok_status"] == "PUBLISH_COMPLETE"


@pytest.mark.postgres
def test_processing_state_then_published(pg_sessions, postgres_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    _, _, factory = build_pg_fixture(
        pg_sessions, postgres_engine, tmp_path, settings, mode="processing"
    )
    service = factory()
    pending = service.publish()
    assert pending["status"] == "processing_private"
    service.close()
    again = factory()
    completed = again.publish()
    again.close()
    assert completed["status"] == "processed_private"
    assert completed["url"].endswith("/video/7300000000000000001")


@pytest.mark.postgres
def test_tiktok_failure_is_recorded_for_owner(pg_sessions, postgres_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    _, _, factory = build_pg_fixture(
        pg_sessions, postgres_engine, tmp_path, settings, mode="failed"
    )
    service = factory()
    with pytest.raises(UploadError, match="did not complete successfully"):
        service.publish()
    service.close()
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(select(Publication))
        assert publication.status == "processing_failed"
        assert "owner attention" in publication.last_error


@pytest.mark.postgres
def test_init_refusal_returns_to_retryable_state(pg_sessions, postgres_engine, tmp_path):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    _, _, factory = build_pg_fixture(
        pg_sessions, postgres_engine, tmp_path, settings, mode="init_refused"
    )
    service = factory()
    with pytest.raises(UploadError, match="unaudited_client"):
        service.publish()
    service.close()
    with make_sessions(postgres_engine)() as db:
        publication = db.scalar(select(Publication))
        assert publication.status == "prepared"
        assert "unaudited_client" in publication.last_error
    # A corrected retry may initiate again instead of hitting the ambiguous guard.
    retry = factory()
    result = retry.publish()
    retry.close()
    assert result["status"] == "processed_private"


@pytest.mark.postgres
def test_init_error_keeps_durable_intent_and_refuses_restart(
    pg_sessions, postgres_engine, tmp_path
):
    settings = configured(tiktok_publishing_authorized=True, data_root=tmp_path)
    _, _, factory = build_pg_fixture(
        pg_sessions, postgres_engine, tmp_path, settings, mode="init_error"
    )
    service = factory()
    with pytest.raises(UploadError, match="rate_limit_exceeded"):
        service.publish()
    service.close()
    with make_sessions(postgres_engine)() as db:
        job = db.scalar(select(ProductionJob))
        state = db.get(SystemSetting, "tiktok:job:" + job.id)
        assert state is not None
        publication = db.get(Publication, state.value["publication_id"])
        assert publication.status == "starting"
        assert publication.remote_id is None
        assert publication.upload_session_reference is None
    # The initiation may have reached TikTok; never start a second one silently.
    again = factory()
    with pytest.raises(UploadError, match="ambiguous"):
        again.publish()
    again.close()
