"""Bounded OpenRouter popularity statistics for video models.

The documented Data API ranks text models by tokens and does not cover video
generation. The public rankings dataset that powers openrouter.ai/rankings is
however exposed as JSON with daily per-model request counts; video models are
identifiable through the canonical slugs of the video catalogue. This module
reads that read-only snapshot with strict shape checks and a hard size limit.
Any unexpected shape returns an empty mapping: the caller keeps its previous
routing policy instead of guessing.
"""

import json
from datetime import UTC, datetime, timedelta

import requests

RANKINGS_URL = "https://openrouter.ai/api/frontend/v1/rankings/models"
MAXIMUM_BYTES = 4 * 1024 * 1024
WINDOW_DAYS = 7


class StatsUnavailable(RuntimeError):
    """The popularity snapshot could not be read; keep the previous policy."""


def fetch_weekly_video_requests(http_get=None, now=None):
    """Return {canonical_slug: {"weekly": int, "daily": {date: int}}} for video models.

    ``slugs`` limits the mapping to the given canonical slugs (the video
    catalogue's ``canonical_slug`` values). Malformed responses raise
    StatsUnavailable; callers treat that as "no data this week".
    """
    http_get = http_get or requests.get
    now = now or datetime.now(UTC)
    try:
        response = http_get(RANKINGS_URL, timeout=(10, 60))
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as error:
        raise StatsUnavailable(f"rankings request failed: {type(error).__name__}") from None
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise StatsUnavailable("rankings response has no data list")
    raw = json.dumps(rows)
    if len(raw) > MAXIMUM_BYTES:
        raise StatsUnavailable("rankings snapshot exceeds the size limit")
    cutoff = (now - timedelta(days=WINDOW_DAYS)).date()
    daily: dict[str, dict[str, int]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise StatsUnavailable("rankings row is not an object")
        slug = row.get("model_permaslug")
        date_text = row.get("date")
        count = row.get("count")
        if not isinstance(slug, str) or not isinstance(date_text, str):
            raise StatsUnavailable("rankings row misses slug or date")
        try:
            day = datetime.strptime(date_text[:10], "%Y-%m-%d").date()
        except ValueError:
            raise StatsUnavailable("rankings date is unparsable") from None
        if day < cutoff or not isinstance(count, int) or count < 0:
            continue
        daily.setdefault(slug, {})[day.isoformat()] = count
    weekly = {}
    for slug, per_day in daily.items():
        total = sum(per_day.values())
        if total:
            weekly[slug] = {"weekly": total, "daily": per_day}
    return weekly
