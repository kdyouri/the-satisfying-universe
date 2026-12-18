"""Single-slot cadence, technical-only publication and owner review decisions."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select

from tsu.api import create_app
from tsu.categories import theme_for
from tsu.config import Settings
from tsu.content_pool import previous_category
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
    utcnow,
)
from tsu.native_profile import V6, native_profile, quality_review_skipped
from tsu.publication_policy import job_publication_eligible, rejection_fallback
from tsu.publication_review import PublicationReview
from tsu.workflow import VERSION
from tsu.youtube_auth import YOUTUBE_EDIT_SCOPE, YOUTUBE_SCOPES
from tsu.youtube_upload import UploadError

TOKEN = "synthetic-owner-token-with-at-least-32-characters"
CHANNEL = "UC8DbuevZRxVTWxltG9oDFRw"
VIDEO_ID = "vid00000001"
ORIGIN = "https://studio.example"


def test_config_accepts_one_daily_time():
    # Unset stays allowed; the scheduler treats an empty tuple as "not configured".
    assert Settings(_env_file=None, admin_token=TOKEN).production_times == ()
    settings = Settings(_env_file=None, admin_token=TOKEN, production_times=("20:00",))
    assert settings.production_times == ("20:00",)
    settings = Settings(_env_file=None, admin_token=TOKEN, production_times=("08:00", "20:00"))
    assert settings.production_times == ("08:00", "20:00")
    for bad in (("20:00", "20:00"), ("08:00", "12:00", "20:00"), ("25:00",)):
        with pytest.raises(ValueError):
            Settings(_env_file=None, admin_token=TOKEN, production_times=bad)


def test_native_profile_v7_publishes_on_technical_checks_only():
    profile = native_profile()
    assert profile["version"] == "native_audio_v7"
    assert profile["quality_review"] == "not_performed"
    assert quality_review_skipped(profile) is True
    assert quality_review_skipped(V6) is False
    assert quality_review_skipped("contextual_audio_v3") is False
    assert quality_review_skipped(None) is False
    # The frozen historical v6 profile keeps its exact captured shape.
    assert "quality_review" not in V6
    assert V6["model"] == profile["model"] and V6["duration_seconds"] == 8


def seeded_job(db, tmp_path, key="review-job", visibility="public", *, profile=None, result=None):
    concept = Concept(
        name="Synthetic review fixture", category="test", fingerprint=key, brief={}
    )
    db.add(concept)
    db.flush()
    prompt = Prompt(concept_id=concept.id, version=1, text="Synthetic fixture, never publish")
    db.add(prompt)
    db.flush()
    payload = {"workflow_version": VERSION, "visibility": visibility}
    if profile is not None:
        payload["production_profile"] = profile
    if result is not None:
        payload["result"] = result
    job, _ = create_job(db, key, payload)
    job.concept_id = concept.id
    db.flush()
    job_dir = tmp_path / "jobs" / job.id
    job_dir.mkdir(parents=True, exist_ok=True)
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
        original_key=str(job_dir / "master.mp4"),
        final_key=str(job_dir / "master.mp4"),
        sha256="0" * 64,
        status="published",
    )
    db.add(video)
    db.flush()
    return job, video


def test_publication_gate_technical_only_for_no_review_profiles(local_engine, tmp_path):
    sessions = make_sessions(local_engine)
    profile = native_profile()
    with sessions.begin() as db:
        job, video = seeded_job(
            db,
            tmp_path,
            key="gate-v7",
            profile=profile,
            result={"publication_eligible": True, "quality_pass": True},
        )
        assert job_publication_eligible(db, job, video.id) is True
    with sessions.begin() as db:
        job, video = seeded_job(
            db,
            tmp_path,
            key="gate-v7-failed",
            profile=profile,
            result={"publication_eligible": False, "rejection_fallback": True},
        )
        assert job_publication_eligible(db, job, video.id) is False
        assert rejection_fallback(job) is True
    with sessions.begin() as db:
        job, video = seeded_job(db, tmp_path, key="gate-legacy")
        assert job_publication_eligible(db, job, video.id) is False
        db.add(
            QualityCheck(
                video_id=video.id,
                score=90,
                technical_pass=True,
                approved=True,
                details={},
            )
        )
        assert job_publication_eligible(db, job, video.id) is True


class FakeRetractionHTTP:
    """Loopback-free Google stand-in for the retraction switch only."""

    def __init__(self, privacy="public"):
        self.token = None
        self.session = type("S", (), {"close": staticmethod(lambda: None)})()
        self.endpoints = type(
            "E", (), {"api": "https://www.googleapis.com/youtube/v3", "start": "", "token": ""}
        )()
        self.privacy = privacy
        self.puts = 0

    def request(self, method, url, **kwargs):
        if method == "GET" and url.endswith("/videos"):
            items = (
                []
                if self.privacy == "absent"
                else [
                    {
                        "id": VIDEO_ID,
                        "snippet": {"channelId": CHANNEL},
                        "status": {
                            "privacyStatus": self.privacy,
                            "license": "youtube",
                            "embeddable": True,
                            "publicStatsViewable": True,
                        },
                    }
                ]
            )
            return FakeResponse(200, {"items": items})
        if method == "GET" and url.endswith("/channels"):
            return FakeResponse(200, {"items": [{"id": CHANNEL}]})
        if method == "PUT" and url.endswith("/videos"):
            self.puts += 1
            self.privacy = "private"
            return FakeResponse(200, {"id": VIDEO_ID, "status": {"privacyStatus": "private"}})
        raise AssertionError(f"Unexpected simulated request {method} {url}")

    @staticmethod
    def data(response):
        if response.status_code not in (200, 201):
            raise UploadError("Google HTTP error")
        return response.json()


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code, self._payload = status_code, payload

    def json(self):
        return self._payload


def seed_youtube_account(db, settings, cipher):
    db.add(
        SocialAccount(
            platform="youtube",
            external_id=settings.youtube_channel_id,
            handle="@techno-inno",
            secret_reference="synthetic",
            scopes=[*YOUTUBE_SCOPES, YOUTUBE_EDIT_SCOPE],
            approved_for_publication=True,
        )
    )
    db.flush()
    raw = {
        "client_id": settings.youtube_client_id.get_secret_value(),
        "refresh_token": "fake-refresh",
        "token": "valid-fake",
        "expiry": (utcnow() + timedelta(hours=1)).isoformat(),
    }
    db.add(
        OAuthCredential(
            account_id=db.scalar(select(SocialAccount)).id,
            credentials_encrypted=cipher.encrypt(json.dumps(raw).encode()).decode(),
        )
    )


def review_settings(key):
    return Settings(
        _env_file=None,
        admin_token=TOKEN,
        token_encryption_key=key,
        youtube_channel_id=CHANNEL,
        youtube_client_id="fake.apps.googleusercontent.com",
        youtube_client_secret="fake-secret",
    )


def seeded_publication(db, job, video, account_id):
    db.add(
        SystemSetting(
            key="youtube:job:" + job.id,
            value={"plan": {"sha256": video.sha256}, "publication_id": "pub"},
        )
    )
    db.flush()
    publication = Publication(
        video_id=video.id, social_account_id=account_id, status="processed_public"
    )
    publication.id = "pub"
    publication.remote_id = VIDEO_ID
    publication.url = f"https://www.youtube.com/watch?v={VIDEO_ID}"
    db.add(publication)
    db.flush()
    return publication


def test_publication_review_retracts_verified_and_is_idempotent(
    local_engine, tmp_path, monkeypatch
):
    from contextlib import contextmanager

    # The concurrency guard is exercised with the real PostgreSQL lock elsewhere;
    # this local test patches it to verify the durable state machine on SQLite.
    @contextmanager
    def unlocked(_engine):
        yield

    monkeypatch.setattr("tsu.publication_review.upload_lock", unlocked)
    key = Fernet.generate_key().decode()
    settings = review_settings(key)
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        job, video = seeded_job(db, tmp_path, key="retract-me", profile=native_profile())
        seed_youtube_account(db, settings, Fernet(key.encode()))
        seeded_publication(db, job, video, db.scalar(select(SocialAccount)).id)
    http = FakeRetractionHTTP(privacy="public")
    service = PublicationReview(settings, local_engine, None, http=http)
    service.job_id = None
    with sessions() as db:
        job = db.scalar(select(ProductionJob))
        service.job_id = job.id
    try:
        outcome = service.retract()
        assert outcome["retracted"] is True and outcome["reason"] == "switched_to_private"
        assert http.puts == 1
        with sessions() as db:
            job = db.scalar(select(ProductionJob))
            publication = db.scalar(select(Publication))
            assert publication.status == "retracted_private"
            assert job.payload["owner_review"]["state"] == "retracted"
            intent = db.get(SystemSetting, "youtube:retract:" + job.id)
            assert intent.value["stage"] == "verified"
            assert intent.value["from_privacy"] == "public"
        # A retry reconciles without repeating the privacy write.
        again = service.retract()
        assert again["retracted"] is True and http.puts == 1
    finally:
        service.close()


def test_publication_review_discard_sets_never_publish_and_retracts(
    local_engine, tmp_path, monkeypatch
):
    from contextlib import contextmanager

    @contextmanager
    def unlocked(_engine):
        yield

    monkeypatch.setattr("tsu.publication_review.upload_lock", unlocked)
    key = Fernet.generate_key().decode()
    settings = review_settings(key)
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        job, video = seeded_job(
            db,
            tmp_path,
            key="discard-me",
            profile=native_profile(),
            result={"publication_eligible": True},
        )
        job.payload = {
            **job.payload,
            "tiktok_publication_result": {"platform": "buffer", "status": "processed_public"},
        }
        seed_youtube_account(db, settings, Fernet(key.encode()))
        seeded_publication(db, job, video, db.scalar(select(SocialAccount)).id)
    http = FakeRetractionHTTP(privacy="public")
    service = PublicationReview(settings, local_engine, None, http=http)
    with sessions() as db:
        service.job_id = db.scalar(select(ProductionJob)).id
    try:
        service.discard()
        with sessions() as db:
            job = db.scalar(select(ProductionJob))
            assert job.payload["owner_discarded"] is True
            assert job.payload["never_publish"] is True
            assert job.payload["owner_review"]["state"] == "discarded"
            assert "TikTok app" in job.payload["tiktok_manual_removal_required"]
            assert db.scalar(select(Publication)).status == "retracted_private"
    finally:
        service.close()


def test_publication_review_accept_only_records_the_decision(local_engine, tmp_path):
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        job, _ = seeded_job(db, tmp_path, key="accept-me", profile=native_profile())
        job_id = job.id
    service = PublicationReview(Settings(_env_file=None, admin_token=TOKEN), local_engine, job_id)
    record = service.accept()
    assert record["state"] == "accepted"
    with sessions() as db:
        job = db.get(ProductionJob, job_id)
        assert job.payload["owner_review"]["state"] == "accepted"
        assert not job.payload.get("owner_discarded")


def test_review_queue_and_actions_require_protection(local_engine, tmp_path):
    app = create_app(Settings(_env_file=None, admin_token=TOKEN), local_engine)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/review").status_code == 401
        assert client.post("/api/review/x/accept").status_code == 401
        client.headers["Authorization"] = "Bearer " + TOKEN
        assert client.get("/api/review").json() == {"videos": []}
        assert client.post("/api/review/x/unknown").status_code == 404
        assert client.post("/api/review/x/accept").status_code == 409


def test_review_queue_lists_published_jobs_and_accept(local_engine, tmp_path):
    settings = Settings(_env_file=None, admin_token=TOKEN)
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        job, _ = seeded_job(db, tmp_path, key="queue-me", profile=native_profile())
        job.status = "published"
        job.payload = {
            **job.payload,
            "result": {"actual_cost_usd": "0.640100"},
            "publication_result": {"url": f"https://www.youtube.com/watch?v={VIDEO_ID}"},
            "tiktok_publication_result": {"platform": "buffer", "status": "sent"},
        }
        job_id = job.id
    app = create_app(settings, local_engine)
    with TestClient(app, base_url=ORIGIN) as client:
        client.headers["Authorization"] = "Bearer " + TOKEN
        videos = client.get("/api/review").json()["videos"]
        assert len(videos) == 1
        row = videos[0]
        assert row["job_id"] == job_id
        assert row["review_state"] == "pending"
        assert row["youtube_url"].endswith(VIDEO_ID)
        assert row["tiktok_status"] == "sent"
        assert row["quality_review"] == "not_performed"
        assert Decimal(row["cost_usd"]) == Decimal("0.640100")
        accepted = client.post(f"/api/review/{job_id}/accept")
        assert accepted.status_code == 200
        assert client.get("/api/review").json()["videos"][0]["review_state"] == "accepted"


def test_single_slot_schedule_avoids_repeating_yesterdays_category(pg_sessions):
    from tsu.jobs import schedule_production

    yesterday = datetime(2026, 12, 17, 21, tzinfo=UTC)
    today = datetime(2026, 12, 18, 21, tzinfo=UTC)
    with pg_sessions.begin() as db:
        first = schedule_production(db, yesterday, "Africa/Casablanca", ("20:00",))
        assert len(first) == 1
        previous = db.get(ProductionJob, first[0]).payload["concept"]
        assert category_of_theme(previous)
        second = schedule_production(db, today, "Africa/Casablanca", ("20:00",))
        assert len(second) == 1
        current = db.get(ProductionJob, second[0]).payload["concept"]
        assert category_of_theme(current)
        assert category_of_theme(current) != category_of_theme(previous)


def category_of_theme(concept):
    from tsu.categories import category_of

    return category_of(concept)


def test_previous_category_single_slot_reads_yesterdays_only_slot(local_engine):
    from tsu.content_pool import scheduled_durable_key

    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        job, _ = create_job(
            db,
            scheduled_durable_key("daily:2026-12-17:1"),
            {"concept": theme_for("oddly_satisfying"), "visibility": "public"},
        )
        job.payload = {**job.payload, "concept": theme_for("oddly_satisfying")}
        assert previous_category(db, "2026-12-18", 1, 1) == "oddly_satisfying"
        assert previous_category(db, "2026-12-18", 1, 2) is None


def test_previous_category_two_slots_still_reads_the_previous_evening(local_engine):
    from tsu.content_pool import scheduled_durable_key

    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        create_job(
            db,
            scheduled_durable_key("daily:2026-12-17:2"),
            {"concept": theme_for("garden_cuts"), "visibility": "public"},
        )
        assert previous_category(db, "2026-12-18", 1, 2) == "garden_cuts"


def test_routing_freezes_the_selected_model_and_skips_legacy_jobs(local_engine, tmp_path):
    """A v7 job freezes its routed model; a resumed v6 job keeps Veo untouched."""
    from types import SimpleNamespace

    from tests.test_model_router import HEYGEN, VEO, WAN
    from tsu.native_production import NativeJobProducer
    from tsu.native_profile import MODEL, V6
    from tsu.pilot import MODELS

    settings = Settings(
        _env_file=None,
        **MODELS,
        admin_token=TOKEN,
        spending_authorized=True,
        daily_budget_usd="10",
        monthly_budget_usd="45",
        openrouter_api_key="synthetic",
        data_root=tmp_path,
    )

    class FakeProvider:
        def verify_key(self):
            return None

        def catalogues(self):
            return ({m["id"]: m for m in (VEO, WAN, HEYGEN)}, {})

        session = type("S", (), {"close": staticmethod(lambda: None)})()

    for version, expected_model, expected_quote in (
        ("native_audio_v7", "alibaba/wan-3.0", "1.600000"),
        (None, MODEL, None),
    ):
        with make_sessions(local_engine).begin() as db:
            payload = {
                "workflow_version": VERSION,
                "visibility": "public",
                "concept": "Content category mechanism: test",
                "production_profile": dict(V6 if version is None else native_profile()),
            }
            if version:
                payload["production_profile"]["version"] = version
            job, _ = create_job(db, "route-" + (version or "legacy"), payload)
            job_id = job.id
        producer = NativeJobProducer(settings, local_engine, FakeProvider(), job_id)
        # The cached catalogue normally comes from the free preflight in prepare().
        producer.catalogue_videos = {m["id"]: m for m in (VEO, WAN, HEYGEN)}
        if version is None:
            assert producer.post_brief(SimpleNamespace(scene_type="mechanism")) is None
            assert producer.video_model == MODEL
        else:
            selection = producer.route_video_model(SimpleNamespace(scene_type="mechanism"))
            assert selection["model"] == expected_model
            assert producer.video_model == expected_model
            with make_sessions(local_engine)() as db:
                stored = db.get(ProductionJob, job_id)
                assert stored.payload["selected_video_model"] == expected_model
                assert stored.payload["quoted_generation_usd"] == expected_quote
                assert "alibaba/wan-3.0" in stored.payload["routing_reason"]
        producer.provider.session.close()
