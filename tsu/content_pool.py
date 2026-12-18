"""Dynamic category pool and performance-weighted deterministic slot selection.

The pool merges curated categories with owner-approved Trend Scout candidates.
Slot selection is a pure deterministic function of (date, slot, weights, previous
category), so scheduled jobs stay idempotent: re-running schedule_production can
never change a job's concept. Selection weights come from published-video
statistics and are frozen per week in SystemSetting history.
"""

import hashlib
import random
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from tsu.categories import CATEGORIES, SEEDS, category_of, theme_for
from tsu.models import ProductionJob, SystemSetting, TrendCandidate

WEIGHTS_KEY = "category_selection_weights"
EXPLORATION = 0.25
UNCERTAIN_WEIGHT = 1.2
DEFAULT_WEIGHT = 1.0
# Mild exploration boost for categories without settled performance data yet.
SETTLED = 2


def curated_cards() -> list[dict]:
    return [
        {"key": key, "description": description, "seeds": list(SEEDS[key]), "source": "curated"}
        for key, description in CATEGORIES
    ]


def pool(db: Session) -> list[dict]:
    """Curated categories plus approved trend candidates, without duplicate keys."""
    cards = curated_cards()
    keys = {card["key"] for card in cards}
    approved = db.scalars(
        select(TrendCandidate).where(TrendCandidate.status == "approved")
    ).all()
    cards.extend(
        {
            "key": candidate.category_key,
            "description": candidate.description,
            "seeds": list(candidate.seeds),
            "source": "trend",
        }
        for candidate in approved
        if candidate.category_key not in keys
    )
    return cards


def weights_config(db: Session) -> dict:
    setting = db.get(SystemSetting, WEIGHTS_KEY)
    value = setting.value if setting else {}
    if not isinstance(value, dict) or not isinstance(value.get("history"), list):
        return {"history": []}
    return value


def effective_weights(config: dict, date_iso: str) -> dict[str, float]:
    """Weights apply from their effective_from date; the newest qualifying set wins."""
    applicable = [
        entry
        for entry in config.get("history", [])
        if isinstance(entry, dict)
        and entry.get("weights")
        and isinstance(entry.get("effective_from"), str)
        and entry["effective_from"] <= date_iso
    ]
    latest = max(applicable, key=lambda entry: entry["effective_from"], default=None)
    return {str(k): float(v) for k, v in latest["weights"].items()} if latest else {}


def compute_weights(
    summary: list[dict], minimum_videos: int = SETTLED, floor: float = 0.5, ceiling: float = 3.0
) -> dict[str, float]:
    """Damped view-weight per category from the performance report summary.

    Categories with at least `minimum_videos` published videos and positive views
    get sqrt-damped relative weights; the rest stay at the neutral default.
    """
    settled = {
        row["category"]: float(row["avg_views"])
        for row in summary
        if row["videos"] >= minimum_videos and row["avg_views"] > 0
    }
    if not settled:
        return {}
    mean = sum(settled.values()) / len(settled)
    weights = {}
    for key, average in settled.items():
        relative = average / mean if mean > 0 else 1.0
        weights[key] = round(min(ceiling, max(floor, relative**0.5)), 3)
    return weights


def choose(
    cards: list[dict],
    weights: dict[str, float],
    date_iso: str,
    slot: int,
    excluded_key: str | None = None,
    exploration: float = EXPLORATION,
) -> dict:
    """Deterministic weighted pick with exploration and no immediate category repeat."""
    if not cards:
        raise RuntimeError("The category pool is empty")
    rng = random.Random(f"slot-selection:{date_iso}:{slot}")
    eligible = [card for card in cards if card["key"] != excluded_key] or list(cards)
    if rng.random() < exploration:
        return rng.choice(eligible)
    weighted = [weights.get(card["key"], UNCERTAIN_WEIGHT) for card in eligible]
    return rng.choices(eligible, weights=weighted, k=1)[0]


def scheduled_durable_key(raw_key: str) -> str:
    """Same durable key shape as tsu.workflow.enqueue for scheduled slot jobs."""
    return "production:" + hashlib.sha256(raw_key.encode()).hexdigest()


def previous_category(db: Session, date_iso: str, slot: int, slot_count: int = 2) -> str | None:
    """Category of the slot immediately before this one, when its job already exists."""
    day = date.fromisoformat(date_iso)
    if slot > 1:
        previous_day, previous_slot = day, slot - 1
    else:
        # Production is configured as one or two distinct daily slots.
        previous_day, previous_slot = day - timedelta(days=1), max(1, slot_count)
    job = db.scalar(
        select(ProductionJob).where(
            ProductionJob.idempotency_key
            == scheduled_durable_key(f"daily:{previous_day.isoformat()}:{previous_slot}")
        )
    )
    if job is None:
        return None
    return category_of(job.payload.get("concept", ""))


def select_theme(db: Session, date_iso: str, slot: int, excluded_key: str | None = None) -> str:
    """Resolve this slot's full concept from the current pool and weekly weights."""
    cards = pool(db)
    weights = effective_weights(weights_config(db), date_iso)
    card = choose(cards, weights, date_iso, slot, excluded_key)
    return theme_for(
        card["key"],
        date_iso=date_iso,
        slot=slot,
        seeds=card["seeds"],
        description=card["description"] if card["source"] == "trend" else None,
    )
