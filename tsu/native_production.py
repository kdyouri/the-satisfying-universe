"""One provider output with native audio; the published master is the untouched download."""

import hashlib
import json
import shutil
from datetime import timedelta
from decimal import Decimal

from pydantic import Field, field_validator
from sqlalchemy import select

from tsu.budget import BudgetBlocked
from tsu.media import inspect_final
from tsu.model_router import SCENE_TYPES
from tsu.models import Concept, ProductionJob, utcnow
from tsu.native_profile import (
    MAX_GENERATION_USD,
    MODEL,
    SECONDS,
    generation_parameters,
    native_profile,
    quality_review_skipped,
)
from tsu.openrouter import usd
from tsu.pilot import MODELS
from tsu.workflow import JobProducer, ProductionBrief


class NativeProductionBrief(ProductionBrief):
    prompts: list[str] = Field(min_length=1, max_length=1)
    sound_plan: None = None
    scene_type: str = "other"

    @field_validator("scene_type")
    @classmethod
    def known_scene(cls, value: str) -> str:
        normalized = (value or "").strip().lower()
        # An unknown label routes to the default scene instead of failing a
        # settled paid creative call.
        return normalized if normalized in SCENE_TYPES else "other"


class NativeJobProducer(JobProducer):
    brief_schema = NativeProductionBrief
    expected_models = {**MODELS, "video_model": MODEL}

    def __init__(self, settings, engine, provider, job_id, interval=20, polls=60):
        super().__init__(settings, engine, provider, job_id, interval=interval, polls=polls)
        with self.sessions() as db:
            profile = db.get(ProductionJob, job_id).payload.get("production_profile", {})
        # Historical jobs resume with their captured profile; new jobs capture the
        # current one. An empty or unversioned profile is a defect, not a default.
        if not isinstance(profile, dict) or not profile.get("version"):
            raise RuntimeError("Native jobs require their captured production profile")
        self.profile = profile
        self.seconds = profile.get("duration_seconds") or SECONDS
        self.max_generation_usd = profile.get("maximum_generation_usd") or MAX_GENERATION_USD
        self.skip_quality_review = quality_review_skipped(profile)
        # The scene router may override this per job after the creative brief;
        # the configured champion stays the fallback route.
        self.video_model = self.models["video_model"]
        self.catalogue_videos: dict = {}
        self.catalogue_texts: dict = {}

    def generation_parameters(self):
        return generation_parameters(self.seconds)

    def generation_request(self):
        from tsu.model_router import generation_request as shaped_request

        return shaped_request(self.video_model, self.seconds)

    def verify_catalogue(self):
        self.provider.verify_key()
        videos, models = self.provider.catalogues()
        self.catalogue_videos, self.catalogue_texts = videos, models
        video = videos.get(MODEL, {})
        if not (
            self.seconds in video.get("supported_durations", [])
            and "1080p" in video.get("supported_resolutions", [])
            and "9:16" in video.get("supported_aspect_ratios", [])
            and video.get("generate_audio") is True
            and not video.get("expiration_date")
        ):
            raise RuntimeError("The single-generation native-audio plan is unavailable")
        price = video.get("pricing_skus", {}).get("duration_seconds_with_audio")
        if price is None:
            raise RuntimeError("No verified 1080p native-audio price; stop before spending")
        self.clip_quote = usd(price) * self.seconds
        if not 0 < self.clip_quote <= Decimal(self.max_generation_usd):
            raise RuntimeError("Native generation price exceeds its reviewed ceiling")
        self.verify_text_catalogue(models)

    def prepare(self):
        if (
            not self.settings.spending_authorized
            or min(self.settings.daily_budget_usd, self.settings.monthly_budget_usd) <= 0
        ):
            raise BudgetBlocked("Owner spending authorization and positive budgets are required")
        if (self.directory / "operator-brief.json").exists():
            raise RuntimeError("Native jobs require their own captured structured brief")
        self.verify_catalogue()
        with self.sessions.begin() as db:
            job = self.job(db)
            recent = list(
                db.scalars(select(Concept.name).order_by(Concept.created_at.desc()).limit(20))
            )
            self.creative_instruction = job.payload.get("creative_instruction") or (
                "NATIVE_SINGLE_GENERATION: Create one original TechnoInno satisfying macro video. "
                "Theme: "
                + self.theme
                + ". Avoid recent concepts: "
                + json.dumps(recent, ensure_ascii=False)
                + ". "
                f"Exactly ONE continuous {self.seconds}-second 9:16 1080p scene generated in a "
                "single request, "
                "including synchronized native AI-generated environmental sound. Write exactly one "
                "detailed English video prompt describing both the visuals and coherent "
                "action sounds. "
                "Simple realistic physics, fixed macro camera, gentle light, action in the "
                "first second, "
                "natural ending. No cuts, transitions, assembly, music, speech, text, logos "
                "or watermarks. "
                "Specify audible material-appropriate sounds, e.g. individual water drops on "
                "impact or "
                "continuous flowing water; do not request a generic repeating sound bed. No "
                "people. "
                "Set scene_type to the one dominant visual mechanism of the scene, chosen "
                "exactly from: fluid (liquids, textures, mesmerizing motion), mechanism "
                "(gears, dominoes, precise chains of cause and effect), world (miniature or "
                "fantastical landscape), animal (an animal is the subject), transformation "
                "(cleaning, cutting, a visible before/after), other. "
                "Set sound_plan to null. No separate soundtrack or later editing is permitted. "
                "Write natural titles/descriptions in en, fr, es, it, ru and zh-CN; English "
                "base fields "
                "must exactly match en. Keep TechnoInno and disclose AI-generated video AND "
                "audio in "
                "every description. Use a concise accurate title with the main subject early, and "
                "1-2 subject keywords in each title/first description line. Supply 1-2 "
                "relevant subject "
                "hashtags in hashtags; no #viral/#fyp and no hashtags inside the prose. No "
                "invented "
                "claims. Critical requirement: the literal brand word TechnoInno and a clear "
                "statement that the video and audio are AI-generated must appear inside every "
                "one of the six descriptions, including zh-CN. Return only the strict JSON "
                "object."
            )
            job.payload = {
                **job.payload,
                "creative_instruction": self.creative_instruction,
                "production_profile": native_profile(),
                "quoted_generation_usd": str(self.clip_quote),
            }

    def post_brief(self, brief):
        """Route the video model, but only for profiles without the paid review.

        Historical v5/v6 jobs keep their captured model and policy on resume;
        routing is part of the v7 publication policy, not a global override.
        """
        if not self.skip_quality_review:
            return None
        return self.route_video_model(brief)

    def route_video_model(self, brief):
        """Freeze the scene-routed model into the job before any paid generation."""
        from zoneinfo import ZoneInfo

        from tsu.budget import exposure
        from tsu.model_router import policy_from, quote_generation, select_model

        with self.sessions() as db:
            policy = policy_from(db)
        headroom = None
        days_left = None
        floor_quote = None
        try:
            with self.sessions() as db:
                exposure_now = exposure(db, utcnow(), self.settings.tz)
                headroom = (
                    self.settings.monthly_budget_usd
                    - exposure_now["month_spent_usd"]
                    - exposure_now["reserved_usd"]
                )
                local_day = utcnow().astimezone(ZoneInfo(self.settings.tz)).date()
                month_end = (local_day.replace(day=28) + timedelta(days=4)).replace(day=1)
                days_left = (month_end - local_day).days + 1
                # The floor is the configured operational champion — never a
                # score winner that may itself be unaffordable or unvalidated.
                champion_entry = self.catalogue_videos.get(self.settings.video_model)
                floor_quote = quote_generation(champion_entry, self.seconds)
        except Exception:  # noqa: BLE001 - headroom is an optimization, not a gate
            headroom, floor_quote = None, None
        selection = select_model(
            policy,
            getattr(brief, "scene_type", "other"),
            self.catalogue_videos,
            self.max_generation_usd,
            monthly_headroom=headroom,
            days_left=days_left,
            floor_quote=floor_quote,
        )
        model_id = selection["model"]
        quote = quote_generation(self.catalogue_videos.get(model_id) or {}, self.seconds)
        if quote is None or quote <= 0:
            raise RuntimeError("The routed model has no verified with-audio 1080p price")
        ceiling = Decimal(
            (policy.get("route_ceilings") or {}).get(model_id) or self.max_generation_usd
        )
        if quote > ceiling:
            raise RuntimeError("The routed model's quote exceeds its ceiling")
        self.clip_quote = quote
        self.video_model = model_id
        with self.sessions.begin() as db:
            job = self.job(db)
            job.payload = {
                **job.payload,
                "selected_video_model": model_id,
                "scene_type": selection["scene_type"],
                "routing_reason": selection["reason"],
                "routing_policy_updated_at": selection["policy_updated_at"],
                "quoted_generation_usd": str(quote),
            }
        return selection

    def inspect_master(self, final):
        return inspect_final(final, require_audio=True, native_seconds=self.seconds)

    def render(self, clips, final, brief):
        if len(clips) != 1:
            raise RuntimeError("Native output requires exactly one source; assembly is prohibited")
        source = clips[0]
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        # Owner policy 2026-11-27: publish the provider download byte-identical; no
        # loudness leveling or any other local edit. A silent source still passes
        # through untouched for the technical inspection to reject downstream.
        shutil.copyfile(source, final)
        master = hashlib.sha256(final.read_bytes()).hexdigest()
        if master != digest:
            raise RuntimeError("The master must be byte-identical to the provider download")
        # Echo the job's captured profile so a resumed historical job keeps its own
        # recorded policy instead of silently adopting the current defaults.
        return {
            **self.profile,
            "source_sha256": digest,
            "master_sha256": master,
        }

    def final_decision(self, decision):
        return "manual_review" if decision == "local_edit" else decision
