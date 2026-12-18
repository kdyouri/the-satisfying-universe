"""Age-bucketed editorial analytics: 24h/72h/7d comparisons per category."""

from datetime import UTC, datetime, timedelta

from tsu.categories import theme_for
from tsu.config import Settings
from tsu.db import make_sessions
from tsu.jobs import create_job
from tsu.models import (
    Analytics,
    Concept,
    Prompt,
    Publication,
    SocialAccount,
    Video,
    VideoGeneration,
    utcnow,
)
from tsu.performance import report
from tsu.workflow import ProductionInput, enqueue


def seed_published_video(db, key, published_day, samples, account_id):
    job, _ = enqueue(
        db,
        key,
        ProductionInput(concept=theme_for("oddly_satisfying"), visibility="public"),
    )
    concept = Concept(
        name="Concept " + key,
        category="macro",
        fingerprint="fp-" + key,
        brief={},
    )
    db.add(concept)
    db.flush()
    job.concept_id = concept.id
    prompt = Prompt(concept_id=concept.id, version=1, text="Synthetic prompt")
    db.add(prompt)
    db.flush()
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
        original_key="o-" + key,
        final_key="f-" + key,
        sha256="hash-" + key,
        technical_metadata={},
        status="published",
    )
    db.add(video)
    db.flush()
    publication = Publication(
        video_id=video.id,
        social_account_id=account_id,
        status="processed_public",
        remote_id=key + "111111",
        published_at=datetime.combine(published_day, datetime.min.time(), UTC),
    )
    db.add(publication)
    db.flush()
    for day, views, likes in samples:
        source = "youtube-videos-list:" + day.isoformat()
        for metric, value in (("view_count", views), ("like_count", likes)):
            db.add(
                Analytics(
                    publication_id=publication.id,
                    metric=metric,
                    value=value,
                    source=source,
                    created_at=datetime.combine(day, datetime.min.time(), UTC)
                    + timedelta(hours=12),
                )
            )
    return publication


def test_report_buckets_by_publication_age(local_engine):
    """A mature video keeps its day-1 numbers; a young video shows current ones."""
    settings = Settings(_env_file=None, youtube_channel_id="channel")
    sessions = make_sessions(local_engine)
    today = utcnow().astimezone(UTC).date()
    with sessions.begin() as db:
        account = SocialAccount(
            platform="youtube",
            external_id="channel",
            handle="@t",
            scopes=[],
            secret_reference="s",
        )
        db.add(account)
        db.flush()
        old_publication = seed_published_video(
            db,
            "oldvid",
            today - timedelta(days=10),
            [
                (today - timedelta(days=9), 500, 40),
                (today - timedelta(days=3), 1500, 120),
                (today, 2000, 200),
            ],
            account.id,
        )
        new_publication = seed_published_video(
            db, "newvid", today, [(today, 300, 30)], account.id
        )

    outcome = report(settings, local_engine)
    rows = {row["category"]: row for row in outcome["categories"]}
    row = rows["oddly_satisfying"]
    assert row["videos"] == 2
    assert row["total_views"] == 2300  # cumulative stays available
    assert row["mature_videos_7d"] == 1
    assert row["avg_views_7d"] == 1500.0
    assert row["avg_likes_7d"] == 120.0
    assert row["likes_per_1k_views_7d"] == 80.0
    by_publication = {video["publication_id"]: video for video in outcome["videos"]}
    old = by_publication[old_publication.id]
    assert old["age_days"] == 10
    assert old["buckets"]["24h"]["view_count"] == 500
    assert old["buckets"]["7d"]["view_count"] == 1500
    assert old["buckets"]["7d"]["reached"] is True
    new = by_publication[new_publication.id]
    assert new["age_days"] == 0
    assert new["buckets"]["7d"]["reached"] is False
    assert new["buckets"]["24h"]["view_count"] == 300


def test_report_stays_safe_without_any_sample(local_engine):
    settings = Settings(_env_file=None, youtube_channel_id="channel")
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        job, _ = create_job(db, "empty-job", {"concept": theme_for("garden_cuts")})
    assert report(settings, local_engine)["videos"] == []
