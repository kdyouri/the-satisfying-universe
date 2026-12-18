import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from tsu.browser_auth import register_browser_routes
from tsu.budget import exposure
from tsu.config import Settings
from tsu.content_pool import pool as category_pool
from tsu.content_pool import weights_config
from tsu.contracts import StrictModel
from tsu.db import make_engine, make_sessions
from tsu.jobs import IdempotencyConflict, create_job
from tsu.models import Alert, BudgetGuard, ProductionJob, TrendCandidate, TrendReport
from tsu.native_profile import native_profile
from tsu.notifications import KIND_LABELS, job_id
from tsu.security import OwnerAccess, OwnerIdentity, read_form
from tsu.tiktok_auth import TikTokConnections
from tsu.tiktok_job import TikTokJob
from tsu.tiktok_upload import UploadError as TikTokUploadError
from tsu.workflow import ProductionInput, enqueue, readiness
from tsu.youtube_auth import YouTubeConnections
from tsu.youtube_metadata import FIRST_VIDEO_LOCALIZATIONS, LANGUAGES, PUBLICATION_OPERATION
from tsu.youtube_publication import YouTubePublication
from tsu.youtube_upload import OPERATION, PrivateTestUpload, UploadError


class JobInput(StrictModel):
    concept: str = Field(min_length=3, max_length=2000)


class PrivateUploadInput(StrictModel):
    confirm_private_test: Literal[True]


class PublicationInput(StrictModel):
    confirm_publication: Literal[True]


class TikTokPostInput(StrictModel):
    confirm_tiktok_post: Literal[True]
    mode: Literal["direct", "inbox"] = "direct"


TIKTOK_PRIVACY_OPTIONS = ("SELF_ONLY", "MUTUAL_FOLLOW_FRIENDS", "PUBLIC_TO_EVERYONE")
TIKTOK_TOGGLE_LABELS = (
    ("allow_comment", "disable_comment", "Allow comments"),
    ("allow_duet", "disable_duet", "Allow duets"),
    ("allow_stitch", "disable_stitch", "Allow stitches"),
    ("brand_content", "brand_content_toggle", "Paid partnership promoting a brand"),
    ("brand_organic", "brand_organic_toggle", "Content promoting my own brand"),
)


def job_view(job: ProductionJob) -> dict:
    return {
        "id": job.id,
        "status": job.status,
        "payload": job.payload,
        "attempts": job.attempts,
        "reason": job.reason,
        "created_at": job.created_at,
        "updated_at": job.updated_at,
    }


def create_app(
    settings: Settings | None = None,
    engine=None,
    google_client=None,
    youtube_upload_factory=None,
    youtube_publication_factory=None,
    tiktok_client=None,
    tiktok_job_factory=None,
) -> FastAPI:
    settings = settings or Settings()
    engine = engine if engine is not None else make_engine(settings.database_url.get_secret_value())
    sessions = make_sessions(engine)

    @asynccontextmanager
    async def lifespan(app):
        yield
        engine.dispose()

    app = FastAPI(
        title="The Satisfying Universe",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.sessions = sessions
    auth = HTTPBearer(auto_error=False)
    access = OwnerAccess(settings, sessions)
    youtube = YouTubeConnections(settings, sessions, google_client)
    tiktok = TikTokConnections(settings, sessions, tiktok_client)

    @app.exception_handler(HTTPException)
    async def owner_access_error(request: Request, error: HTTPException):
        if (
            request.method == "GET"
            and request.url.path == "/admin"
            and error.status_code == 401
            and not request.headers.get("authorization")
            and "text/html" in request.headers.get("accept", "").lower()
        ):
            return RedirectResponse("/login", status_code=303)
        return await http_exception_handler(request, error)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        # no-referrer makes browsers send Origin: null on native HTML form POSTs.
        # Keep callback URLs private while preserving genuine origins on our forms.
        response.headers["Referrer-Policy"] = (
            "no-referrer"
            if request.url.path in ("/auth/youtube/callback", "/auth/tiktok/callback")
            else "strict-origin"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; "
            "img-src 'self' https://*.tiktokcdn.com; "
            "form-action 'self' https://accounts.google.com https://www.tiktok.com; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    async def require_admin(
        request: Request,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None,
            Depends(auth),
        ],
    ):
        return await access(request)

    protected = [Depends(require_admin)]
    register_browser_routes(app, settings, access, youtube, require_admin, tiktok)
    from tsu.public_information import register as register_public_information

    register_public_information(app, settings, access)

    def upload_service():
        if youtube_upload_factory:
            return youtube_upload_factory()
        return PrivateTestUpload(settings, engine)

    def upload_call(method):
        service = upload_service()
        try:
            return getattr(service, method)()
        except UploadError as error:
            from tsu.models import Publication, SystemSetting

            with sessions.begin() as session:
                state = session.get(SystemSetting, OPERATION)
                if state:
                    publication = session.get(Publication, state.value["publication_id"])
                    publication.last_error = str(error)
            raise HTTPException(409, str(error)) from None
        finally:
            service.close()

    @app.get("/api/youtube/test-upload/plan", dependencies=protected)
    def private_upload_plan():
        return upload_call("plan")

    @app.get("/api/youtube/test-upload", dependencies=protected)
    def private_upload_status():
        return upload_call("reconcile")

    @app.post("/api/youtube/test-upload", dependencies=protected)
    def private_upload(body: PrivateUploadInput, response: Response):
        assert body.confirm_private_test
        result = upload_call("upload")
        response.status_code = 202 if result["status"] == "processing_private" else 200
        return result

    def publication_call(method):
        service = (
            youtube_publication_factory()
            if youtube_publication_factory
            else YouTubePublication(settings, engine)
        )
        try:
            return getattr(service, method)()
        except UploadError as error:
            from tsu.models import Publication, SystemSetting

            with sessions.begin() as session:
                state = session.get(SystemSetting, PUBLICATION_OPERATION)
                if state:
                    publication = session.get(Publication, state.value["publication_id"])
                    publication.last_error = str(error)
            raise HTTPException(409, str(error)) from None
        finally:
            service.close()

    @app.get("/api/youtube/publication/plan", dependencies=protected)
    def publication_plan():
        return publication_call("plan")

    @app.get("/api/youtube/publication", dependencies=protected)
    def publication_status():
        return publication_call("status")

    @app.post("/api/youtube/publication", dependencies=protected)
    def publication_publish(body: PublicationInput):
        assert body.confirm_publication
        return publication_call("publish")

    def tiktok_job_service(job_id, mode="direct", privacy_level=None, interaction=None):
        from tsu.models import Video, VideoGeneration

        with sessions() as session:
            video = session.scalar(
                select(Video)
                .join(VideoGeneration, Video.generation_id == VideoGeneration.id)
                .where(VideoGeneration.job_id == job_id)
            )
        if video is None:
            raise HTTPException(404, "No production video exists for this job")
        try:
            if tiktok_job_factory:
                return tiktok_job_factory(
                    job_id,
                    video,
                    mode=mode,
                    privacy_level=privacy_level,
                    interaction=interaction,
                )
            return TikTokJob(
                settings,
                engine,
                job_id,
                {"video_id": video.id, "sha256": video.sha256},
                draft=mode == "inbox",
                privacy_level=privacy_level,
                interaction=interaction,
            )
        except TikTokUploadError as error:
            raise HTTPException(409, str(error)) from None

    @app.get("/api/tiktok/status", dependencies=protected)
    def tiktok_status():
        state = tiktok.status()
        state.update(
            oauth_configured=settings.gates()["tiktok_oauth_configured"],
            publishing_available=settings.gates()["tiktok_publishing_available"],
        )
        return state

    @app.get("/api/buffer/status", dependencies=protected)
    def buffer_status():
        from tsu.models import SystemSetting

        gates = settings.gates()
        with sessions() as session:
            cached = session.get(SystemSetting, "buffer:account")
        cached_value = cached.value if cached else {}
        return {
            "configured": gates["buffer_oauth_configured"],
            "publishing_available": gates["buffer_publishing_available"],
            "organization_id": settings.buffer_organization_id
            or cached_value.get("organization_id"),
            "channel_id": settings.buffer_channel_id or cached_value.get("channel_id"),
        }

    @app.get("/api/tiktok/jobs/{job_id}", dependencies=protected)
    def tiktok_job_view(job_id: str):
        service = tiktok_job_service(job_id)
        try:
            current = service.reconcile()
        except TikTokUploadError as error:
            raise HTTPException(409, str(error)) from None
        finally:
            service.close()
        return {
            "caption": service.caption,
            "privacy_level": service.privacy_level,
            "mode": "inbox" if service.draft else "direct",
            "target": service.target,
            **current,
        }

    @app.post("/api/tiktok/jobs/{job_id}", dependencies=protected)
    def tiktok_job_post(job_id: str, body: TikTokPostInput, response: Response):
        assert body.confirm_tiktok_post
        service = tiktok_job_service(job_id, mode=body.mode)
        try:
            result = service.publish()
            response.status_code = 202 if result["status"] == "processing_private" else 200
            return result
        except TikTokUploadError as error:
            from tsu.models import Publication, SystemSetting

            with sessions.begin() as session:
                state = session.get(SystemSetting, "tiktok:job:" + job_id)
                if state:
                    session.get(Publication, state.value["publication_id"]).last_error = str(error)
            raise HTTPException(409, str(error)) from None
        finally:
            service.close()

    TIKTOK_FORM_STATES = ("not_uploaded", "prepared", "starting")

    TIKTOK_PAGE_STYLE = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Post to TikTok · TechnoInno Studio</title><style>"
        "body{margin:0;background:#0c1424;color:#eaf2fb;font:17px/1.6 system-ui,sans-serif}"
        "main{max-width:760px;margin:50px auto;padding:24px}"
        "fieldset,section{background:#152139;border:1px solid #2a3953;border-radius:14px;"
        "padding:16px;margin:16px 0}legend{color:#8fded7}small{color:#8ba3bf}"
        "pre{white-space:pre-wrap;background:#0c1424;border-radius:10px;padding:14px}"
        "a{color:#8fded7}button{background:#8fded7;color:#0c1424;border:0;border-radius:8px;"
        "padding:12px 18px;font:inherit;cursor:pointer;margin-top:12px}"
        "</style></head><body><main>"
    )
    TIKTOK_ERROR_BODY = (
        "<h1>Post to TikTok</h1><p>{detail}</p>"
        "<p><a href='/admin'>← Back to the studio</a></p></body></html>"
    )
    FIELD_STYLE = "border:1px solid #2a3953;border-radius:10px"

    def tiktok_confirmation_page(
        owner: OwnerIdentity, job_id: str, message: str = ""
    ):
        connection = tiktok.status()
        try:
            service = tiktok_job_service(job_id)
            current = service.snapshot()
        except HTTPException as error:
            detail = escape(str(error.detail))
            return HTMLResponse(
                TIKTOK_PAGE_STYLE + TIKTOK_ERROR_BODY.format(detail=detail),
                status_code=error.status_code,
            )
        caption = escape(service.caption)
        privacy = (
            service.privacy_level
            if service.privacy_level in TIKTOK_PRIVACY_OPTIONS
            else "SELF_ONLY"
        )
        interaction = service.interaction or {}
        avatar = escape(connection.get("avatar_url") or "")
        display = escape(connection.get("display_name") or connection.get("handle") or "")
        creator_block = (
            f'<img src="{avatar}" alt="account avatar" width="56" height="56" '
            'style="border-radius:50%;vertical-align:middle;margin-right:14px"> '
            if avatar
            else ""
        )
        handle = escape(connection.get("handle") or "")
        creator_block += f"<strong>{display}</strong> · @{handle}"
        state_labels = {
            "not_uploaded": "Not posted to TikTok yet.",
            "prepared": "Publication prepared; confirm below.",
            "starting": "Initialization in progress…",
            "uploading": "Uploading…",
            "processing_private": "TikTok is processing the private post…",
            "processing_inbox": "TikTok is processing the inbox delivery…",
            "sent_to_inbox": (
                "Draft delivered to the TikTok inbox: finish it in the app."
            ),
            "processed_private": "Posted privately on TikTok (visible to the account only).",
            "processed_public": "Posted publicly on TikTok.",
            "processing_failed": "TikTok reported a failure: owner attention required.",
            "publication_verification_required": (
                "TikTok state needs verification: owner attention required."
            ),
        }
        state_line = state_labels.get(current.get("status"), escape(str(current.get("status"))))
        if current.get("last_error"):
            recorded = escape(str(current["last_error"]))
            state_line += f"<br><small>Recorded error: {recorded}</small>"
        notice = (
            f'<p style="background:#173342;border-radius:10px;padding:12px">{escape(message)}'
            "</p>"
            if message
            else ""
        )
        if current.get("status") in TIKTOK_FORM_STATES:
            toggles = "".join(
                f'<label style="display:block;margin:8px 0"><input type="checkbox" '
                f'name="{form_key}"'
                + (
                    " checked"
                    if (
                        not interaction.get(post_key, False)
                        if post_key.startswith("disable_")
                        else bool(interaction.get(post_key, False))
                    )
                    else ""
                )
                + f"> {escape(label)}</label>"
                for form_key, post_key, label in TIKTOK_TOGGLE_LABELS
            )
            options = "".join(
                f'<option value="{option}"'
                + (" selected" if option == privacy else "")
                + f">{escape(option)}</option>"
                for option in TIKTOK_PRIVACY_OPTIONS
            )
            form = (
                f'<form method="post" action="/tiktok/post/{escape(job_id)}">'
                f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                f'<fieldset style="{FIELD_STYLE}"><legend>Mode</legend>'
                '<label><input type="radio" name="mode" value="direct" checked> Publish'
                " directly (private until the TikTok audit)</label><br>"
                "<label><input type='radio' name='mode' value='inbox'> Draft in the"
                " TikTok inbox (finish it in the app)</label></fieldset>"
                f'<fieldset style="{FIELD_STYLE}"><legend>Visibility</legend>'
                f"<select name=\"privacy\">{options}</select>"
                "<p><small>SELF_ONLY: visible to you alone. Other levels require the "
                "TikTok audit and the account publication approval.</small></p>"
                "</fieldset>"
                f'<fieldset style="{FIELD_STYLE}"><legend>Interactions</legend>{toggles}'
                "</fieldset>"
                '<button type="submit">Post to TikTok</button></form>'
            )
        else:
            form = ""
        html = (
            TIKTOK_PAGE_STYLE
            + "<p><a href='/admin'>← Back to the studio</a></p>"
            + "<h1>Post to TikTok</h1>"
            + f"{notice}<section><p>{creator_block}</p>"
            + f"<p>{state_line}</p></section>"
            + "<section><h2 style='font-size:16px'>Proposed caption</h2>"
            + f"<pre>{caption}</pre></section>"
            + f"{form}"
            + "<footer style='margin-top:26px;color:#8ba3bf;font-size:14px'>"
            + "studio.technoinno.live · TechnoInno Studio</footer></main></body></html>"
        )
        return HTMLResponse(html)

    @app.get("/tiktok/post/{job_id}", include_in_schema=False, response_class=HTMLResponse)
    async def tiktok_confirm_get(
        job_id: str,
        owner: Annotated[OwnerIdentity, Depends(require_admin)],
        posted: str = "",
        error: str = "",
    ):
        message = ""
        if posted:
            message = "Publication sent: follow its state below."
        elif error:
            message = f"Failed: {error}"
        return tiktok_confirmation_page(owner, job_id, message=message)

    @app.post("/tiktok/post/{job_id}", include_in_schema=False)
    async def tiktok_confirm_post(
        request: Request, job_id: str, owner: Annotated[OwnerIdentity, Depends(require_admin)]
    ):
        # OwnerAccess validates the form CSRF token on this form-encoded POST.
        fields = await read_form(request)
        mode = fields.get("mode", "direct")
        if mode not in ("direct", "inbox"):
            mode = "direct"
        privacy = fields.get("privacy", "")
        if privacy not in TIKTOK_PRIVACY_OPTIONS:
            privacy = None
        interaction = {}
        for form_key, post_key, _label in TIKTOK_TOGGLE_LABELS:
            checked = fields.get(form_key, "") == "on"
            if post_key.startswith("disable_"):
                # Allow-checkboxes map to TikTok's inverted disable_* fields.
                interaction[post_key] = not checked
            else:
                # Brand disclosures are opt-in labels.
                interaction[post_key] = checked
        try:
            service = tiktok_job_service(
                job_id, mode=mode, privacy_level=privacy, interaction=interaction
            )
            try:
                service.publish()
            finally:
                service.close()
        except TikTokUploadError as error:
            from tsu.models import Publication, SystemSetting

            with sessions.begin() as session:
                state = session.get(SystemSetting, "tiktok:job:" + job_id)
                if state:
                    session.get(Publication, state.value["publication_id"]).last_error = str(error)
            return RedirectResponse(
                f"/tiktok/post/{job_id}?error={quote(str(error))}", status_code=303
            )
        return RedirectResponse(f"/tiktok/post/{job_id}?posted=1", status_code=303)

    @app.get("/health/live")
    def live():
        return {"status": "alive"}

    @app.get("/api/production/status", dependencies=protected)
    def production_status():
        from tsu.models import SocialAccount

        state = readiness(settings)
        with sessions() as session:
            account = session.scalar(
                select(SocialAccount).where(
                    SocialAccount.platform == "youtube",
                    SocialAccount.external_id == settings.youtube_channel_id,
                )
            )
            approved = bool(account and account.approved_for_publication)
        state["account_publication_approved"] = approved
        state["languages"] = list(LANGUAGES)
        if not approved:
            state["blockers"].append("account_publication_not_authorized")
        return state

    @app.post("/api/production/jobs", dependencies=protected)
    def production_job(
        body: ProductionInput,
        response: Response,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=120)],
    ):
        try:
            with sessions.begin() as session:
                job, created = enqueue(session, idempotency_key, body)
                result = job_view(job)
            response.status_code = 201 if created else 200
            return result
        except IdempotencyConflict as error:
            raise HTTPException(409, str(error)) from None

    @app.get("/health/ready", dependencies=protected)
    def ready():
        try:
            with sessions() as session:
                session.execute(text("SELECT 1"))
                if session.get(BudgetGuard, 1) is None:
                    raise HTTPException(503, "Database migrations are required")
        except SQLAlchemyError:
            raise HTTPException(503, "Database unavailable or not migrated") from None
        return {"status": "ready", "milestone": "foundation"}

    def overview_data():
        from tsu.notifications import readiness as email_readiness

        with sessions() as session:
            states = dict(
                session.execute(
                    select(ProductionJob.status, func.count()).group_by(ProductionJob.status)
                ).all()
            )
            costs = exposure(session, datetime.now(UTC), settings.tz)
            guard = session.get(BudgetGuard, 1)
            alerts = session.scalar(
                select(func.count()).select_from(Alert).where(Alert.resolved.is_(False))
            )
        return {
            "jobs": states,
            "costs_usd": {k: str(v) for k, v in costs.items()},
            "daily_cap_usd": str(settings.daily_budget_usd),
            "monthly_cap_usd": str(settings.monthly_budget_usd),
            "spending_frozen": guard.frozen if guard else True,
            "unresolved_alerts": alerts,
            "capabilities": settings.gates(),
            "email_alerts": email_readiness(settings),
        }

    @app.get("/api/overview", dependencies=protected)
    def overview():
        return overview_data()

    @app.get("/api/capabilities", dependencies=protected)
    def capabilities():
        return settings.gates()

    @app.post("/api/jobs", dependencies=protected, status_code=201)
    def queue_job(
        body: JobInput,
        response: Response,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=160)],
    ):
        try:
            with sessions.begin() as session:
                job, created = create_job(session, idempotency_key, body.model_dump())
                result = job_view(job)
        except IdempotencyConflict:
            raise HTTPException(409, "Idempotency key has different input") from None
        response.status_code = 201 if created else 200
        return result

    @app.get("/api/jobs", dependencies=protected)
    def list_jobs(limit: Annotated[int, Query(ge=1, le=100)] = 30):
        with sessions() as session:
            jobs = session.scalars(
                select(ProductionJob)
                .order_by(ProductionJob.created_at.desc(), ProductionJob.id)
                .limit(limit)
            ).all()
            return [job_view(j) for j in jobs]

    @app.get("/api/jobs/{job_id}", dependencies=protected)
    def get_job(job_id: str):
        with sessions() as session:
            job = session.get(ProductionJob, job_id)
            if job is None:
                raise HTTPException(404, "Job not found")
            return job_view(job)

    @app.get("/api/alerts", dependencies=protected)
    def list_alerts():
        with sessions() as session:
            alerts = session.scalars(
                select(Alert)
                .where(Alert.resolved.is_(False))
                .order_by(Alert.created_at.desc())
                .limit(100)
            ).all()
            return [
                {"id": a.id, "kind": a.kind, "message": a.message, "created_at": a.created_at}
                for a in alerts
            ]

    def candidate_view(candidate: TrendCandidate) -> dict:
        return {
            "id": candidate.id,
            "category_key": candidate.category_key,
            "description": candidate.description,
            "seeds": candidate.seeds,
            "status": candidate.status,
            "decided_at": candidate.decided_at,
            "created_at": candidate.created_at,
        }

    def trends_data(limit: int = 10) -> dict:
        with sessions() as session:
            reports = session.scalars(
                select(TrendReport).order_by(TrendReport.created_at.desc()).limit(limit)
            ).all()
            pending = session.scalars(
                select(TrendCandidate)
                .where(TrendCandidate.status == "proposed")
                .order_by(TrendCandidate.created_at.desc())
                .limit(limit * 5)
            ).all()
            decided = session.scalars(
                select(TrendCandidate)
                .where(TrendCandidate.status != "proposed")
                .order_by(TrendCandidate.decided_at.desc())
                .limit(limit * 5)
            ).all()
            return {
                "pool": category_pool(session),
                "selection_weights": weights_config(session),
                "reports": [
                    {"id": report.id, "week": report.week, "report": report.report}
                    for report in reports
                ],
                "pending": [candidate_view(candidate) for candidate in pending],
                "decided": [candidate_view(candidate) for candidate in decided],
            }

    @app.get("/api/trends", dependencies=protected)
    def trends():
        return trends_data()

    def decide_candidate(candidate_id: str, status: str) -> dict:
        with sessions.begin() as session:
            candidate = session.get(TrendCandidate, candidate_id)
            if candidate is None:
                raise HTTPException(404, "Trend candidate not found")
            if candidate.status == "proposed":
                candidate.status, candidate.decided_at = status, datetime.now(UTC)
            return candidate_view(candidate)

    @app.post("/api/trends/candidates/{candidate_id}/approve", dependencies=protected)
    def approve_candidate(candidate_id: str):
        return decide_candidate(candidate_id, "approved")

    @app.post("/api/trends/candidates/{candidate_id}/reject", dependencies=protected)
    def reject_candidate(candidate_id: str):
        return decide_candidate(candidate_id, "rejected")

    @app.post("/trends/candidates/{candidate_id}/approve", include_in_schema=False)
    async def approve_candidate_browser(
        candidate_id: str, owner: Annotated[OwnerIdentity, Depends(require_admin)]
    ):
        # OwnerAccess validates the form CSRF token on this form-encoded POST.
        decide_candidate(candidate_id, "approved")
        return RedirectResponse("/admin", status_code=303)

    @app.post("/trends/candidates/{candidate_id}/reject", include_in_schema=False)
    async def reject_candidate_browser(
        candidate_id: str, owner: Annotated[OwnerIdentity, Depends(require_admin)]
    ):
        decide_candidate(candidate_id, "rejected")
        return RedirectResponse("/admin", status_code=303)

    def resolve_alert(alert_id: str) -> dict:
        with sessions.begin() as session:
            alert = session.get(Alert, alert_id)
            if alert is None:
                raise HTTPException(404, "Alert not found")
            alert.resolved = True
            return {"id": alert.id, "kind": alert.kind, "resolved": True}

    @app.post("/api/alerts/{alert_id}/resolve", dependencies=protected)
    def resolve_alert_api(alert_id: str):
        return resolve_alert(alert_id)

    @app.post("/alerts/{alert_id}/resolve", include_in_schema=False)
    async def resolve_alert_browser(
        alert_id: str, owner: Annotated[OwnerIdentity, Depends(require_admin)]
    ):
        # OwnerAccess validates the form CSRF token on this form-encoded POST.
        resolve_alert(alert_id)
        return RedirectResponse("/admin", status_code=303)

    REVIEW_ACTIONS = ("accept", "retract", "discard")

    def review_queue(limit: int = 12) -> list[dict]:
        """Recently finished videos with their owner-review state and links."""
        from tsu.categories import category_of

        with sessions() as session:
            jobs = session.scalars(
                select(ProductionJob)
                .where(ProductionJob.status.in_(("published", "completed_private")))
                .order_by(ProductionJob.updated_at.desc())
                .limit(limit)
            ).all()
            rows = []
            for job in jobs:
                profile = job.payload.get("production_profile")
                result = job.payload.get("result") or {}
                publication = job.payload.get("publication_result") or {}
                tiktok = job.payload.get("tiktok_publication_result") or {}
                review = job.payload.get("owner_review") or {}
                rows.append(
                    {
                        "job_id": job.id,
                        "status": job.status,
                        "review_state": review.get("state", "pending"),
                        "youtube_url": publication.get("url"),
                        "tiktok_status": tiktok.get("status"),
                        "tiktok_removal": bool(job.payload.get("tiktok_manual_removal_required")),
                        "category": category_of(job.payload.get("concept", ""))
                        or "uncategorized",
                        "model": profile.get("model") if isinstance(profile, dict) else None,
                        "quality_review": (
                            profile.get("quality_review")
                            if isinstance(profile, dict)
                            else "practical_review"
                        ),
                        "cost_usd": result.get("actual_cost_usd"),
                        "updated_at": job.updated_at,
                    }
                )
            return rows

    def run_review_action(job_id: str, action: str) -> dict:
        from tsu.publication_review import PublicationReview

        if action not in REVIEW_ACTIONS:
            raise HTTPException(404, "Unknown review action")
        service = PublicationReview(settings, engine, job_id)
        try:
            if action == "accept":
                return service.accept()
            if action == "retract":
                return service.retract()
            return service.discard()
        except UploadError as error:
            raise HTTPException(409, str(error)) from None
        finally:
            service.close()

    @app.get("/api/review", dependencies=protected)
    def review_queue_api():
        return {"videos": review_queue()}

    @app.post("/api/review/{job_id}/{action}", dependencies=protected)
    def review_action_api(job_id: str, action: str):
        return run_review_action(job_id, action)

    @app.get("/api/model-routing", dependencies=protected)
    def model_routing():
        from tsu.model_router import policy_from

        with sessions() as session:
            policy = policy_from(session)
        return {
            "policy": policy,
            "note": (
                "Scene routes come from public OpenRouter signals (benchmarks, weekly "
                "usage, novelty). Channel view statistics are never used."
            ),
        }

    @app.post("/review/{job_id}/{action}", include_in_schema=False)
    async def review_action_browser(
        job_id: str,
        action: str,
        owner: Annotated[OwnerIdentity, Depends(require_admin)],
    ):
        # OwnerAccess validates the form CSRF token on this form-encoded POST.
        try:
            run_review_action(job_id, action)
        except HTTPException as error:
            return RedirectResponse(
                f"/admin?review_error={quote(str(error.detail))}", status_code=303
            )
        return RedirectResponse("/admin", status_code=303)

    @app.get("/api/openapi.json", dependencies=protected, include_in_schema=False)
    def openapi():
        return app.openapi()

    @app.get("/admin", dependencies=protected, response_class=HTMLResponse)
    def admin(
        owner: Annotated[OwnerIdentity, Depends(require_admin)],
        page: int = Query(default=1, ge=1),
        review_error: str = Query(default=""),
    ):
        data = overview_data()
        template = Path(__file__).with_name("admin.html").read_text()
        jobs = "".join(f"<li>{escape(k)}: {v}</li>" for k, v in data["jobs"].items())
        connection = youtube.status()
        channel = escape(connection["handle"] or connection["expected_handle"])
        status = f"Connected: {channel}" if connection["connected"] else f"Not connected: {channel}"
        tiktok_connection = tiktok.status()
        tiktok_ready = settings.gates()["tiktok_oauth_configured"]
        tiktok_handle = escape(
            tiktok_connection["handle"] or tiktok_connection["expected_handle"]
        )
        if not tiktok_ready:
            tiktok_status_line = (
                "TikTok OAuth configuration is incomplete: client keys, handle, "
                "public origin and encryption key are required."
            )
        else:
            avatar = escape(tiktok_connection.get("avatar_url") or "")
            display = escape(
                tiktok_connection.get("display_name") or tiktok_connection.get("handle") or ""
            )
            tiktok_status_line = (
                f'<img src="{avatar}" alt="avatar" width="44" height="44" '
                'style="border-radius:50%;vertical-align:middle;margin-right:10px"> '
                if avatar
                else ""
            )
            tiktok_status_line += (
                f"Connected: {display} (@{tiktok_handle})"
                if tiktok_connection["connected"]
                else f"Not connected: @{tiktok_handle}"
            )
            if tiktok_connection["publishing_enabled"]:
                tiktok_status_line += " · publishing authorized by the owner"
        tiktok_actions = (
            (
                '<form action="/auth/tiktok/start" method="post">'
                f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                '<button type="submit">Connect TikTok</button></form>'
            )
            if owner.session_hash and tiktok_ready
            else ""
        )
        from tsu.models import ProductionJob as TikTokJobRow

        with sessions() as session:
            finished = session.scalars(
                select(TikTokJobRow)
                .where(TikTokJobRow.status.in_(("published", "completed_private")))
                .order_by(TikTokJobRow.created_at.desc())
                .limit(5)
            ).all()
        tiktok_jobs = "".join(
            f"<li>{escape(job.status)} · <code>{escape(job.id[:8])}</code> — "
            f'<a href="/tiktok/post/{escape(job.id)}">TikTok confirmation</a></li>'
            for job in finished
        ) or "<li>No finished video yet.</li>"
        actions = (
            (
                '<form action="/auth/youtube/start" method="post">'
                f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                '<button type="submit">Connect YouTube</button></form>'
                '<form action="/logout" method="post">'
                f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                '<button type="submit">Sign out</button></form>'
            )
            if owner.session_hash
            else '<p><a href="/login">Owner sign in</a> to connect YouTube.</p>'
        )
        upload_message = "Private upload test: not performed yet."
        from tsu.models import Publication, SystemSetting

        with sessions() as session:
            stored = session.get(SystemSetting, OPERATION)
            publication = (
                session.get(Publication, stored.value["publication_id"]) if stored else None
            )
            if publication:
                upload_message = (
                    "Public video: processing finished."
                    if publication.status == "processed_public"
                    else "Private test: " + escape(publication.status)
                )
                if publication.remote_id:
                    url = "https://www.youtube.com/watch?v=" + publication.remote_id
                    upload_message += (
                        f' · <a href="{escape(url)}" target="_blank" rel="noreferrer">'
                        "Open the video on YouTube</a>"
                    )
        translations = "".join(
            f"<tr><td>{escape(label)}</td><td>{escape(FIRST_VIDEO_LOCALIZATIONS[code]['title'])}"
            "</td></tr>"
            for code, label in LANGUAGES.items()
        )
        edit_status = (
            "Metadata edit consent granted."
            if connection["metadata_edit_authorized"]
            else "To apply the translations, click Connect YouTube and grant the edit "
            "permission requested by Google. The current connection is preserved."
        )
        production = production_status()
        scheduled = (
            "Scheduled production active: " + ", ".join(settings.production_times)
            if settings.enable_daily_scheduler and not production["blockers"]
            else "Scheduled production disabled. The pipeline is wired; the complete live "
            "trial and the launch settings remain to be validated."
        )
        with sessions() as session:
            pending = session.scalars(
                select(TrendCandidate)
                .where(TrendCandidate.status == "proposed")
                .order_by(TrendCandidate.created_at.desc())
                .limit(10)
            ).all()
            weights_value = weights_config(session)
        history = weights_value.get("history", [])
        latest_weights = history[-1] if history else None
        weights_status = (
            "Active weights from "
            + escape(latest_weights["effective_from"])
            + " : "
            + escape(json.dumps(latest_weights.get("weights", {}), ensure_ascii=False))
            if latest_weights
            else "No stored weights: equiprobable selection with exploration."
        )
        trend_rows = (
            "".join(
                f"<li><strong>{escape(candidate.category_key)}</strong> — "
                f"{escape(candidate.description)}"
                '<form style="display:inline" '
                f'action="/trends/candidates/{escape(candidate.id)}/approve" method="post">'
                f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                '<button type="submit">Approve</button></form> '
                '<form style="display:inline" '
                f'action="/trends/candidates/{escape(candidate.id)}/reject" method="post">'
                f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                '<button type="submit">Reject</button></form></li>'
                for candidate in pending
            )
            or "<li>No pending candidates.</li>"
        )
        page_size = 20
        with sessions() as session:
            total_unresolved = session.scalar(
                select(func.count()).select_from(Alert).where(Alert.resolved.is_(False))
            )
            unresolved = session.scalars(
                select(Alert)
                .where(Alert.resolved.is_(False))
                .order_by(Alert.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
        last_page = max(1, -(-int(total_unresolved or 0) // page_size))
        pager = ""
        if last_page > 1:
            previous = (
                f'<a href="/admin?page={page - 1}">Previous</a> · ' if page > 1 else ""
            )
            following = (
                f' · <a href="/admin?page={page + 1}">Next</a>' if page < last_page else ""
            )
            pager = (
                f"<p>Page {min(page, last_page)} of {last_page} · {previous}"
                f"Newest alerts first{following}</p>"
            )
        local_zone = ZoneInfo(settings.tz)
        alert_jobs = [job for alert in unresolved if (job := job_id(alert))]
        video_by_job = {}
        if alert_jobs:
            with sessions() as session:
                for job in session.scalars(
                    select(ProductionJob).where(ProductionJob.id.in_(alert_jobs))
                ):
                    result = job.payload.get("publication_result")
                    if isinstance(result, dict) and result.get("video_id"):
                        video_by_job[job.id] = str(result["video_id"])
        shorts_url = (
            f"https://studio.youtube.com/channel/{settings.youtube_channel_id}/videos/short"
            if settings.youtube_channel_id
            else None
        )

        def work_link(alert):
            linked_job = job_id(alert)
            video = video_by_job.get(linked_job) if linked_job else None
            if video:
                return (
                    f'<a href="https://studio.youtube.com/video/{escape(video)}/edit" '
                    f'title="{escape(video)}" target="_blank" rel="noreferrer">'
                    "Open the video</a>"
                )
            if shorts_url:
                return (
                    f'<a href="{escape(shorts_url)}" target="_blank" rel="noreferrer">'
                    "Channel · Shorts</a>"
                )
            return "—"

        def alert_row(alert):
            action = (
                f'<form action="/alerts/{escape(alert.id)}/resolve" method="post">'
                f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                '<button type="submit">Mark resolved</button></form>'
            )
            return (
                "<tr>"
                f"<td>{alert.created_at.astimezone(local_zone).strftime('%Y-%m-%d %H:%M')}</td>"
                f"<td><strong>{escape(KIND_LABELS.get(alert.kind, alert.kind))}</strong><br>"
                f"<small>{escape(alert.kind)}</small></td>"
                f"<td>{escape(alert.message)}</td>"
                f"<td>{work_link(alert)}</td>"
                f"<td>{action}</td>"
                "</tr>"
            )

        alert_rows = "".join(alert_row(alert) for alert in unresolved) or (
            '<tr><td colspan="5">No open alerts.</td></tr>'
        )

        def review_row(row):
            when = row["updated_at"].astimezone(local_zone).strftime("%Y-%m-%d %H:%M")
            video_link = (
                f'<a href="{escape(row["youtube_url"])}" target="_blank" rel="noreferrer">'
                "Open on YouTube</a>"
                if row["youtube_url"]
                else "—"
            )
            note = f"TikTok: {escape(row['tiktok_status'])}" if row["tiktok_status"] else ""
            if row["tiktok_removal"]:
                note = (note + " · " if note else "") + "TikTok: delete manually in the app"
            buttons = ""
            if row["review_state"] == "pending":
                base = "/review/" + escape(row["job_id"])
                for action, label in (
                    ("accept", "Accept"),
                    ("retract", "Retract"),
                    ("discard", "Never republish"),
                ):
                    buttons += (
                        f'<form style="display:inline" action="{base}/{action}" method="post">'
                        f'<input type="hidden" name="csrf" value="{escape(owner.csrf)}">'
                        f'<button type="submit">{label}</button></form> '
                    )
            return (
                "<tr>"
                f"<td>{when}</td>"
                f"<td>{video_link}<br><small>{escape(row['status'])}"
                f"{' · ' + note if note else ''}</small></td>"
                f"<td>{escape(row['category'])}<br>"
                f"<small>{escape(row['model'] or '?')} · review: "
                f"{escape(str(row['quality_review']))}</small></td>"
                f"<td><small>{escape(str(row['cost_usd'] or '?'))} USD</small></td>"
                f"<td>{escape(row['review_state'])}<br>{buttons}</td>"
                "</tr>"
            )

        review_rows = "".join(review_row(row) for row in review_queue()) or (
            '<tr><td colspan="5">No published video yet.</td></tr>'
        )
        review_error_line = (
            f'<p style="color:#ff9d9d">{escape(review_error)}</p>' if review_error else ""
        )
        return HTMLResponse(
            template.replace("{{jobs}}", jobs or "<li>No jobs yet</li>")
            .replace(
                "{{native_duration_seconds}}",
                escape(str(native_profile()["duration_seconds"])),
            )
            .replace("{{daily}}", data["daily_cap_usd"])
            .replace("{{monthly}}", data["monthly_cap_usd"])
            .replace("{{alerts}}", str(data["unresolved_alerts"]))
            .replace("{{alert_rows}}", alert_rows)
            .replace("{{alert_pager}}", pager)
            .replace("{{review_rows}}", review_rows)
            .replace("{{review_error}}", review_error_line)
            .replace("{{youtube_status}}", status)
            .replace("{{tiktok_status}}", tiktok_status_line)
            .replace("{{tiktok_actions}}", tiktok_actions)
            .replace("{{tiktok_jobs}}", tiktok_jobs)
            .replace("{{youtube_upload_status}}", upload_message)
            .replace("{{youtube_languages}}", translations)
            .replace("{{youtube_edit_status}}", edit_status)
            .replace("{{production_status}}", escape(scheduled))
            .replace("{{trends_weights}}", weights_status)
            .replace("{{trends_pending}}", trend_rows)
            .replace(
                "{{email_alert_status}}",
                (
                    "Email alerts active."
                    if data["email_alerts"]["ready"]
                    else "Email alerts prepared; sending access to configure."
                ),
            )
            .replace("{{owner_actions}}", actions),
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            },
        )

    return app


app = create_app()
