"""Owner email alerts with durable intent and conservative handling of lost SMTP replies."""

import argparse
import hashlib
import json
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import format_datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from tsu.config import Settings
from tsu.db import make_engine, make_sessions
from tsu.models import Alert, SystemSetting, utcnow

# Shared with the admin page so the studio and the emails use the same wording.
KIND_LABELS = {
    "notification_test": (
        "Message d’essai : la liaison d’alerte du studio est en cours de vérification."
    ),
    "cost_reconciliation": "Une dépense doit être rapprochée.",
    "budget_blocked": "Le budget disponible ne permet pas de poursuivre.",
    "budget_exhausted": "Le budget disponible ne permet pas de poursuivre.",
    "cost_overrun": "La production est arrêtée après un dépassement de coût.",
    "awaiting_local_edit": "Une vidéo attend une correction au montage.",
    "awaiting_owner_review": "Une vidéo attend votre avis.",
    "awaiting_publication_authorization": (
        "Une vidéo terminée attend votre autorisation de publication."
    ),
    "rejected": "Une vidéo générée n’a pas passé le contrôle de qualité.",
    "tiktok_owner_attention": "La publication TikTok attend votre attention.",
    "buffer_owner_attention": (
        "La publication publique TikTok via Buffer attend votre attention."
    ),
    "publication_complete": (
        "Nouvelle vidéo publiée : passez la revoir dans le studio."
    ),
}

KIND_SUBJECTS = {
    "notification_test": "message d’essai de la liaison d’alerte",
    "cost_reconciliation": "une dépense à rapprocher",
    "budget_blocked": "budget insuffisant : production en pause",
    "budget_exhausted": "budget insuffisant : production en pause",
    "cost_overrun": "dépassement de coût : production arrêtée",
    "awaiting_local_edit": "une vidéo attend une correction au montage",
    "awaiting_owner_review": "une vidéo attend votre avis",
    "awaiting_publication_authorization": "publication en attente de votre autorisation",
    "rejected": "une vidéo n’a pas passé le contrôle qualité",
    "tiktok_owner_attention": "publication TikTok : attention requise",
    "buffer_owner_attention": "publication publique TikTok (Buffer) : attention requise",
    "publication_complete": "vidéo publiée : liens dans le détail",
}

# Alert messages on these kinds are studio-authored text (no provider body, no
# prompt, no credential). Other kinds may embed provider detail and stay in the
# studio only: the email never carries a raw provider error or a secret.
SAFE_MESSAGE_KINDS = set(KIND_LABELS) - {"notification_test"}

_JOB_IN_MESSAGE = re.compile(r"(?:Production|Job) ([\w-]{8,64})[:\s]")


def readiness(settings):
    configured = all(
        (
            settings.smtp_host,
            settings.smtp_from,
            settings.smtp_user,
            settings.smtp_password.get_secret_value(),
            settings.alert_email_to,
        )
    )
    return {
        "enabled": settings.alert_email_enabled,
        "configured": bool(configured),
        "recipient": settings.alert_email_to,
        "ready": bool(configured and settings.alert_email_enabled),
    }


def origin(settings):
    return settings.public_origin.rstrip("/") or "https://studio.technoinno.live"


def job_id(alert):
    if alert.dedupe_key.startswith("budget:"):
        return alert.dedupe_key.split(":", 1)[1][:64] or None
    if alert.dedupe_key.startswith("production:"):
        # dedupe key format is production:{job_id}:{status}
        return alert.dedupe_key.split(":", 2)[1][:64] or None
    match = _JOB_IN_MESSAGE.search(alert.message)
    return match.group(1) if match else None


def local_timestamp(settings, moment):
    return moment.astimezone(ZoneInfo(settings.tz)).strftime("%Y-%m-%d %H:%M")


def message(settings, alert):
    output = EmailMessage()
    label = KIND_LABELS.get(alert.kind, "Une opération du studio nécessite votre attention.")
    output["Subject"] = "TechnoInno Studio : " + KIND_SUBJECTS.get(
        alert.kind, "une vérification est nécessaire"
    )
    output["From"] = settings.smtp_from
    output["To"] = settings.alert_email_to
    output["Date"] = format_datetime(utcnow())
    output["Message-ID"] = f"<tsu-alert-{alert.id}@studio.technoinno.live>"
    # Never include provider errors, prompts, credentials or user-supplied message text.
    base = settings.public_origin.rstrip("/") or "https://studio.technoinno.live"
    lines = [
        "Bonjour,",
        "",
        label,
        "",
        f"Type d’alerte : {alert.kind}",
        f"Alerte enregistrée le {local_timestamp(settings, alert.created_at)} ({settings.tz}).",
    ]
    if alert.kind in SAFE_MESSAGE_KINDS:
        lines += ["", f"Détail : {alert.message}"]
    else:
        lines += [
            "",
            "La cause technique complète reste visible dans le studio : par prudence, "
            "le courriel n’emporte jamais une erreur brute ni un secret.",
        ]
    job = job_id(alert)
    if job:
        lines += [
            "",
            f"Travail concerné : {job}",
            f"Voir ce travail : {base}/api/jobs/{job}",
        ]
    lines += [
        "",
        f"Toutes les alertes en cours : {base}/api/alerts",
        f"Studio : {base}/admin",
        "",
        "Aucune nouvelle génération payante n’est lancée par cette notification.",
    ]
    output.set_content("\n".join(lines) + "\n")
    return output


def send(settings, output, *, ssl_context=None):
    context = ssl_context or ssl.create_default_context()
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError("Email delivery requires verified TLS")
    connection = None
    try:
        if settings.smtp_security == "ssl":
            connection = smtplib.SMTP_SSL(
                settings.smtp_host, settings.smtp_port, timeout=10, context=context
            )
        else:
            connection = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
            connection.starttls(context=context)
        connection.login(settings.smtp_user, settings.smtp_password.get_secret_value())
        refused = connection.send_message(output)
        if refused:
            raise RuntimeError("The owner recipient was not accepted")
        # SMTP acceptance is not evidence that the recipient's inbox received it.
    finally:
        if connection:
            connection.close()


def deliver(settings, engine, *, ssl_context=None, limit=10):
    if not readiness(settings)["ready"]:
        return {"accepted": 0, "uncertain": 0, "disabled_or_unconfigured": True}
    sessions = make_sessions(engine)
    with sessions() as db:
        pending = list(
            db.scalars(
                select(Alert).where(Alert.resolved.is_(False)).order_by(Alert.created_at, Alert.id)
            )
        )
    accepted = uncertain = 0
    destination = hashlib.sha256(settings.alert_email_to.encode()).hexdigest()
    for alert in pending:
        if accepted + uncertain >= limit:
            break
        key = "email-alert:" + alert.id
        with sessions.begin() as db:
            # A conflicting insert is rolled back before SMTP. No duplicate send.
            if db.get(SystemSetting, key):
                continue
            db.add(
                SystemSetting(
                    key=key,
                    value={
                        "stage": "attempting",
                        "recipient_sha256": destination,
                        "at": utcnow().isoformat(),
                    },
                )
            )
        try:
            send(settings, message(settings, alert), ssl_context=ssl_context)
        except Exception:
            stage = "uncertain"
            uncertain += 1
        else:
            stage = "smtp_accepted"
            accepted += 1
        with sessions.begin() as db:
            state = db.get(SystemSetting, key)
            state.value = {**state.value, "stage": stage}
    return {"accepted": accepted, "uncertain": uncertain, "disabled_or_unconfigured": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send-authorized-pending-alerts", action="store_true")
    args = parser.parse_args()
    settings = Settings()
    if not args.send_authorized_pending_alerts:
        print(json.dumps(readiness(settings)))
        return
    engine = make_engine(settings.database_url.get_secret_value())
    try:
        print(json.dumps(deliver(settings, engine)))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
