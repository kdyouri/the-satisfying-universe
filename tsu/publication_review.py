"""Owner post-publication review: accept, retract YouTube to private, discard.

The daily pipeline publishes without a manual gate; this module gives the owner
durable, verified control afterwards. A retraction is a saved intent followed by
a verified privacy switch, so a lost response can be reconciled instead of
repeated. TikTok posts published through Buffer cannot be deleted by API: the
service records a manual-removal reminder instead of pretending to retract.
"""

from sqlalchemy import select

from tsu.db import make_sessions
from tsu.models import ProductionJob, Publication, SocialAccount, SystemSetting, utcnow
from tsu.workflow import VERSION
from tsu.youtube_auth import YOUTUBE_EDIT_SCOPE
from tsu.youtube_upload import PrivateTestUpload, UploadError, upload_lock

REVIEW_STATES = ("pending", "accepted", "retracted", "discarded")
KEEP_STATUS_FIELDS = ("license", "embeddable", "publicStatsViewable")


class YouTubeRetraction(PrivateTestUpload):
    """Switch one known published video back to private, durably and verifiably."""

    def __init__(self, settings, engine, job_id, http=None):
        super().__init__(settings, engine, http=http)
        self.job_id = job_id
        # The publication state belongs to the original upload operation; the
        # retraction keeps its own durable intent key and never edits the plan.
        self.operation_key = "youtube:job:" + job_id
        self.public_operation_key = "youtube:public:job:" + job_id
        self.intent_key = "youtube:retract:" + job_id

    def publication(self):
        with self.sessions() as db:
            state = db.get(SystemSetting, self.operation_key)
            publication = (
                db.get(Publication, state.value["publication_id"]) if state else None
            )
            if publication is None:
                raise UploadError("No recorded YouTube publication for this job")
            return publication.id, publication.remote_id, publication.status

    def current_item(self):
        """Read the remote video; None means it no longer exists on the channel."""
        current = self.snapshot()
        video_id = current.get("video_id")
        if not video_id:
            return None, current
        response = self.http.data(
            self.http.request(
                "GET",
                self.http.endpoints.api + "/videos",
                params={
                    "part": "snippet,status",
                    "id": video_id,
                },
            )
        )
        item = next((v for v in response.get("items", []) if v.get("id") == video_id), None)
        if item and item.get("snippet", {}).get("channelId") != self.settings.youtube_channel_id:
            raise UploadError("The published video belongs to an unexpected channel")
        return item, current

    def retract(self):
        publication_id, remote_id, _status = self.publication()
        if not remote_id:
            return {"retracted": False, "reason": "no_known_video"}
        self.authorize()
        self._require_edit_scope()
        item, _ = self.current_item()
        if item is None:
            self._finish(publication_id, "absent", {"video_absent": True})
            return {"retracted": False, "reason": "video_absent"}
        privacy = item.get("status", {}).get("privacyStatus")
        with self.sessions.begin() as db:
            intent = db.get(SystemSetting, self.intent_key)
            if intent is None:
                db.add(
                    SystemSetting(
                        key=self.intent_key,
                        value={
                            "stage": "prepared",
                            "publication_id": publication_id,
                            "video_id": remote_id,
                            "from_privacy": privacy,
                            "requested": "private",
                        },
                    )
                )
            elif intent.value.get("stage") == "verified":
                # Already confirmed private in an earlier pass.
                return {"retracted": True, "reason": "already_verified"}
        if privacy == "private":
            self._finish(publication_id, "verified", {"already_private": True})
            return {"retracted": True, "reason": "already_private"}
        with upload_lock(self.engine):
            status = {
                key: item["status"][key] for key in KEEP_STATUS_FIELDS if key in item["status"]
            }
            status.update(
                privacyStatus="private",
                selfDeclaredMadeForKids=False,
                containsSyntheticMedia=True,
            )
            self.http.data(
                self.http.request(
                    "PUT",
                    self.http.endpoints.api + "/videos",
                    params={"part": "status"},
                    json={"id": remote_id, "status": status},
                )
            )
        with self.sessions.begin() as db:
            intent = db.get(SystemSetting, self.intent_key)
            intent.value = {**intent.value, "stage": "submitted"}
        item, _ = self.current_item()
        confirmed = (item or {}).get("status", {}).get("privacyStatus")
        if confirmed != "private":
            raise UploadError("Google has not confirmed the retraction to private")
        self._finish(publication_id, "verified", {"from_privacy": privacy})
        return {"retracted": True, "reason": "switched_to_private"}

    def _require_edit_scope(self):
        with self.sessions() as db:
            account = db.scalar(
                select(SocialAccount).where(
                    SocialAccount.platform == "youtube",
                    SocialAccount.external_id == self.settings.youtube_channel_id,
                )
            )
        if account is None or YOUTUBE_EDIT_SCOPE not in (account.scopes or []):
            raise UploadError("YouTube edit consent is required to change visibility")

    def _finish(self, publication_id, stage, extra):
        with self.sessions.begin() as db:
            intent = db.get(SystemSetting, self.intent_key)
            if intent:
                intent.value = {**intent.value, "stage": stage, **extra}
            # The publication row is only marked retracted once Google confirmed
            # the private status; a submitted-but-unverified switch keeps the
            # previous status until a retry reconciles it.
            if stage == "verified":
                db.get(Publication, publication_id).status = "retracted_private"


class PublicationReview:
    """Owner decision record on one production job, with YouTube retraction."""

    def __init__(self, settings, engine, job_id, http=None):
        self.settings, self.engine = settings, engine
        self.sessions = make_sessions(engine)
        self.job_id = job_id
        self._youtube = None
        self._http = http

    def close(self):
        if self._youtube is not None:
            self._youtube.close()

    def _youtube_retractor(self):
        if self._youtube is None:
            self._youtube = YouTubeRetraction(self.settings, self.engine, self.job_id, self._http)
        return self._youtube

    def _record(self, state, **extra):
        with self.sessions.begin() as db:
            job = db.get(ProductionJob, self.job_id)
            if job is None or job.payload.get("workflow_version") != VERSION:
                raise UploadError("Unknown production job")
            job.payload = {
                **job.payload,
                "owner_review": {
                    "state": state,
                    "decided_at": utcnow().isoformat(),
                    **extra,
                },
            }
            return job.payload.get("owner_review")

    def _tiktok_manual_removal(self):
        """Buffer posts cannot be deleted by API; record the manual reminder."""
        with self.sessions() as db:
            job = db.get(ProductionJob, self.job_id)
            result = (job.payload.get("tiktok_publication_result") or {}) if job else {}
        return result.get("platform") == "buffer" and result.get("status") == "processed_public"

    def accept(self):
        return self._record("accepted")

    def retract(self):
        outcome = self._youtube_retractor().retract()
        state = "retracted" if outcome.get("retracted") else "accepted"
        extra = {"retraction": outcome}
        if outcome.get("reason") in {"no_known_video", "video_absent"}:
            state = "retracted"
        if self._tiktok_manual_removal():
            with self.sessions.begin() as db:
                job = db.get(ProductionJob, self.job_id)
                job.payload = {
                    **job.payload,
                    "tiktok_manual_removal_required": (
                        "Delete this TikTok post manually in the TikTok app; "
                        "Buffer cannot delete a published post."
                    ),
                }
            extra["tiktok_manual_removal"] = True
        self._record(state, **extra)
        return {"owner_review": {"state": state}, **outcome}

    def discard(self):
        # never_publish takes effect immediately: every uploader and the workflow
        # refuse a discarded job, so no automatic republication can follow.
        with self.sessions.begin() as db:
            job = db.get(ProductionJob, self.job_id)
            if job is None or job.payload.get("workflow_version") != VERSION:
                raise UploadError("Unknown production job")
            job.payload = {
                **job.payload,
                "owner_discarded": True,
                "never_publish": True,
            }
        try:
            outcome = self._youtube_retractor().retract()
        except UploadError:
            self._record("discarded", retraction="pending_retry")
            raise
        state = "discarded"
        extra = {"retraction": outcome}
        if self._tiktok_manual_removal():
            with self.sessions.begin() as db:
                job = db.get(ProductionJob, self.job_id)
                job.payload = {
                    **job.payload,
                    "tiktok_manual_removal_required": (
                        "Delete this TikTok post manually in the TikTok app; "
                        "Buffer cannot delete a published post."
                    ),
                }
            extra["tiktok_manual_removal"] = True
        self._record(state, **extra)
        return {"owner_review": {"state": state}, **outcome}
