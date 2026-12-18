import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tsu.api import create_app
from tsu.config import Settings

TOKEN = "test-admin-token-with-at-least-32-characters"


@pytest.fixture
def client(local_engine):
    settings = Settings(_env_file=None, admin_token=TOKEN)
    with TestClient(create_app(settings, local_engine)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        yield client


def test_liveness_is_public(local_engine):
    client = TestClient(create_app(Settings(_env_file=None), local_engine))
    assert client.get("/health/live").json() == {"status": "alive"}
    assert client.get("/api/overview").status_code == 503


@pytest.mark.parametrize(
    "path",
    [
        "/admin",
        "/api/jobs",
        "/api/overview",
        "/api/alerts",
        "/api/capabilities",
        "/api/openapi.json",
        "/health/ready",
    ],
)
def test_all_admin_paths_protected(local_engine, path):
    client = TestClient(create_app(Settings(_env_file=None, admin_token=TOKEN), local_engine))
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer bad"}).status_code == 401


@pytest.mark.parametrize("cookie", [None, "invalid-session"])
def test_browser_admin_without_active_session_opens_login(local_engine, cookie):
    client = TestClient(create_app(Settings(_env_file=None, admin_token=TOKEN), local_engine))
    if cookie:
        client.cookies.set("__Host-tsu_owner", cookie)
    response = client.get("/admin", headers={"Accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert response.headers["cache-control"] == "no-store"
    login = client.get("/admin", headers={"Accept": "text/html"})
    assert login.status_code == 200 and login.url.path == "/login"
    assert "Owner sign in" in login.text and TOKEN not in login.text
    assert client.get("/api/overview", headers={"Accept": "text/html"}).status_code == 401
    assert (
        client.get(
            "/admin", headers={"Accept": "text/html", "Authorization": "Bearer bad"}
        ).status_code
        == 401
    )


def test_job_create_replay_conflict_and_restart(client, local_engine):
    headers = {"Idempotency-Key": "concept:one"}
    first = client.post("/api/jobs", json={"concept": "Symmetric liquid droplets"}, headers=headers)
    assert first.status_code == 201
    replay = client.post(
        "/api/jobs", json={"concept": "Symmetric liquid droplets"}, headers=headers
    )
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    assert (
        client.post("/api/jobs", json={"concept": "Other idea"}, headers=headers).status_code == 409
    )
    # New application instance uses the committed job; no broker was required.
    restarted = TestClient(create_app(Settings(_env_file=None, admin_token=TOKEN), local_engine))
    response = restarted.get(
        f"/api/jobs/{first.json()['id']}", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert response.json()["status"] == "queued"
    assert client.get("/api/overview").json()["jobs"] == {"queued": 1}


def test_input_validation(client):
    assert client.post("/api/jobs", json={"concept": "abc"}).status_code == 422
    assert (
        client.post(
            "/api/jobs",
            json={"concept": "abc", "publish": True},
            headers={"Idempotency-Key": "bad"},
        ).status_code
        == 422
    )
    assert client.get("/api/jobs?limit=101").status_code == 422
    assert client.get("/api/jobs/nonexistent").status_code == 404


def test_readiness_caps_and_admin(client):
    assert client.get("/health/ready").status_code == 200
    result = client.get("/api/overview").json()
    assert result["capabilities"]["generation_available"] is False
    assert result["capabilities"]["publishing_available"] is False
    assert result["daily_cap_usd"] == "0"
    profile = result["capabilities"]["production_profile"]
    assert profile["version"] == "native_audio_v7"
    assert profile["quality_review"] == "not_performed"
    assert profile["audio_mode"] == "native_ai_generated_audio"
    assert profile["duration_seconds"] == 8 and profile["clip_count"] == 1
    assert profile["postproduction"] is False and profile["master_preserved"]
    assert profile["minor_defects_tolerated"] and not profile["automatic_regeneration"]
    admin = client.get("/admin")
    assert admin.status_code == 200
    assert "Not connected" in admin.text
    assert "Scheduled production disabled" in admin.text
    assert "with AI audio" in admin.text
    assert TOKEN not in admin.text
    assert "no-store" in admin.headers["cache-control"]


def test_admin_page_lists_unresolved_alerts(client, local_engine):
    from tsu.db import make_sessions
    from tsu.models import Alert

    with make_sessions(local_engine).begin() as db:
        db.add(
            Alert(
                dedupe_key="problem",
                kind="awaiting_owner_review",
                message="Production job-9: needs review",
            )
        )
    admin = client.get("/admin")
    assert admin.status_code == 200
    assert "attend votre avis" in admin.text
    assert "Production job-9: needs review" in admin.text
    assert "awaiting_owner_review" in admin.text
    assert "No open alerts" not in admin.text
    assert "<th>When</th>" in admin.text and "<th>Work</th>" in admin.text
    assert admin.text.count("<tr>") >= 2
    assert "Mark resolved" in admin.text


def test_alert_resolve_api_hides_from_list(client, local_engine):
    from tsu.db import make_sessions
    from tsu.models import Alert

    with make_sessions(local_engine).begin() as db:
        db.add(
            Alert(
                dedupe_key="problem",
                kind="awaiting_owner_review",
                message="Production job-9: needs review",
            )
        )
    alert_id = client.get("/api/alerts").json()[0]["id"]
    assert client.post(f"/api/alerts/{alert_id}/resolve").json()["resolved"] is True
    assert client.get("/api/alerts").json() == []
    assert client.post("/api/alerts/missing/resolve").status_code == 404
    admin = client.get("/admin")
    assert "No open alerts" in admin.text


def test_browser_alert_resolve_requires_csrf_and_redirects(local_engine):
    import re
    from datetime import timedelta

    from tsu.db import make_sessions
    from tsu.models import Alert, OwnerSession, utcnow
    from tsu.security import OWNER_COOKIE, csrf_for, digest

    with make_sessions(local_engine).begin() as db:
        db.add(
            OwnerSession(
                token_hash=digest("session-raw"),
                secret_version=digest(TOKEN),
                expires_at=utcnow() + timedelta(hours=1),
            )
        )
        db.add(
            Alert(
                dedupe_key="problem",
                kind="awaiting_owner_review",
                message="Production job-9: needs review",
            )
        )
    client = TestClient(create_app(Settings(_env_file=None, admin_token=TOKEN), local_engine))
    client.cookies.set(OWNER_COOKIE, "session-raw")
    page = client.get("/admin", headers={"Accept": "text/html"})
    alert_id = re.search(r'action="/alerts/([^/]+)/resolve"', page.text).group(1)
    assert client.post(f"/alerts/{alert_id}/resolve", data={"csrf": "wrong"}).status_code == 403
    response = client.post(
        f"/alerts/{alert_id}/resolve", data={"csrf": csrf_for("session-raw", TOKEN)},
        follow_redirects=False,
    )
    assert response.status_code == 303 and response.headers["location"] == "/admin"
    assert "No open alerts" in client.get("/admin", headers={"Accept": "text/html"}).text


def test_alert_work_column_links_to_video_or_channel(local_engine):
    from tsu.db import make_sessions
    from tsu.models import Alert, ProductionJob

    settings = Settings(
        _env_file=None, admin_token=TOKEN, youtube_channel_id="UC8DbuevZRxVTWxltG9oDFRw"
    )
    with TestClient(create_app(settings, local_engine)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        with make_sessions(local_engine).begin() as db:
            db.add(
                ProductionJob(
                    id="published-job-0001",
                    idempotency_key="key-1",
                    payload_hash="hash-1",
                    payload={"publication_result": {"video_id": "abcVideoID12"}},
                )
            )
            db.add(
                Alert(
                    dedupe_key="production:published-job-0001:awaiting_owner_review",
                    kind="awaiting_owner_review",
                    message="Production published-job-0001: needs review",
                )
            )
            db.add(
                Alert(
                    dedupe_key="problem-no-video",
                    kind="awaiting_owner_review",
                    message="Production unpublished-job-1: needs review",
                )
            )
        page = client.get("/admin").text
        assert "https://studio.youtube.com/video/abcVideoID12/edit" in page
        assert "Open the video" in page
        assert "https://studio.youtube.com/channel/UC8DbuevZRxVTWxltG9oDFRw/videos/short" in page
        assert "Channel · Shorts" in page
        assert "/api/jobs/" not in page


def test_admin_alerts_pagination(client, local_engine):
    from tsu.db import make_sessions
    from tsu.models import Alert

    with make_sessions(local_engine).begin() as db:
        from datetime import timedelta

        from tsu.models import utcnow

        for index in range(21):
            db.add(
                Alert(
                    dedupe_key=f"problem-{index}",
                    kind="awaiting_owner_review",
                    message=f"Production job-{index}: needs review",
                    created_at=utcnow() - timedelta(minutes=index),
                )
            )
    first = client.get("/admin")
    assert "Page 1 of 2" in first.text and "Next" in first.text
    assert "job-0: needs review" in first.text and "job-20: needs review" not in first.text
    second = client.get("/admin?page=2")
    assert "Previous" in second.text and "Next" not in second.text
    assert "job-20: needs review" in second.text


def test_api_snapshot(client):
    stored = json.loads((Path(__file__).resolve().parents[1] / "docs/openapi.json").read_text())
    assert client.get("/api/openapi.json").json() == stored
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
