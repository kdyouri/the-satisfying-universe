"""Shared publication eligibility gate for every platform adapter.

Profiles that skip the paid aesthetic review (quality_review=not_performed)
publish on the free technical checks alone: the recorded job result carries
`publication_eligible`. Legacy profiles keep the approved practical
QualityCheck requirement. Owner discard flags are checked separately by each
adapter; this helper only answers "may this media be published?".
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from tsu.models import ProductionJob, QualityCheck
from tsu.native_profile import quality_review_skipped


def job_quality_review_skipped(job: ProductionJob) -> bool:
    return quality_review_skipped(job.payload.get("production_profile"))


def job_publication_eligible(db: Session, job: ProductionJob, video_id: str) -> bool:
    if job_quality_review_skipped(job):
        result = job.payload.get("result")
        return isinstance(result, dict) and result.get("publication_eligible") is True
    check = db.scalar(
        select(QualityCheck).where(
            QualityCheck.video_id == video_id,
            QualityCheck.approved.is_(True),
            QualityCheck.technical_pass.is_(True),
        )
    )
    return check is not None


def rejection_fallback(job: ProductionJob) -> bool:
    result = job.payload.get("result")
    return isinstance(result, dict) and bool(result.get("rejection_fallback"))
