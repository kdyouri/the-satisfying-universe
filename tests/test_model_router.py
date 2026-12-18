"""Scene-aware routing: eligibility, exact quotes, external signals, selection."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from tsu.model_router import (
    RoutingUnavailable,
    bootstrap_policy,
    compute_policy,
    generation_request,
    parse_benchmark_page,
    popularity_and_growth,
    quote_generation,
    select_model,
)
from tsu.openrouter_stats import StatsUnavailable

VEO = {
    "id": "google/veo-3.1-lite",
    "canonical_slug": "google/veo-3.1-lite-20260331",
    "created": 1_700_000_000,
    "supported_resolutions": ["720p", "1080p"],
    "supported_aspect_ratios": ["16:9", "9:16"],
    "supported_durations": [8, 4, 6],
    "generate_audio": True,
    "pricing_skus": {"duration_seconds_with_audio": 0.08},
}
WAN = {
    "id": "alibaba/wan-3.0",
    "canonical_slug": "alibaba/wan-3.0-20260824",
    "created": 1_780_000_000,
    "supported_resolutions": ["480p", "720p", "1080p"],
    "supported_aspect_ratios": ["16:9", "9:16"],
    "supported_durations": list(range(2, 31)),
    "generate_audio": True,
    "pricing_skus": {"duration_seconds_1080p": 0.2},
}
FLUX = {
    "id": "black-forest-labs/flux-3-1-video",
    "canonical_slug": "black-forest-labs/flux-3-1-video-20261209",
    "created": 1_796_000_000,
    "supported_resolutions": ["720p", "1080p", "2K", "4K"],
    "supported_aspect_ratios": ["16:9", "9:16"],
    "supported_durations": list(range(5, 21)),
    "generate_audio": True,
    "pricing_skus": {"cents_per_second_output_high_1080p": 22},
}
HEYGEN = {
    "id": "heygen/heygen-video-1",
    "canonical_slug": "heygen/heygen-video-1-20260930",
    "created": 1_790_000_000,
    "supported_resolutions": ["480p", "768p", "1080p", "2K"],
    "supported_aspect_ratios": ["21:9", "16:9", "9:16"],
    "supported_durations": list(range(5, 31)),
    "generate_audio": True,
    "pricing_skus": {"duration_seconds_1080p": 0.075},
}
MUSE = {
    "id": "meta/muse-video-2",
    "canonical_slug": "meta/muse-video-2-20261216",
    "created": 1_797_000_000,
    "supported_resolutions": ["720p"],
    "supported_aspect_ratios": ["16:9", "9:16"],
    "supported_durations": list(range(4, 31)),
    "generate_audio": True,
    "pricing_skus": {"video_output_seconds_720p": 0.08},
}
SEEDANCE = {
    "id": "bytedance/seedance-2.5",
    "canonical_slug": "bytedance/seedance-2.5-20260807",
    "created": 1_780_000_000,
    "supported_resolutions": ["480p", "720p", "1080p"],
    "supported_aspect_ratios": ["16:9", "9:16"],
    "supported_durations": list(range(4, 31)),
    "generate_audio": True,
    "pricing_skus": {"video_tokens": 0.0000107},
}
RETIRED = {**VEO, "id": "google/retired", "expiration_date": "2026-01-01"}


def test_quotes_are_exact_per_sku_unit():
    assert quote_generation(VEO) == Decimal("0.640000")
    assert quote_generation(WAN) == Decimal("1.600000")
    assert quote_generation(FLUX) == Decimal("1.760000")
    assert quote_generation(HEYGEN) == Decimal("0.600000")
    # 1920*1080*8*24/1024 = 388800 tokens at the catalogue token price.
    assert quote_generation(SEEDANCE) == Decimal("4.160160")
    assert quote_generation(MUSE) is None  # 720p-only: not eligible for the plan
    assert quote_generation(RETIRED) is None


def test_generation_request_shapes_provider_bodies():
    assert generation_request("google/veo-3.1-lite")["generate_audio"] is True
    heygen = generation_request("heygen/heygen-video-1")
    assert "generate_audio" not in heygen and heygen["resolution"] == "1080p"
    flux = generation_request("black-forest-labs/flux-3-1-video")
    assert flux["quality"] == "high" and flux["generate_audio"] is True


def test_popularity_is_log_scaled_and_growth_capped():
    stats = {
        "a": {"weekly": 1000, "daily": {f"2026-12-{day:02d}": 142 for day in range(11, 18)}},
        "b": {"weekly": 100, "daily": {f"2026-12-{day:02d}": 14 for day in range(11, 18)}},
        "c": {"weekly": 10, "daily": {f"2026-12-{day:02d}": 1 for day in range(11, 18)}},
        "d": {
            "weekly": 700,
            "daily": {
                **{f"2026-12-{day:02d}": 10 for day in range(11, 17)},
                "2026-12-17": 640,
            },
        },
    }
    popularity, growth = popularity_and_growth(stats)
    assert popularity["a"] > popularity["b"] > popularity["c"]
    assert popularity["c"] == 0.0 and popularity["a"] == 1.0
    assert growth["d"] == 1.0  # a tenfold spike saturates the capped bonus
    assert growth["a"] == 0.5  # a flat week stays neutral
    empty_popularity, empty_growth = popularity_and_growth({})
    assert empty_popularity == {} and empty_growth == {}


BENCHMARK_CHUNK = (
    '<html>self.__next_f.push([1,"...\\"id\\":\\"alibaba/wan-3.0-20260824:https://model-assets'
    '.openrouter.ai/x/y/original-0.mp4\\",\\"asset\\":{...},\\"costUsd\\":0.68,'
    '\\"durationMs\\":5000,\\"score\\":{\\"score\\":5,\\"total\\":5,\\"checks\\":[]}..."])</html>'
)


def test_benchmark_page_parsing_reads_scored_cells():
    scores = parse_benchmark_page(BENCHMARK_CHUNK)
    assert scores == {"alibaba/wan-3.0-20260824": 1.0}
    with pytest.raises(RoutingUnavailable):
        parse_benchmark_page("<html>no results</html>")


def test_compute_policy_ranks_per_scene_with_price_tie_break():
    catalogue = {m["id"]: m for m in (VEO, WAN, FLUX, HEYGEN)}
    stats = {
        "google/veo-3.1-lite-20260331": {
            "weekly": 60000,
            "daily": {f"2026-12-{day:02d}": 8500 for day in range(11, 18)},
        },
        "alibaba/wan-3.0-20260824": {
            "weekly": 70000,
            "daily": {f"2026-12-{day:02d}": 10000 for day in range(11, 18)},
        },
        "heygen/heygen-video-1-20260930": {
            "weekly": 30000,
            "daily": {f"2026-12-{day:02d}": 4300 for day in range(11, 18)},
        },
    }
    pages = {
        "glass-of-water": {"google/veo-3.1-lite-20260331": 1.0, "alibaba/wan-3.0-20260824": 0.8},
        "domino-run": {"google/veo-3.1-lite-20260331": 0.4, "alibaba/wan-3.0-20260824": 1.0},
        "continuous-shot": {"google/veo-3.1-lite-20260331": 0.83, "alibaba/wan-3.0-20260824": 0.83},
    }
    now = datetime(2026, 12, 18, tzinfo=UTC)
    policy = compute_policy(catalogue, stats, pages, now)
    assert policy["scene_routes"]["mechanism"] == "alibaba/wan-3.0"
    assert policy["scene_routes"]["fluid"] == "google/veo-3.1-lite"
    assert policy["prices_usd_8s"]["alibaba/wan-3.0"] == "1.600000"
    assert policy["benchmark_coverage"] == {
        "glass-of-water": True,
        "domino-run": True,
        "continuous-shot": True,
    }
    # Missing benchmark coverage keeps every model at the neutral 0.5.
    neutral = compute_policy(catalogue, stats, {page: {} for page in pages}, now)
    assert neutral["scene_routes"]["fluid"] == "alibaba/wan-3.0"  # popularity wins ties


def test_select_model_respects_ceilings_validation_and_falls_back_deterministically():
    catalogue = {m["id"]: m for m in (VEO, WAN, HEYGEN)}
    policy = bootstrap_policy()
    assert policy["scene_routes"]["mechanism"] == "alibaba/wan-3.0"
    assert policy["validated_models"] == ["google/veo-3.1-lite", "alibaba/wan-3.0"]
    chosen = select_model(policy, "mechanism", catalogue, "0.70")
    assert chosen["model"] == "alibaba/wan-3.0"  # its own route ceiling applies
    assert chosen["quote_usd"] == "1.600000"
    assert chosen["policy_bootstrap"] is True
    # Without the Wan route ceiling the 0.70 default ceiling excludes it, and the
    # champion route ("other") is not in the catalogue: no validated model is
    # affordable, so the selection stops honestly.
    without_ceiling = {**policy, "route_ceilings": {}}
    with pytest.raises(RoutingUnavailable):
        select_model(without_ceiling, "mechanism", {m["id"]: m for m in (WAN, HEYGEN)}, "0.70")
    # An unvalidated high scorer is never selected, even when affordable.
    unvalidated = {
        **policy,
        "scene_routes": {**policy["scene_routes"], "other": HEYGEN["id"]},
        "ranking": {**policy["ranking"], "other": [HEYGEN["id"], VEO["id"]]},
    }
    pick = select_model(unvalidated, "other", catalogue, "2.00")
    assert pick["model"] == "google/veo-3.1-lite"
    assert pick["reason"][HEYGEN["id"]] == "not_validated_yet"
    # Unknown scene labels route through the default route.
    assert select_model(policy, "strange", catalogue, "0.70")["model"] == "google/veo-3.1-lite"
    # Nothing affordable at all stops honestly instead of inventing a choice.
    expensive = {m["id"]: {**m, "pricing_skus": {"duration_seconds_with_audio": 5}}
                 for m in (VEO, WAN)}
    with pytest.raises(RoutingUnavailable):
        select_model(policy, "other", expensive, "0.70")


def test_monthly_headroom_downgrades_instead_of_starving_late_month():
    catalogue = {m["id"]: m for m in (VEO, WAN, HEYGEN)}
    policy = bootstrap_policy()
    # Month start: 45 USD left over 30 days fits the 1.60 Wan route comfortably.
    start = select_model(
        policy, "mechanism", catalogue, "0.70",
        monthly_headroom=Decimal("45"), days_left=30, floor_quote=Decimal("0.64"),
    )
    assert start["model"] == "alibaba/wan-3.0"
    # Late month: only 3.40 USD left for four days; Wan would starve the cap.
    late = select_model(
        policy, "mechanism", catalogue, "0.70",
        monthly_headroom=Decimal("3.40"), days_left=4, floor_quote=Decimal("0.64"),
    )
    assert late["model"] == "google/veo-3.1-lite"
    assert "cannot_floor" in late["reason"]["alibaba/wan-3.0"]
    # No headroom information keeps the pure quality ranking untouched.
    plain = select_model(policy, "mechanism", catalogue, "0.70")
    assert plain["model"] == "alibaba/wan-3.0"
    # A wrongly inflated floor (an unaffordable score winner) vetoes the whole
    # walk, but the cheapest-validated fallback then rescues the day with the
    # champion — the layered defense the first live run demonstrated.
    rescued = select_model(
        policy, "mechanism", catalogue, "0.70",
        monthly_headroom=Decimal("19.86"), days_left=15, floor_quote=Decimal("1.76"),
    )
    assert rescued["model"] == "google/veo-3.1-lite"
    assert "fallback_cheapest" in rescued["reason"]["google/veo-3.1-lite"]
    assert "cannot_floor" in str(rescued["reason"].get("alibaba/wan-3.0"))


class FakeResponse:
    def __init__(self, payload, status=200, text=None):
        self._payload, self.status_code, self._text = payload, status, text or ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP error")

    def json(self):
        return self._payload

    @property
    def text(self):
        return self._text


def test_refresh_policy_stores_a_new_policy(local_engine):
    from tsu.db import make_sessions
    from tsu.model_router import policy_from, refresh_policy

    catalogue = {"data": [VEO, WAN]}
    stats = {"data": [
        {"date": "2026-12-17 00:00:00", "model_permaslug": "google/veo-3.1-lite-20260331",
         "count": 8000},
        {"date": "2026-12-17 00:00:00", "model_permaslug": "alibaba/wan-3.0-20260824",
         "count": 12000},
        {"date": "2026-12-10 00:00:00", "model_permaslug": "old/outside-window", "count": 999},
        {"date": "2026-12-17 00:00:00", "model_permaslug": "bad-shape", "count": "x"},
    ]}

    def http_get(url, timeout=None):
        if "videos/models" in url:
            return FakeResponse(catalogue)
        if "rankings" in url:
            return FakeResponse(stats)
        return FakeResponse(None, text=BENCHMARK_CHUNK)

    result = refresh_policy(local_engine, http_get=http_get)
    assert result["refreshed"] is True
    with make_sessions(local_engine)() as db:
        policy = policy_from(db)
    assert policy["scene_routes"]["mechanism"] == "alibaba/wan-3.0"
    assert "bad-shape" not in policy["scores"]

    def failing_get(url, timeout=None):
        raise StatsUnavailable("down")

    kept = refresh_policy(local_engine, http_get=failing_get)
    assert kept["refreshed"] is False and "previous policy kept" in kept["reason"]
    with make_sessions(local_engine)() as db:
        assert policy_from(db)["scene_routes"] == policy["scene_routes"]


def test_scene_type_validator_maps_unknown_labels_to_other():
    from tsu.native_production import NativeProductionBrief

    base = {
        "concept": "A calm scene",
        "title": "Title",
        "description": "AI video for TechnoInno.",
        "hashtags": ["#calm"],
        "prompts": ["A detailed macro scene prompt well beyond thirty characters."],
        "localizations": {
            code: {"title": "Title", "description": "AI video for TechnoInno."}
            for code in ("en", "fr", "es", "it", "ru", "zh-CN")
        },
    }
    brief = NativeProductionBrief.model_validate({**base, "scene_type": "MECHANISM "})
    assert brief.scene_type == "mechanism"
    brief = NativeProductionBrief.model_validate({**base, "scene_type": "hoverboard"})
    assert brief.scene_type == "other"
    brief = NativeProductionBrief.model_validate(base)
    assert brief.scene_type == "other"
