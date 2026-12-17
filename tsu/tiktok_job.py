"""Job-scoped TikTok direct post of approved media, using the tested engine."""

import hashlib
import re
from pathlib import Path

from sqlalchemy import select

from tsu.media import inspect_final
from tsu.models import (
    Concept,
    ProductionJob,
    Publication,
    QualityCheck,
    SocialAccount,
    SystemSetting,
    Video,
    VideoGeneration,
    utcnow,
)
from tsu.native_profile import SECONDS, is_native
from tsu.tiktok_auth import normalize_handle
from tsu.tiktok_upload import MAX_TITLE_WEIGHT, TikTokDirectPost, UploadError, weighted_length
from tsu.workflow import VERSION, ProductionBrief
from tsu.youtube_metadata import subject_hashtags


def weighted_truncate(value, limit=MAX_TITLE_WEIGHT):
    if weighted_length(value) <= limit:
        return value
    out = ""
    for character in value:
        if weighted_length(out + character) > limit:
            break
        out += character
    return out.rstrip()


def tiktok_caption(localizations, hashtags):
    """English production text plus the shared small hashtag block, TikTok-sized."""
    english = localizations["en"]
    block = " ".join(
        "#" + word
        for word in [*subject_hashtags(hashtags), "Satisfying", "Shorts", "TechnoInno"]
    )
    description = re.sub(r"(?:\n[ \t]*)+(?:#[\w]+\s*)+$", "", english["description"]).rstrip()
    caption = f"{english['title']}\n\n{description}\n\n{block}"
    # The reviewed text fits comfortably; character-level trimming is a last resort.
    return weighted_truncate(caption)


class TikTokJob(TikTokDirectPost):
    owner_fallback = False

    def __init__(
        self,
        settings,
        engine,
        job_id,
        result,
        http=None,
        draft=False,
        privacy_level=None,
        interaction=None,
    ):
        super().__init__(
            settings,
            engine,
            asset=None,
            caption=None,
            http=http,
            draft=draft,
        )
        self.job_id, self.video_id = job_id, result["video_id"]
        self.operation_key = "tiktok:job:" + job_id
        with self.sessions() as db:
            job = db.get(ProductionJob, job_id)
            video = db.get(Video, self.video_id)
            if not job or job.payload.get("workflow_version") != VERSION or not video:
                raise UploadError("Unknown production job/video")
            if video.concept_id != job.concept_id or video.sha256 != result["sha256"]:
                raise UploadError("The approved video does not belong to this production job")
            self.native = is_native(job.payload.get("production_profile"))
            self.native_seconds = None
            if self.native:
                profile = job.payload.get("production_profile", {})
                self.native_seconds = (
                    profile.get("duration_seconds") if isinstance(profile, dict) else None
                ) or SECONDS
            from tsu.native_production import NativeProductionBrief

            schema = NativeProductionBrief if self.native else ProductionBrief
            brief = schema.model_validate(db.get(Concept, video.concept_id).brief)
            self.brief = brief
            self.target = job.payload["visibility"]
            self.privacy_level = "PUBLIC_TO_EVERYONE" if self.target == "public" else "SELF_ONLY"
            self.interaction = dict(interaction or {})
            self.asset = Path(video.final_key)
            if not self.asset.resolve().is_relative_to(
                (settings.data_root / "jobs" / job_id).resolve()
            ):
                raise UploadError("Production media is outside its job directory")
            self.caption = tiktok_caption(
                brief.localizations.model_dump(by_alias=True), brief.hashtags
            )
            state = db.get(SystemSetting, self.operation_key)
            if state:
                # A saved direct-post intent must not silently change on a retry.
                pinned = state.value["plan"]
                self.caption = pinned["caption"]
                self.privacy_level = pinned["privacy_level"]
                self.interaction = dict(pinned.get("interaction") or self.interaction)
                if pinned.get("mode"):
                    self.draft = pinned["mode"] == "inbox"
            elif privacy_level:
                self.privacy_level = privacy_level

    def approved(self):
        if not self.settings.tiktok_publishing_authorized:
            raise UploadError("TikTok publication is not authorized")
        with self.sessions() as db:
            job = db.get(ProductionJob, self.job_id)
            if (
                job.status == "cancelled"
                or job.payload.get("owner_discarded")
                or job.payload.get("never_publish")
            ):
                raise UploadError("The owner discarded this video; publication is prohibited")
            if self.native:
                video = db.get(Video, self.video_id)
                generation = db.get(VideoGeneration, video.generation_id)
                source_hash = generation.parameters.get("sha256")
                source = Path(generation.parameters.get("local_key") or "")
                if (
                    not source_hash
                    or not source.is_file()
                    or hashlib.sha256(source.read_bytes()).hexdigest() != source_hash
                ):
                    raise UploadError("Native publication must preserve the provider download")
                if hashlib.sha256(self.asset.read_bytes()).hexdigest() != video.sha256:
                    raise UploadError(
                        "The leveled master must match the reviewed production record"
                    )
            expected = normalize_handle(self.settings.tiktok_handle)
            account = next(
                (
                    a
                    for a in db.scalars(
                        select(SocialAccount).where(SocialAccount.platform == "tiktok")
                    ).all()
                    if normalize_handle(a.handle) == expected
                ),
                None,
            )
            if account is None or "video.publish" not in (account.scopes or []):
                raise UploadError("Connect the expected TikTok account with direct-post permission")
            check = db.scalar(
                select(QualityCheck).where(
                    QualityCheck.video_id == self.video_id,
                    QualityCheck.approved.is_(True),
                    QualityCheck.technical_pass.is_(True),
                )
            )
            fallback = (
                self.owner_fallback
                and self.target == "private"
                and bool(job.payload.get("result", {}).get("rejection_fallback"))
            )
            if (not check and not fallback) or not (
                account.approved_for_publication
                or self.target == "private"
                # A SELF_ONLY post discloses nothing: the owner confirmation screen
                # may offer it even while the YouTube target stays public.
                or self.privacy_level == "SELF_ONLY"
            ):
                raise UploadError(
                    "Approved quality and TikTok account authorization are required"
                )

    def inspect_asset(self):
        return inspect_final(self.asset, require_audio=True, native_seconds=self.native_seconds)

    def publish(self):
        self.approved()
        result = super().publish()
        if result["status"] in {"processed_private", "processed_public"}:
            with self.sessions.begin() as db:
                publication = db.get(Publication, result["publication_id"])
                if self.target == "public":
                    publication.published_at = publication.published_at or utcnow()
        summary = {
            **result,
            "platform": "tiktok",
            "mode": "inbox" if self.draft else "direct",
            "privacy_level": self.privacy_level,
            "handle": self.settings.tiktok_handle,
        }
        if not self.draft:
            summary["caption_weighted_length"] = weighted_length(self.caption)
        return summary
