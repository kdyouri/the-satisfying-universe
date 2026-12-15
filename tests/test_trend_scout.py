"""Trend Scout orchestration: fetch, synthesize, store, freeze weekly weights."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from tsu.api import create_app
from tsu.categories import theme_for
from tsu.config import Settings
from tsu.content_pool import WEIGHTS_KEY, pool
from tsu.db import make_sessions
from tsu.models import (
    Analytics,
    Concept,
    Prompt,
    Publication,
    SocialAccount,
    SystemSetting,
    TrendCandidate,
    TrendReport,
    Video,
    VideoGeneration,
)
from tsu.trend_scout import CandidateCard, TrendBrief, fetch_youtube_trends, run_weekly
from tsu.workflow import ProductionInput, enqueue

TOKEN = "test-admin-token-with-at-least-32-characters"

SETTINGS = {
    "youtube_channel_id": "channel",
    "youtube_data_api_key": "test-key",
    "spending_authorized": True,
    "daily_budget_usd": Decimal("2"),
    "monthly_budget_usd": Decimal("10"),
    "publishing_authorized": True,
    "production_times": ("12:00", "20:00"),
    "youtube_long_lived_grant_confirmed": True,
    "production_live_validated": True,
    "offhost_backup_confirmed": True,
    "outbound_alerts_confirmed": True,
    "alert_email_enabled": True,
    "smtp_host": "smtp.test",
    "openrouter_api_key": "k",
    "creative_model": "google/gemini-3.8-flash",
    "public_origin": "https://studio.technoinno.live",
    "youtube_client_id": "c",
    "youtube_client_secret": "s",
    "token_encryption_key": "t",
}

FAKE_EVIDENCE = [
    {
        "video_id": "v1",
        "title": "Pressure washing a mossy patio",
        "channel": "CleanCo",
        "view_count": 900000,
        "like_count": 40000,
        "query": "satisfying cleaning",
    }
]

FAKE_BRIEF = {
    "rising_formats": ["pressure-washing restorations"],
    "saturated_formats": ["slime cutting"],
    "category_candidates": [
        {
            "category_key": "desk_restoration",
            "description": "Tiny desk objects restored from dusty to spotless.",
            "seeds": [
                "a rusty stapler emerging spotless from a fine sand fountain",
                "a keyboard's keycaps sinking into warm foam and rising pristine",
            ],
            "rationale": "Restoration arcs keep strong retention in the niche.",
        }
    ],
    "notes": "Focus on transformations.",
}


def full_settings(tmp_path) -> Settings:
    return Settings(_env_file=None, data_root=tmp_path, **SETTINGS)


def injected_chat(model, prompt, schema):
    assert "trend scout" in prompt
    return json.dumps(FAKE_BRIEF)


def injected_fetch(api_key, published_after):
    assert api_key == "test-key" and published_after.endswith("Z")
    return FAKE_EVIDENCE


def iso_week(now) -> str:
    calendar = now.date().isocalendar()
    return f"{calendar.year}-W{calendar.week:02d}"


def seed_published_video(db, suffix: str, views: str):
    job, _ = enqueue(
        db,
        f"perf-{suffix}",
        ProductionInput(
            concept=theme_for("oddly_satisfying", "2026-12-01", 1), visibility="public"
        ),
    )
    concept = Concept(name=f"c{suffix}", category="macro", fingerprint=f"fp{suffix}", brief={})
    db.add(concept)
    db.flush()
    job.concept_id = concept.id
    prompt = Prompt(concept_id=concept.id, version=1, text="p")
    db.add(prompt)
    db.flush()
    generation = VideoGeneration(
        concept_id=concept.id,
        prompt_id=prompt.id,
        job_id=job.id,
        attempt=1,
        clip_index=0,
        provider="openrouter",
        model="m",
        parameters={},
        status="completed",
    )
    db.add(generation)
    db.flush()
    video = Video(
        concept_id=concept.id,
        generation_id=generation.id,
        original_key="o",
        final_key="f",
        sha256=f"h{suffix}",
        technical_metadata={},
        status="published",
    )
    db.add(video)
    db.flush()
    account = db.scalar(
        select(SocialAccount).where(SocialAccount.platform == "youtube")
    ) or SocialAccount(
        platform="youtube",
        external_id="channel",
        handle="@t",
        scopes=[],
        secret_reference="s",
    )
    db.add(account)
    db.flush()
    publication = Publication(
        video_id=video.id,
        social_account_id=account.id,
        status="processed_public",
        remote_id=f"vid-{suffix}",
    )
    db.add(publication)
    db.flush()
    for metric, value in (("view_count", views), ("like_count", "10")):
        db.add(
            Analytics(
                publication_id=publication.id,
                metric=metric,
                value=Decimal(value),
                source="youtube-videos-list:2026-12-07",
            )
        )


def test_run_weekly_auto_approves_and_sweeps_pending(tmp_path, local_engine):
    now = datetime(2026, 12, 7, 10, tzinfo=UTC)  # a Monday
    settings = full_settings(tmp_path)
    settings.trend_auto_approve = True
    with make_sessions(local_engine).begin() as db:
        report = TrendReport(week="2026-W50", report={})
        db.add(report)
        db.flush()
        db.add(
            TrendCandidate(
                report_id=report.id,
                category_key="earlier_pending",
                description="Proposed in an earlier week.",
                seeds=["a seed long enough for validation"],
                status="proposed",
            )
        )
    summary = run_weekly(settings, local_engine, now=now, fetch=injected_fetch, chat=injected_chat)
    assert summary["stored_candidates"] == ["desk_restoration"]
    sessions = make_sessions(local_engine)
    with sessions() as db:
        statuses = {
            c.category_key: (c.status, c.decided_at is not None)
            for c in db.scalars(select(TrendCandidate))
        }
    assert statuses["earlier_pending"] == ("approved", True)
    assert statuses["desk_restoration"] == ("approved", True)


def test_run_weekly_defaults_to_the_real_fetcher(tmp_path, local_engine, monkeypatch):
    now = datetime(2026, 12, 7, 10, tzinfo=UTC)  # a Monday
    called = {}

    def fake_default_fetch(api_key, published_after):
        called["api_key"], called["after"] = api_key, published_after
        return []

    monkeypatch.setattr("tsu.trend_scout.fetch_youtube_trends", fake_default_fetch)
    with pytest.raises(RuntimeError, match="PostgreSQL budget reservations"):
        run_weekly(full_settings(tmp_path), local_engine, now=now)
    assert called == {"api_key": "test-key", "after": "2026-11-07T10:00:00Z"}


def test_run_weekly_stores_report_and_candidates(tmp_path, local_engine):
    now = datetime(2026, 12, 7, 10, tzinfo=UTC)  # a Monday
    summary = run_weekly(
        full_settings(tmp_path),
        local_engine,
        now=now,
        fetch=injected_fetch,
        chat=injected_chat,
    )
    assert summary["stored_candidates"] == ["desk_restoration"]
    assert summary["weights"] == {}
    sessions = make_sessions(local_engine)
    with sessions() as db:
        report = db.scalar(select(TrendReport))
        assert report.week == iso_week(now)
        assert report.report["rising"] == FAKE_BRIEF["rising_formats"]
        candidate = db.scalar(select(TrendCandidate))
        assert candidate.status == "proposed"
        assert candidate.category_key == "desk_restoration"
        assert len(candidate.seeds) == 2
    markdown = tmp_path / "ideas" / f"trend-scout-{iso_week(now)}.md"
    assert "Formats montants" in markdown.read_text(encoding="utf-8")


def test_run_weekly_freezes_next_week_weights_from_published_analytics(tmp_path, local_engine):
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        seed_published_video(db, "one", "900")
        seed_published_video(db, "two", "1100")
    summary = run_weekly(
        full_settings(tmp_path),
        local_engine,
        now=datetime(2026, 12, 7, 10, tzinfo=UTC),
        fetch=injected_fetch,
        chat=injected_chat,
    )
    # Two published videos settle the category, so the next week gets weights.
    assert summary["weights_effective_from"] == "2026-12-14"
    assert summary["weights"] == {"oddly_satisfying": 1.0}
    with sessions() as db:
        value = db.get(SystemSetting, WEIGHTS_KEY).value
        assert value["history"][-1]["effective_from"] == "2026-12-14"
    # A second Monday run replaces the same-week entry instead of duplicating it.
    summary = run_weekly(
        full_settings(tmp_path),
        local_engine,
        now=datetime(2026, 12, 7, 18, tzinfo=UTC),
        fetch=injected_fetch,
        chat=injected_chat,
    )
    with sessions() as db:
        value = db.get(SystemSetting, WEIGHTS_KEY).value
        assert len(value["history"]) == 1


def test_run_weekly_skips_outside_monday_once_weights_exist(tmp_path, local_engine):
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        db.merge(
            SystemSetting(
                key=WEIGHTS_KEY,
                value={
                    "history": [
                        {"effective_from": "2026-12-01", "weights": {"oddly_satisfying": 2.0}}
                    ]
                },
            )
        )
    now = datetime(2026, 12, 8, 10, tzinfo=UTC)  # a Tuesday
    summary = run_weekly(
        full_settings(tmp_path), local_engine, now=now, fetch=injected_fetch, chat=injected_chat
    )
    assert summary == {"week": iso_week(now), "skipped": "not-monday"}
    with sessions() as db:
        assert db.scalar(select(TrendReport)) is None


def test_run_weekly_skips_without_api_key_or_unauthorized_spending(tmp_path, local_engine):
    settings = Settings(
        _env_file=None,
        data_root=tmp_path,
        youtube_data_api_key="",
        **{k: v for k, v in SETTINGS.items() if k != "youtube_data_api_key"},
    )
    summary = run_weekly(settings, local_engine, fetch=injected_fetch, chat=injected_chat)
    assert summary["skipped"] == "no-youtube-data-api-key"
    locked = Settings(
        _env_file=None,
        data_root=tmp_path,
        spending_authorized=False,
        daily_budget_usd=Decimal("0"),
        monthly_budget_usd=Decimal("0"),
        **{
            k: v
            for k, v in SETTINGS.items()
            if k not in {"spending_authorized", "daily_budget_usd", "monthly_budget_usd"}
        },
    )
    summary = run_weekly(locked, local_engine, fetch=injected_fetch, chat=injected_chat)
    assert summary["skipped"] == "generation-not-authorized"


def test_trend_brief_rejects_invalid_candidates():
    valid = dict(FAKE_BRIEF["category_candidates"][0])
    with pytest.raises(ValidationError):
        CandidateCard.model_validate({**valid, "category_key": "Upper-Key"})
    with pytest.raises(ValidationError):
        CandidateCard.model_validate({**valid, "seeds": ["one seed only here"]})
    with pytest.raises(ValidationError):
        CandidateCard.model_validate({**valid, "description": "short"})
    # Empty format lists are valid: some weeks genuinely have no clear risers.
    brief = TrendBrief.model_validate({**FAKE_BRIEF, "rising_formats": []})
    assert brief.rising_formats == []
    assert brief.category_candidates[0].category_key == "desk_restoration"


def test_fetch_youtube_trends_parses_search_and_statistics(monkeypatch):
    from tsu import trend_scout

    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    def fake_get(url, params=None, timeout=None):
        if url == trend_scout.SEARCH_ENDPOINT:
            return FakeResponse({"items": [{"id": {"videoId": "abc"}}]})
        return FakeResponse(
            {
                "items": [
                    {
                        "id": "abc",
                        "snippet": {"title": "T", "channelTitle": "C"},
                        "statistics": {"viewCount": "5", "likeCount": "1"},
                    }
                ]
            }
        )

    monkeypatch.setattr(trend_scout.requests, "get", fake_get)
    evidence = fetch_youtube_trends("key", "2026-11-01T00:00:00Z")
    assert len(evidence) == len(trend_scout.SEARCH_QUERIES)
    assert evidence[0]["view_count"] == 5
    assert {row["query"] for row in evidence} == set(trend_scout.SEARCH_QUERIES)
    assert all(row["video_id"] == "abc" for row in evidence)


def test_trend_api_flow_requires_owner_and_updates_the_pool(local_engine):
    client = TestClient(create_app(Settings(_env_file=None, admin_token=TOKEN), local_engine))
    with make_sessions(local_engine).begin() as db:
        report = TrendReport(week="2026-W50", report={})
        db.add(report)
        db.flush()
        candidate = TrendCandidate(
            report_id=report.id,
            category_key="desk_restoration",
            description="Tiny desk objects restored from dusty to spotless.",
            seeds=["a rusty stapler emerging spotless from a fine sand fountain"],
            status="proposed",
        )
        db.add(candidate)
        db.flush()
        candidate_id = candidate.id
    assert client.get("/api/trends").status_code == 401
    headers = {"Authorization": f"Bearer {TOKEN}"}
    overview = client.get("/api/trends", headers=headers).json()
    assert overview["pending"][0]["category_key"] == "desk_restoration"
    approved = client.post(
        f"/api/trends/candidates/{candidate_id}/approve", headers=headers
    ).json()
    assert approved["status"] == "approved" and approved["decided_at"]
    rejected = client.post(
        f"/api/trends/candidates/{candidate_id}/reject", headers=headers
    ).json()
    # An already-decided candidate is never silently flipped.
    assert rejected["status"] == "approved"
    with make_sessions(local_engine).begin() as db:
        assert any(card["key"] == "desk_restoration" for card in pool(db))
    response = client.post("/api/trends/candidates/missing/approve", headers=headers)
    assert response.status_code == 404


def test_admin_page_lists_pending_candidates(local_engine):
    from datetime import timedelta

    from tsu.models import OwnerSession, utcnow
    from tsu.security import OWNER_COOKIE, digest

    with make_sessions(local_engine).begin() as db:
        db.add(
            OwnerSession(
                token_hash=digest("session-raw"),
                secret_version=digest(TOKEN),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        report = TrendReport(week="2026-W50", report={})
        db.add(report)
        db.flush()
        db.add(
            TrendCandidate(
                report_id=report.id,
                category_key="desk_restoration",
                description="Tiny desk objects restored from dusty to spotless.",
                seeds=["a rusty stapler emerging spotless from a fine sand fountain"],
                status="proposed",
            )
        )
    client = TestClient(create_app(Settings(_env_file=None, admin_token=TOKEN), local_engine))
    client.cookies.set(OWNER_COOKIE, "session-raw")
    response = client.get("/admin", headers={"Accept": "text/html"})
    assert response.status_code == 200
    assert "desk_restoration" in response.text
    assert "/trends/candidates/" in response.text
    assert "Recherche de tendances" in response.text
