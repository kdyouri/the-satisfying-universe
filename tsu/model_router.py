"""Scene-aware video model routing from external OpenRouter signals only.

The router never reads channel view statistics. Its inputs are:
- the public video catalogue (capabilities and exact pricing SKUs),
- the public rankings snapshot (weekly request volume, growth),
- the public media benchmark pages (score per prompt, embedded in the page).

Outputs are a persisted weekly policy and a deterministic per-job selection
frozen into the job payload before any paid reservation. When a signal cannot
be read, its component stays neutral and the previous policy is kept: a
missing signal must never invent a winner. Advertised discounts are not
invented from partial data — reservations always use the catalogue SKU price,
so a real discount can only lower the settled amount.
"""

import math
import re
from datetime import UTC, datetime
from decimal import Decimal

import requests

POLICY_KEY = "video_model_routing"
POLICY_VERSION = 1
SECONDS = 8
NOVELTY_DAYS = 45
GROWTH_CAP = 0.5
BENCHMARK_MAX_BYTES = 2 * 1024 * 1024
CATALOGUE_URL = "https://openrouter.ai/api/v1/videos/models"
RANKINGS_URL = "https://openrouter.ai/api/frontend/v1/rankings/models"
BENCHMARK_URL = "https://openrouter.ai/benchmarks/media/videos/{page}"
BENCHMARK_PAGES = ("glass-of-water", "domino-run", "continuous-shot")
# Which public prompts represent each scene type, and how much each counts.
SCENE_BENCHMARKS = {
    "fluid": {"glass-of-water": 1.0},
    "mechanism": {"domino-run": 1.0},
    "world": {"continuous-shot": 0.6, "glass-of-water": 0.4},
    "animal": {"continuous-shot": 1.0},
    "transformation": {"glass-of-water": 0.5, "domino-run": 0.5},
    "other": {"glass-of-water": 0.4, "domino-run": 0.3, "continuous-shot": 0.3},
}
SCENE_TYPES = tuple(SCENE_BENCHMARKS)
WEIGHTS = {"benchmark": 0.5, "popularity": 0.3, "growth": 0.1, "novelty": 0.1}
# Owner-approved bootstrap routes, used until the first weekly refresh lands.
BOOTSTRAP_ROUTES = {
    "fluid": "google/veo-3.1-lite",
    "mechanism": "alibaba/wan-3.0",
    "world": "google/veo-3.1-lite",
    "animal": "alibaba/wan-3.0",
    "transformation": "google/veo-3.1-lite",
    "other": "google/veo-3.1-lite",
}
# Higher generation ceilings are owner policy decisions, not router choices.
ROUTE_CEILINGS = {"alibaba/wan-3.0": "1.70"}
# Only models whose adapter has passed a capped technical validation may serve
# a real job. Wan is admitted because its failure mode is safe: the technical
# gate blocks publication and the price ceiling bounds the attempt. Any other
# model stays out until the owner extends this list explicitly.
VALIDATED_MODELS = ("google/veo-3.1-lite", "alibaba/wan-3.0")

# Benchmark pages embed the results as escaped JSON inside the SSR payload. The
# escape depth varies between cells, so every quote accepts one or two backslashes.
_CELL = re.compile(
    r'\\{1,2}"id\\{1,2}":\\{1,2}"(?P<slug>[a-z0-9._/-]+):https://model-assets'
    r'.{0,3000}?\\{1,2}"costUsd\\{1,2}":(?P<cost>[0-9.]+)'
    r'.{0,240}?\\{1,2}"score\\{1,2}":\{\\{1,2}"score\\{1,2}":(?P<score>\d+)'
    r',\\{1,2}"total\\{1,2}":(?P<total>\d+)',
    re.S,
)


class RoutingUnavailable(RuntimeError):
    """A signal could not be read; the caller keeps the previous policy."""


def parse_benchmark_page(html: str) -> dict[str, float]:
    """Extract {canonical_slug: score_ratio} from one benchmark page."""
    if len(html) > BENCHMARK_MAX_BYTES:
        raise RoutingUnavailable("benchmark page exceeds the size limit")
    found: dict[str, float] = {}
    # Anchor every attempt at its own id position: a single lazy finditer can
    # swallow the next cell when a gap window reaches past it.
    for id_match in re.finditer(r'\\{1,2}"id\\{1,2}":\\{1,2}"', html):
        cell = _CELL.match(html, id_match.start())
        if cell is None:
            continue
        slug = cell.group("slug")
        total = int(cell.group("total"))
        if not slug or total <= 0:
            continue
        ratio = int(cell.group("score")) / total
        if slug not in found or ratio > found[slug]:
            found[slug] = ratio
    if not found:
        raise RoutingUnavailable("benchmark page contained no readable results")
    return found


def fetch_benchmarks(http_get=None):
    """One snapshot per prompt page; an unreadable page stays empty, never guessed."""
    http_get = http_get or requests.get
    results = {}
    for page in BENCHMARK_PAGES:
        try:
            response = http_get(BENCHMARK_URL.format(page=page), timeout=(10, 60))
            response.raise_for_status()
            results[page] = parse_benchmark_page(response.text)
        except Exception:  # noqa: BLE001 - one unreadable page must stay neutral
            results[page] = {}
    return results


def eligible(entry, seconds=SECONDS):
    if not isinstance(entry, dict) or entry.get("expiration_date"):
        return False
    return (
        seconds in (entry.get("supported_durations") or [])
        and "1080p" in (entry.get("supported_resolutions") or [])
        and "9:16" in (entry.get("supported_aspect_ratios") or [])
        and entry.get("generate_audio") is True
    )


def quote_generation(entry, seconds=SECONDS):
    """Exact quote for one with-audio 1080p generation from the catalogue SKUs.

    Units come from the SKU name, never from a magnitude guess: the
    duration_seconds_* SKUs are USD per second, the cents_per_second_* SKUs
    are cents, and the video_tokens SKUs are dollars per million-video-token
    fraction as published.
    """
    if not eligible(entry, seconds):
        return None
    skus = entry.get("pricing_skus") or {}
    for key in ("duration_seconds_with_audio", "duration_seconds_1080p"):
        rate = skus.get(key)
        if rate is not None:
            return (Decimal(str(rate)) * seconds).quantize(Decimal("0.000001"))
    for key in ("cents_per_second_output_high_1080p", "cents_per_second_output_1080p"):
        cents = skus.get(key)
        if cents is not None:
            return (Decimal(str(cents)) / Decimal(100) * seconds).quantize(Decimal("0.000001"))
    tokens = skus.get("video_tokens")
    if tokens is not None:
        # Seedance bills per video token: height*width*duration*24/1024 tokens.
        count = Decimal(1920 * 1080 * seconds * 24) / Decimal(1024)
        return (Decimal(str(tokens)) * count).quantize(Decimal("0.000001"))
    return None


def novelty_score(entry, now):
    created = entry.get("created")
    if not isinstance(created, (int, float)):
        return 0.0
    age_days = max(0.0, (now.timestamp() - created) / 86400)
    return max(0.0, 1.0 - age_days / NOVELTY_DAYS)


def popularity_and_growth(stats):
    """Log-scaled weekly popularity and capped day-over-week growth, both 0..1."""
    if not stats:
        return {}, {}
    weekly = [entry["weekly"] for entry in stats.values()]
    low, high = max(1, min(weekly)), max(2, max(weekly))
    if high == low:
        popularity = {slug: 0.5 for slug in stats}
    else:
        popularity = {
            slug: (math.log(entry["weekly"]) - math.log(low)) / (math.log(high) - math.log(low))
            for slug, entry in stats.items()
        }
    growth = {}
    for slug, entry in stats.items():
        days = sorted(entry["daily"])
        if len(days) < 2:
            growth[slug] = 0.5
            continue
        latest = entry["daily"][days[-1]]
        earlier = [entry["daily"][day] for day in days[:-1]]
        average = sum(earlier) / len(earlier)
        if average <= 0:
            growth[slug] = 1.0 if latest > 0 else 0.5
            continue
        ratio = (latest / average - 1) / GROWTH_CAP
        growth[slug] = min(1.0, max(0.0, 0.5 + ratio / 2))
    return popularity, growth


def _scene_benchmark(entry, scene_type, pages_scores):
    weights = SCENE_BENCHMARKS.get(scene_type or "other", SCENE_BENCHMARKS["other"])
    slug = entry.get("canonical_slug") or entry.get("id")
    total_weight = 0.0
    total = 0.0
    for page, weight in weights.items():
        scores = pages_scores.get(page) or {}
        total_weight += weight
        total += weight * scores.get(slug, 0.5)
    return total / total_weight if total_weight else 0.5


def score_model(entry, scene_type, pages_scores, popularity, growth, now):
    benchmark = _scene_benchmark(entry, scene_type, pages_scores)
    slug = entry.get("canonical_slug") or ""
    pop = popularity.get(slug, 0.5)
    gro = growth.get(slug, 0.5)
    nov = novelty_score(entry, now)
    total = (
        WEIGHTS["benchmark"] * benchmark
        + WEIGHTS["popularity"] * pop
        + WEIGHTS["growth"] * gro
        + WEIGHTS["novelty"] * nov
    )
    return {
        "benchmark": round(benchmark, 4),
        "popularity": round(pop, 4),
        "growth": round(gro, 4),
        "novelty": round(nov, 4),
        "total": round(total, 4),
    }


def compute_policy(catalogue, stats, pages_scores, now, validated=None):
    """Rank eligible models per scene; the best score wins, price breaks ties."""
    validated = list(validated) if validated else list(VALIDATED_MODELS)
    popularity, growth = popularity_and_growth(stats)
    candidates = []
    for model_id, entry in catalogue.items():
        price = quote_generation(entry)
        if price is not None:
            candidates.append((model_id, entry, price))
    if not candidates:
        raise RoutingUnavailable("no eligible video model in the catalogue")
    routes = {}
    ranking = {}
    scored = {}
    for scene_type in SCENE_TYPES:
        ranked = []
        for model_id, entry, price in candidates:
            points = score_model(entry, scene_type, pages_scores, popularity, growth, now)
            scored.setdefault(model_id, {})[scene_type] = points
            ranked.append((points["total"], -price, model_id))
        ranked.sort(key=lambda item: (-item[0], item[1], item[2]))
        routes[scene_type] = ranked[0][2]
        ranking[scene_type] = [item[2] for item in ranked]
    return {
        "version": POLICY_VERSION,
        "updated_at": now.isoformat(),
        "weights": WEIGHTS,
        "scene_routes": routes,
        "ranking": ranking,
        "route_ceilings": dict(ROUTE_CEILINGS),
        "validated_models": list(validated),
        "scores": scored,
        "prices_usd_8s": {model_id: str(price) for model_id, _entry, price in candidates},
        "benchmark_coverage": {page: bool(pages_scores.get(page)) for page in BENCHMARK_PAGES},
        "popularity_window_days": 7,
    }


def bootstrap_policy(now=None):
    now = now or datetime.now(UTC)
    routes = dict(BOOTSTRAP_ROUTES)
    champion = routes["other"]
    ranking = {}
    for scene_type in SCENE_TYPES:
        ranking[scene_type] = [routes[scene_type]] + (
            [champion] if routes[scene_type] != champion else []
        )
    return {
        "version": POLICY_VERSION,
        "updated_at": now.isoformat(),
        "bootstrap": True,
        "weights": WEIGHTS,
        "scene_routes": routes,
        "ranking": ranking,
        "route_ceilings": dict(ROUTE_CEILINGS),
        "validated_models": list(VALIDATED_MODELS),
    }


def generation_request(model_id, seconds=SECONDS):
    """Per-model provider body: some models reject the audio flag they imply."""
    params = {"duration": seconds, "resolution": "1080p", "aspect_ratio": "9:16"}
    if model_id.startswith("black-forest-labs/flux-3-1"):
        params["quality"] = "high"
    if not model_id.startswith("heygen/") and not model_id.startswith("meta/muse"):
        params["generate_audio"] = True
    return params


def select_model(
    policy,
    scene_type,
    catalogue,
    default_ceiling,
    monthly_headroom=None,
    days_left=None,
    floor_quote=None,
):
    """Deterministic selection with an auditable reason; never invents a model.

    The walk follows the policy's own ranking for the scene, then the champion
    route, and only as a last resort the cheapest eligible model. Every
    candidate must be on the policy's validated list — an attractive score
    never sends a real job to an unproven adapter. A model whose verified
    quote exceeds its ceiling is skipped with a recorded reason. When the
    caller supplies monthly headroom, a costly route is only allowed while
    the month could still be completed at the champion's price — otherwise
    the selection downgrades instead of letting a late-month job hit the cap
    and produce nothing.
    """
    scene_type = scene_type if scene_type in SCENE_TYPES else "other"
    validated = policy.get("validated_models") or list(VALIDATED_MODELS)
    ranking = policy.get("ranking") or {}
    routes = policy.get("scene_routes") or BOOTSTRAP_ROUTES
    if not ranking:
        champion = routes.get("other")
        ranking = {
            scene: [routes.get(scene)] + ([champion] if routes.get(scene) != champion else [])
            for scene in SCENE_TYPES
        }
    ceilings = policy.get("route_ceilings") or {}
    catalogue = catalogue or {}
    order = []
    for model in [*ranking.get(scene_type, []), routes.get("other")]:
        if model and model not in order:
            order.append(model)
    chosen = None
    reason = {}
    for model_id in order:
        if model_id not in validated:
            reason[model_id] = "not_validated_yet"
            continue
        entry = catalogue.get(model_id)
        price = quote_generation(entry) if entry else None
        if price is None:
            reason[model_id] = "not_eligible_or_unquoted"
            continue
        ceiling = Decimal(ceilings.get(model_id) or default_ceiling)
        if price > ceiling:
            reason[model_id] = f"quote_{price}_above_ceiling_{ceiling}"
            continue
        if (
            monthly_headroom is not None
            and floor_quote is not None
            and days_left
            and price + floor_quote * max(0, days_left - 1) > monthly_headroom
        ):
            reason[model_id] = (
                f"monthly_headroom_{monthly_headroom}_cannot_floor_"
                f"{floor_quote}_for_{days_left}_days"
            )
            continue
        chosen = model_id
        reason[model_id] = f"selected_quote_{price}_ceiling_{ceiling}"
        break
    if chosen is None:
        # Last resort only: the cheapest validated eligible model inside the
        # default ceiling. An unvalidated model is never a fallback.
        affordable = []
        for model_id, entry in catalogue.items():
            if model_id not in validated:
                continue
            price = quote_generation(entry)
            if price is not None and price <= Decimal(default_ceiling):
                affordable.append((price, model_id))
        if affordable:
            affordable.sort()
            chosen = affordable[0][1]
            reason[chosen] = f"fallback_cheapest_quote_{affordable[0][0]}"
    if chosen is None:
        raise RoutingUnavailable("no affordable validated model for this scene")
    return {
        "model": chosen,
        "scene_type": scene_type,
        "quote_usd": str(quote_generation(catalogue[chosen])),
        "reason": reason,
        "policy_updated_at": policy.get("updated_at"),
        "policy_bootstrap": bool(policy.get("bootstrap")),
    }


def refresh_policy(engine, http_get=None, now=None):
    """Weekly refresh; on any signal failure the previous policy stays in force."""
    from tsu.openrouter_stats import StatsUnavailable, fetch_weekly_video_requests

    now = now or datetime.now(UTC)
    http_get = http_get or requests.get
    from tsu.db import make_sessions
    from tsu.models import SystemSetting

    previous_validated = None
    sessions = make_sessions(engine)
    with sessions() as db:
        stored = db.get(SystemSetting, POLICY_KEY)
        if stored and isinstance(stored.value, dict):
            current = stored.value.get("current") or {}
            previous_validated = current.get("validated_models")
    try:
        catalogue_response = http_get(CATALOGUE_URL, timeout=(10, 60))
        catalogue_response.raise_for_status()
        catalogue_raw = catalogue_response.json().get("data") or []
        catalogue = {entry["id"]: entry for entry in catalogue_raw if isinstance(entry, dict)}
        stats = fetch_weekly_video_requests(http_get=http_get, now=now)
        pages_scores = fetch_benchmarks(http_get=http_get)
        policy = compute_policy(catalogue, stats, pages_scores, now, previous_validated)
    except (
        StatsUnavailable,
        RoutingUnavailable,
        requests.RequestException,
        ValueError,
        KeyError,
    ):
        return {"refreshed": False, "reason": "signals_unavailable; previous policy kept"}
    result = store_policy(engine, policy, now)
    return {"refreshed": True, **result}


def store_policy(engine, policy, now=None):
    from tsu.db import make_sessions
    from tsu.models import SystemSetting

    now = now or datetime.now(UTC)
    sessions = make_sessions(engine)
    with sessions.begin() as db:
        existing = db.get(SystemSetting, POLICY_KEY)
        history = (existing.value.get("history", []) if existing else [])[-11:]
        history.append({"saved_at": now.isoformat(), "policy": policy})
        db.merge(SystemSetting(key=POLICY_KEY, value={"current": policy, "history": history}))
    return {"saved": True, "scene_routes": policy["scene_routes"]}


def policy_from(db):
    from tsu.models import SystemSetting

    stored = db.get(SystemSetting, POLICY_KEY)
    if stored and isinstance(stored.value, dict) and stored.value.get("current"):
        return stored.value["current"]
    return bootstrap_policy()
