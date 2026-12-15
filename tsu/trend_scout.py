"""Weekly YouTube trend research proposing owner-approved category candidates.

A Monday Beat task searches the satisfying niche on YouTube (Data API v3, free
quota), asks the creative model for structured findings and category candidates,
stores them for owner approval and freezes next week's performance-weighted
selection from the analytics table. Approved candidates join the category pool
automatically. The LLM call is paid, so it follows the durable budget rules:
reserve before submitting, settle exactly once, and never repeat an uncertain
paid call. Injected ``chat``/``fetch`` callables exist for tests and local runs
and bypass financial mutations deliberately.
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import requests
from pydantic import ValidationError, field_validator
from sqlalchemy import select

from tsu.categories import TROPE_BLACKLIST
from tsu.config import Settings
from tsu.content_pool import WEIGHTS_KEY, compute_weights, curated_cards
from tsu.contracts import StrictModel
from tsu.db import make_sessions
from tsu.models import Alert, Concept, SystemSetting, TrendCandidate, TrendReport, utcnow
from tsu.openrouter import OpenRouter, ProviderError
from tsu.performance import report as performance_report
from tsu.pilot import CREATIVE_REASONING

SEARCH_ENDPOINT = "https://www.googleapis.com/youtube/v3/search"
VIDEOS_ENDPOINT = "https://www.googleapis.com/youtube/v3/videos"
SEARCH_QUERIES = (
    "oddly satisfying",
    "satisfying cleaning",
    "satisfying garden transformation",
)
CANDIDATE_LIMIT = 5
SEED_LIMIT = 10
ALLOWANCE = Decimal("0.05")
# Mirrors the validated creative-model price caps in workflow.JobProducer.
CREATIVE_PRICE_CAPS = ("0.825", "4.125")
MAX_TOKENS = 4000
MIN_SEED_LENGTH = 10
MAX_SEED_LENGTH = 300
MAX_DESCRIPTION_LENGTH = 600
HISTORY_WEEKS = 12
STAGE_KEY = "trend_scout_calls"


class CandidateCard(StrictModel):
    category_key: str
    description: str
    seeds: list[str]
    rationale: str

    @field_validator("category_key")
    @classmethod
    def lowercase_key(cls, value):
        if not value.isascii() or not all(c.islower() or c == "_" for c in value):
            raise ValueError("Category keys are lowercase letters and underscores only")
        return value

    @field_validator("description")
    @classmethod
    def bounded_description(cls, value):
        if not MIN_SEED_LENGTH <= len(value) <= MAX_DESCRIPTION_LENGTH:
            raise ValueError("Description must be 10 to 600 characters")
        return value

    @field_validator("seeds")
    @classmethod
    def bounded_seeds(cls, value):
        if not 2 <= len(value) <= SEED_LIMIT:
            raise ValueError("Provide at least two seed ideas")
        if any(not MIN_SEED_LENGTH <= len(seed) <= MAX_SEED_LENGTH for seed in value):
            raise ValueError("Each seed idea must be 10 to 300 characters")
        return value


class TrendBrief(StrictModel):
    rising_formats: list[str]
    saturated_formats: list[str]
    category_candidates: list[CandidateCard]
    notes: str = ""


def fetch_youtube_trends(api_key: str, published_after: str, http_get=None) -> list[dict]:
    """Top recent view-ranked videos per niche query, with statistics."""
    http_get = http_get or requests.get
    evidence = []
    for query in SEARCH_QUERIES:
        search = http_get(
            SEARCH_ENDPOINT,
            params={
                "part": "snippet",
                "type": "video",
                "order": "viewCount",
                "publishedAfter": published_after,
                "maxResults": 15,
                "q": query,
                "key": api_key,
            },
            timeout=(10, 30),
        )
        search.raise_for_status()
        video_ids = [
            item["id"]["videoId"]
            for item in search.json().get("items", [])
            if item.get("id", {}).get("videoId")
        ]
        if not video_ids:
            continue
        listing = http_get(
            VIDEOS_ENDPOINT,
            params={"part": "snippet,statistics", "id": ",".join(video_ids), "key": api_key},
            timeout=(10, 30),
        )
        listing.raise_for_status()
        for item in listing.json().get("items", []):
            snippet, statistics = item.get("snippet", {}), item.get("statistics", {})
            evidence.append(
                {
                    "video_id": item.get("id"),
                    "title": snippet.get("title", ""),
                    "channel": snippet.get("channelTitle", ""),
                    "view_count": int(statistics.get("viewCount", 0) or 0),
                    "like_count": int(statistics.get("likeCount", 0) or 0),
                    "query": query,
                }
            )
    return evidence


def research_prompt(evidence: list[dict], pool_keys: list[str], recent_concepts: list[str]) -> str:
    data = json.dumps(evidence, ensure_ascii=False)
    return (
        "You are the weekly trend scout for the TechnoInno satisfying-video channel "
        "(YouTube Shorts, 9:16, macro cinematography, no people, no readable text). "
        "Below are the most viewed recent videos (last 30 days) in the satisfying niche, "
        "fetched from the YouTube Data API. "
        "1) Identify RISING formats (trending up) and SATURATED formats (overdone, likely to "
        "underperform). Base this only on the data and your general knowledge of short-form "
        "satisfying content; never copy a specific channel's concept. "
        f"2) Propose 2 to {CANDIDATE_LIMIT} NEW category candidates that fit our brand and "
        "are not close to the existing pool. Category keys are lowercase snake_case and must "
        f"not already be in this pool: {json.dumps(pool_keys)}. Each candidate needs a short "
        f"description and {2}-{SEED_LIMIT} concrete seed ideas: one specific scene each, "
        "realistic physics, no people, no readable text, macro or close cinematic framing. "
        "Never use these banned overused tropes in any seed: "
        + "; ".join(TROPE_BLACKLIST)
        + ". Avoid recent concepts already produced: "
        + json.dumps(recent_concepts, ensure_ascii=False)
        + ". Fetched evidence JSON: "
        + data
    )


def _parsed_brief(content: str) -> TrendBrief | None:
    try:
        return TrendBrief.model_validate_json(content)
    except ValidationError:
        return None


def _record_stage(db, week: str, stage: str, state: str, content: str | None = None):
    setting = db.get(SystemSetting, STAGE_KEY)
    value = setting.value if setting else {}
    calls = value.get("calls", {})
    entry = {"state": state, "updated_at": utcnow().isoformat()}
    if content is not None:
        entry["content"] = content
    db.merge(SystemSetting(key=STAGE_KEY, value={**value, "calls": {**calls, stage: entry}}))


def weekly_brief(
    sessions, settings: Settings, provider, prompt: str, schema: dict, model: str, week: str, now
) -> TrendBrief:
    """Paid, durable research call: reserve, settle once, never repeat uncertainty."""
    from tsu.budget import reserve, settle

    stages = (f"trend-scout:{week}", f"trend-scout:{week}:retry2")
    for stage in stages:
        with sessions() as db:
            state = db.get(SystemSetting, STAGE_KEY)
            previous = (state.value if state else {}).get("calls", {}).get(stage)
            if previous and previous.get("state") == "submitting":
                raise ProviderError("An earlier paid trend call is uncertain; do not repeat")
            if previous and previous.get("state") == "done":
                content = previous["content"]
            else:
                with sessions.begin() as db:
                    reserve(db, settings, stage, model, "trend_scout", ALLOWANCE, now)
                    _record_stage(db, week, stage, "submitting")
                try:
                    result = provider.chat(
                        model,
                        [{"type": "text", "text": prompt}],
                        schema,
                        CREATIVE_PRICE_CAPS,
                        max_tokens=MAX_TOKENS,
                        reasoning=CREATIVE_REASONING,
                    )
                except ProviderError:
                    # Unknown cost: the reservation is retained for reconciliation.
                    raise
                with sessions.begin() as db:
                    settle(db, stage, result.cost, result.request_id, now)
                    _record_stage(db, week, stage, "done", content=result.content)
                if result.cost > ALLOWANCE:
                    raise ProviderError("Trend research cost exceeded its reservation")
                content = result.content
        brief = _parsed_brief(content)
        if brief is not None:
            return brief
    raise ProviderError("The weekly trend brief failed strict validation; owner review required")


def next_monday(day) -> object:
    days_ahead = (0 - day.weekday()) % 7
    return day + timedelta(days=days_ahead or 7)


def run_weekly(
    settings: Settings,
    engine,
    now: datetime | None = None,
    fetch=None,
    chat=None,
    force: bool = False,
) -> dict:
    """Run one weekly research cycle: fetch, synthesize, store, freeze weights."""
    sessions = make_sessions(engine)
    now = now or datetime.now(UTC)
    fetch = fetch or fetch_youtube_trends
    local_now = now.astimezone(ZoneInfo(settings.tz))
    week = local_now.strftime("%G-W%V")
    api_key = settings.youtube_data_api_key.get_secret_value()
    with sessions() as db:
        if not force and local_now.weekday() != 0 and db.get(SystemSetting, WEIGHTS_KEY):
            return {"week": week, "skipped": "not-monday"}
    if not api_key:
        return {"week": week, "skipped": "no-youtube-data-api-key"}
    if not settings.gates()["generation_available"]:
        return {"week": week, "skipped": "generation-not-authorized"}

    published_after = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    evidence = fetch(api_key, published_after)
    with sessions() as db:
        pool_keys = [card["key"] for card in curated_cards()] + [
            candidate.category_key for candidate in db.scalars(select(TrendCandidate)).all()
        ]
        recent_concepts = list(
            db.scalars(select(Concept.name).order_by(Concept.created_at.desc()).limit(20))
        )
    prompt = research_prompt(evidence, pool_keys, recent_concepts)
    model = settings.creative_model
    schema = TrendBrief.model_json_schema()
    try:
        if chat is not None:
            brief = TrendBrief.model_validate_json(chat(model, prompt, schema))
        else:
            if sessions().bind.dialect.name != "postgresql":
                raise RuntimeError("Paid trend research requires PostgreSQL budget reservations")
            provider = OpenRouter(
                settings.openrouter_api_key.get_secret_value(), timeout=(10, 300)
            )
            brief = weekly_brief(
                sessions, settings, provider, prompt, schema, model, week, now
            )
    except ProviderError as error:
        with sessions.begin() as db:
            if not db.scalar(select(Alert).where(Alert.dedupe_key == f"trend-scout:{week}")):
                db.add(
                    Alert(
                        dedupe_key=f"trend-scout:{week}",
                        kind="trend_scout_attention",
                        message=f"Weekly trend research stopped for week {week}: {error}",
                    )
                )
        raise

    with sessions.begin() as db:
        report = TrendReport(
            week=week,
            report={
                "rising": brief.rising_formats,
                "saturated": brief.saturated_formats,
                "notes": brief.notes,
                "evidence": evidence[:40],
            },
        )
        db.add(report)
        db.flush()
        existing = set(pool_keys)
        stored = []
        decided = utcnow() if settings.trend_auto_approve else None
        if settings.trend_auto_approve:
            for pending in db.scalars(
                select(TrendCandidate).where(TrendCandidate.status == "proposed")
            ):
                pending.status, pending.decided_at = "approved", decided
        for card in brief.category_candidates:
            if card.category_key in existing:
                continue
            existing.add(card.category_key)
            db.add(
                TrendCandidate(
                    report_id=report.id,
                    category_key=card.category_key,
                    description=card.description,
                    seeds=card.seeds,
                    status="approved" if settings.trend_auto_approve else "proposed",
                    decided_at=decided,
                )
            )
            stored.append(card.category_key)

    summary = {"week": week, "stored_candidates": stored}
    weights = compute_weights(performance_report(settings, engine)["categories"])
    if weights:
        effective = next_monday(local_now.date()).isoformat()
        with sessions.begin() as db:
            setting = db.get(SystemSetting, WEIGHTS_KEY)
            value = setting.value if setting else {"history": []}
            history = [entry for entry in value.get("history", []) if entry]
            history = [entry for entry in history if entry.get("effective_from") != effective]
            history.append({"effective_from": effective, "weights": weights})
            db.merge(
                SystemSetting(
                    key=WEIGHTS_KEY,
                    value={"history": history[-HISTORY_WEEKS:], "updated_at": now.isoformat()},
                )
            )
        summary["weights_effective_from"] = effective
        summary["weights"] = weights
    else:
        summary["weights"] = {}

    ideas_directory = settings.data_root / "ideas"
    ideas_directory.mkdir(parents=True, exist_ok=True)
    (ideas_directory / f"trend-scout-{week}.md").write_text(
        markdown_report(report, summary), encoding="utf-8"
    )
    return summary


def markdown_report(report: TrendReport, summary: dict) -> str:
    lines = [
        f"# Trend Scout — {report.week}",
        "",
        "Recherche hebdomadaire YouTube (niche satisfying) ; les candidats de catégories",
        "attendent une approbation dans le studio avant de rejoindre le pool.",
        "",
        "## Formats montants",
        *[f"- {item}" for item in report.report.get("rising", [])],
        "",
        "## Formats saturés (à éviter)",
        *[f"- {item}" for item in report.report.get("saturated", [])],
        "",
        "## Poids de sélection de la semaine suivante",
        json.dumps(summary.get("weights", {}), ensure_ascii=False, indent=2),
        "",
        "## Notes du modèle créatif",
        report.report.get("notes", ""),
    ]
    return "\n".join(lines) + "\n"
