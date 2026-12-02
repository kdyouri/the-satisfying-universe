"""Dynamic category pool and deterministic performance-weighted selection."""

from tsu.categories import CATEGORIES, category_of, theme_for
from tsu.content_pool import (
    WEIGHTS_KEY,
    choose,
    compute_weights,
    curated_cards,
    effective_weights,
    pool,
    previous_category,
    scheduled_durable_key,
    select_theme,
)
from tsu.db import make_sessions
from tsu.models import ProductionJob, SystemSetting, TrendCandidate, TrendReport


def test_pool_merges_curated_and_approved_trend_categories(local_engine):
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        report = TrendReport(week="2026-W50", report={})
        db.add(report)
        db.flush()
        db.add(
            TrendCandidate(
                report_id=report.id,
                category_key="desk_restoration",
                description="Tiny desk objects restored from dusty to spotless.",
                seeds=["a rusty stapler emerging spotless from a sand fountain"],
                status="approved",
            )
        )
        db.add(
            TrendCandidate(
                report_id=report.id,
                category_key="proposed_not_approved",
                description="Still awaiting owner approval.",
                seeds=["a proposal awaiting approval"],
                status="proposed",
            )
        )
    with sessions() as db:
        cards = pool(db)
    keys = {card["key"] for card in cards}
    assert {key for key, _ in CATEGORIES} <= keys
    assert "desk_restoration" in keys
    assert "proposed_not_approved" not in keys
    sources = {card["key"]: card["source"] for card in cards}
    assert sources["desk_restoration"] == "trend"


def test_choose_is_deterministic_and_excludes_the_previous_category():
    cards = curated_cards()
    weights = {card["key"]: 0.001 for card in cards}
    weights["hypnotic_visuals"] = 99.0
    first = choose(
        cards, weights, "2026-12-07", 2, excluded_key="oddly_satisfying", exploration=0
    )
    assert first["key"] == "hypnotic_visuals"
    assert first == choose(
        cards, weights, "2026-12-07", 2, excluded_key="oddly_satisfying", exploration=0
    )
    uniform = choose(
        cards, weights, "2026-12-07", 2, excluded_key="oddly_satisfying", exploration=1
    )
    assert uniform["key"] != "oddly_satisfying"
    assert uniform == choose(
        cards, weights, "2026-12-07", 2, excluded_key="oddly_satisfying", exploration=1
    )
    # A pool holding only the excluded category still resolves to a category.
    only_one = [card for card in cards if card["key"] == "hypnotic_visuals"]
    assert choose(only_one, weights, "2026-12-07", 1, excluded_key="hypnotic_visuals")["key"] == (
        "hypnotic_visuals"
    )


def test_compute_weights_damps_outliers_and_defaults_uncertain_categories():
    summary = [
        {"category": "a", "videos": 6, "avg_views": 900.0},
        {"category": "b", "videos": 6, "avg_views": 100.0},
        {"category": "c", "videos": 1, "avg_views": 500.0},
    ]
    weights = compute_weights(summary)
    assert weights["a"] > weights["b"]
    assert weights["a"] <= 3.0 and weights["b"] >= 0.5
    assert "c" not in weights
    assert compute_weights([{"category": "x", "videos": 1, "avg_views": 10.0}]) == {}
    assert compute_weights([]) == {}


def test_effective_weights_apply_from_their_week():
    config = {
        "history": [
            {"effective_from": "2026-12-01", "weights": {"a": 2.0}},
            {"effective_from": "2026-12-14", "weights": {"b": 1.5}},
        ]
    }
    assert effective_weights(config, "2026-12-07") == {"a": 2.0}
    assert effective_weights(config, "2026-12-20") == {"b": 1.5}
    assert effective_weights({"history": []}, "2026-12-07") == {}
    assert effective_weights({"history": [{"effective_from": "bad"}]}, "2026-12-07") == {}


def test_previous_category_reads_the_prior_slot_concept(local_engine):
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        db.add(
            ProductionJob(
                idempotency_key=scheduled_durable_key("daily:2026-12-07:1"),
                payload_hash="0" * 64,
                payload={
                    "concept": theme_for("garden_cuts", "2026-12-07", 1),
                    "visibility": "public",
                },
            )
        )
        db.add(
            ProductionJob(
                idempotency_key=scheduled_durable_key("daily:2026-12-06:2"),
                payload_hash="0" * 64,
                payload={
                    "concept": theme_for("satisfying_cleaning", "2026-12-06", 2),
                    "visibility": "public",
                },
            )
        )
    with sessions() as db:
        assert previous_category(db, "2026-12-07", 2) == "garden_cuts"
        assert previous_category(db, "2026-12-07", 1) == "satisfying_cleaning"
        assert previous_category(db, "2026-12-09", 1) is None


def test_select_theme_is_deterministic_and_parseable(local_engine):
    sessions = make_sessions(local_engine)
    with sessions.begin() as db:
        db.merge(
            SystemSetting(
                key=WEIGHTS_KEY,
                value={"history": [{"effective_from": "2026-12-01", "weights": {}}]},
            )
        )
    with sessions() as db:
        theme = select_theme(db, "2026-12-07", 1)
        assert category_of(theme)
        assert theme == select_theme(db, "2026-12-07", 1)
        assert "Forbidden overused tropes" in theme
