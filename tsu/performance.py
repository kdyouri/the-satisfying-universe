"""Per-video YouTube statistics collection and per-category performance report."""

import argparse
import json
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import requests
from sqlalchemy import delete, select

from tsu.categories import category_of
from tsu.config import Settings
from tsu.db import make_engine, make_sessions
from tsu.models import (
    Analytics,
    OAuthCredential,
    ProductionJob,
    Publication,
    SocialAccount,
    Video,
    VideoGeneration,
)
from tsu.youtube_auth import YouTubeConnections

METRICS = ("view_count", "like_count", "comment_count")
SOURCE_PREFIX = "youtube-videos-list"
# Editorial comparison buckets: only these go into the per-age report. The
# router never reads any of this; it is for category and concept decisions.
BUCKET_HOURS = {"24h": 24, "72h": 72, "7d": 168}
REPORT_LIMIT = 100


def _refreshed_token(settings, engine):
    with make_sessions(engine)() as db:
        account = db.scalar(
            select(SocialAccount).where(
                SocialAccount.platform == "youtube",
                SocialAccount.external_id == settings.youtube_channel_id,
            )
        )
        credential = db.scalar(
            select(OAuthCredential).where(OAuthCredential.account_id == account.id)
        )
        raw = json.loads(
            YouTubeConnections(settings, make_sessions(engine))
            .cipher()
            .decrypt(credential.credentials_encrypted.encode())
        )
    token = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": raw["refresh_token"],
            "client_id": raw["client_id"],
            "client_secret": settings.youtube_client_secret.get_secret_value(),
        },
        timeout=(10, 30),
    ).json()
    if not token.get("access_token"):
        raise RuntimeError("YouTube token refresh failed")
    return token["access_token"]


def _fetch_statistics(settings, engine, video_ids, token_getter=_refreshed_token):
    token = token_getter(settings, engine)
    response = requests.get(
        "https://www.googleapis.com/youtube/v3/videos",
        params={"part": "statistics", "id": ",".join(video_ids)},
        headers={"Authorization": "Bearer " + token},
        timeout=(10, 30),
    )
    response.raise_for_status()
    return {item["id"]: item.get("statistics", {}) for item in response.json().get("items", [])}


def collect(settings, engine, fetch=None):
    """Store today's per-video statistics for our published videos."""
    fetch = fetch or _fetch_statistics
    source = SOURCE_PREFIX + ":" + datetime.now(UTC).date().isoformat()
    sessions = make_sessions(engine)
    with sessions() as db:
        rows = db.execute(
            select(Publication.remote_id, Publication.id).where(
                Publication.remote_id.is_not(None),
                Publication.status.in_(["processed_public", "published"]),
            )
        ).all()
    if not rows:
        return {"collected": 0, "reason": "no public publications"}
    remote_to_publication = {remote: publication_id for remote, publication_id in rows}
    statistics = fetch(settings, engine, list(remote_to_publication))
    collected = 0
    with sessions.begin() as db:
        for remote, stats in statistics.items():
            publication_id = remote_to_publication.get(remote)
            if publication_id is None:
                continue
            for metric in METRICS:
                db.execute(
                    delete(Analytics).where(
                        Analytics.publication_id == publication_id,
                        Analytics.metric == metric,
                        Analytics.source == source,
                    )
                )
                value = stats.get(metric)
                db.add(
                    Analytics(
                        publication_id=publication_id,
                        metric=metric,
                        value=Decimal(value) if value else Decimal(0),
                        source=source,
                    )
                )
                collected += 1
    return {"collected": collected, "videos": len(statistics), "source": source}


def _publication_category(db, publication_id):
    video_id = db.scalar(select(Publication.video_id).where(Publication.id == publication_id))
    generation_id = db.scalar(select(Video.generation_id).where(Video.id == video_id))
    job_id = db.scalar(select(VideoGeneration.job_id).where(VideoGeneration.id == generation_id))
    concept = db.scalar(
        select(ProductionJob.payload["concept"].as_string()).where(ProductionJob.id == job_id)
    )
    return category_of(concept or "")


def _publication_day(db, publication):
    if publication.published_at:
        return publication.published_at.astimezone(UTC).date()
    # Fallback: the earliest daily sample stands in for the publication day.
    first = db.scalar(
        select(Analytics.source)
        .where(Analytics.publication_id == publication.id)
        .order_by(Analytics.source)
        .limit(1)
    )
    return _source_date(first) if first else None


def _source_date(source: str | None):
    if not source or ":" not in source:
        return None
    try:
        return date.fromisoformat(source.rsplit(":", 1)[1])
    except ValueError:
        return None


def _series(rows):
    per_metric = defaultdict(dict)
    for _publication_id, metric, source, value in rows:
        day = _source_date(source)
        if day is not None:
            per_metric[metric][day] = int(value or 0)
    return per_metric


def _bucket_value(series, publication_day, bucket):
    """The latest sample on or before the bucket deadline, plus its maturity.

    Maturity is a property of the video's age, not of sample coverage: a video
    older than the deadline counts towards the bucket even if a metric sample
    is missing (its value then reads as None, an honest data gap).
    """
    if publication_day is None:
        return None, False
    deadline = publication_day + timedelta(days=BUCKET_HOURS[bucket] // 24)
    candidates = [day for day in series if day <= deadline]
    value = series[max(candidates)] if candidates else None
    return value, datetime.now(UTC).date() >= deadline


def report(settings, engine):
    sessions = make_sessions(engine)
    with sessions() as db:
        rows = db.execute(
            select(Analytics.publication_id, Analytics.metric, Analytics.source, Analytics.value)
        ).all()
        publications = {
            publication.id: publication
            for publication in db.scalars(select(Publication)).all()
        }
    per_publication_rows = defaultdict(list)
    for publication_id, metric, source, value in rows:
        per_publication_rows[publication_id].append((publication_id, metric, source, value))
    categories = defaultdict(lambda: {"videos": 0, "views": 0, "likes": 0, "comments": 0})
    videos = []
    mature = defaultdict(int)
    bucket_totals = defaultdict(lambda: defaultdict(int))
    for publication_id, publication_rows in per_publication_rows.items():
        publication = publications.get(publication_id)
        if publication is None:
            continue
        series = _series(publication_rows)
        cumulative = {metric: max(series.get(metric, {}).values(), default=0) for metric in METRICS}
        publication_day = _publication_day(db, publication)
        buckets = {}
        for bucket in BUCKET_HOURS:
            reached = {}
            for metric in METRICS:
                value, complete = _bucket_value(series.get(metric, {}), publication_day, bucket)
                buckets.setdefault(bucket, {})[metric] = value
                reached[metric] = complete
            buckets[bucket]["reached"] = all(reached.values())
        key = _publication_category(db, publication_id) or "uncategorized"
        bucket = categories[key]
        bucket["videos"] += 1
        bucket["views"] += cumulative["view_count"]
        bucket["likes"] += cumulative["like_count"]
        bucket["comments"] += cumulative["comment_count"]
        if buckets["7d"]["reached"]:
            mature[key] += 1
            for metric in METRICS:
                bucket_totals[key][metric] += buckets["7d"][metric] or 0
        videos.append(
            {
                "publication_id": publication_id,
                "category": key,
                "age_days": (
                    (datetime.now(UTC).date() - publication_day).days
                    if publication_day
                    else None
                ),
                "views": cumulative["view_count"],
                "likes": cumulative["like_count"],
                "comments": cumulative["comment_count"],
                "buckets": buckets,
            }
        )
    videos.sort(key=lambda item: (item["age_days"] is None, -(item["views"])))
    summary = []
    for key, totals in sorted(categories.items()):
        videos_count = max(totals["videos"], 1)
        seven_days = bucket_totals[key]
        row = {
            "category": key,
            "videos": totals["videos"],
            "total_views": totals["views"],
            "avg_views": round(totals["views"] / videos_count, 1),
            "total_likes": totals["likes"],
            "avg_likes": round(totals["likes"] / videos_count, 1),
            "avg_comments": round(totals["comments"] / videos_count, 1),
            "mature_videos_7d": mature[key],
            "avg_views_7d": (
                round(seven_days["view_count"] / mature[key], 1) if mature[key] else None
            ),
            "avg_likes_7d": (
                round(seven_days["like_count"] / mature[key], 1) if mature[key] else None
            ),
            "likes_per_1k_views_7d": (
                round(seven_days["like_count"] * 1000 / seven_days["view_count"], 2)
                if seven_days["view_count"]
                else None
            ),
        }
        summary.append(row)
    summary.sort(key=lambda item: (-(item["avg_views_7d"] or 0), -item["avg_views"]))
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "categories": summary,
        "videos": videos[:REPORT_LIMIT],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collect", action="store_true")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    engine = make_engine(settings.database_url.get_secret_value())
    try:
        if args.collect:
            print(json.dumps(collect(settings, engine), indent=2))
        if args.report or not args.collect:
            print(json.dumps(report(settings, engine), ensure_ascii=False, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
