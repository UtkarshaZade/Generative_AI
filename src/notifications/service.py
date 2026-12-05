"""Notification orchestration with de-duplication and non-fatal Telegram delivery."""

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from uuid import uuid4

from src.notifications.store import (
    DEFAULT_NOTIFICATIONS_DB_PATH,
    claim_failed_notification_retry,
    create_notification,
    get_notification,
    update_telegram_status,
)
from src.notifications.telegram import TelegramClient


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def load_local_dotenv(dotenv_path: Optional[Path] = None) -> None:
    """Load simple KEY=VALUE pairs without overriding the process environment."""
    path = Path(dotenv_path) if dotenv_path else PROJECT_ROOT / ".env"
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def telegram_client() -> TelegramClient:
    load_local_dotenv()
    return TelegramClient(
        os.environ.get("TELEGRAM_BOT_TOKEN"),
        os.environ.get("TELEGRAM_CHAT_ID"),
    )


def save_chat_id_to_dotenv(
    chat_id: str,
    *,
    confirmed: bool,
    dotenv_path: Optional[Path] = None,
) -> None:
    """Atomically save a user-confirmed numeric private chat ID without exposing the token."""
    if not confirmed:
        raise ValueError("Confirm the selected recipient before saving.")
    chat_id = str(chat_id).strip()
    if not re.fullmatch(r"\d+", chat_id):
        raise ValueError("Select a valid private chat ID.")
    path = Path(dotenv_path) if dotenv_path else PROJECT_ROOT / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    updated = []
    chat_id_written = False
    for line in lines:
        if line.strip().partition("=")[0].strip() == "TELEGRAM_CHAT_ID":
            if not chat_id_written:
                updated.append(f"TELEGRAM_CHAT_ID={chat_id}")
                chat_id_written = True
        else:
            updated.append(line)
    if not chat_id_written:
        if updated and updated[-1].strip():
            updated.append("")
        updated.append(f"TELEGRAM_CHAT_ID={chat_id}")

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            delete=False,
            dir=path.parent,
            prefix=".env.",
            suffix=".tmp",
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write("\n".join(updated) + "\n")
        if os.name != "nt":
            os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()
    os.environ["TELEGRAM_CHAT_ID"] = chat_id


def notify(
    *,
    event_type: str,
    message: str,
    source_mode: str,
    recommendation_id: Optional[str] = None,
    dedupe_key: Optional[str] = None,
    send_telegram: bool = False,
    db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
) -> Dict[str, Any]:
    """Persist first, then optionally deliver to Telegram without raising on failure."""
    key = dedupe_key or (
        f"{source_mode}:{recommendation_id}:{event_type}"
        if recommendation_id
        else f"{source_mode}:{event_type}:{uuid4()}"
    )
    notification, created = create_notification(
        recommendation_id=recommendation_id,
        event_type=event_type,
        source_mode=source_mode,
        message=message,
        dedupe_key=key,
        db_path=db_path,
    )
    if not created or not send_telegram:
        return notification

    client = telegram_client()
    if not client.configured:
        status = {"status": "not_configured", "detail": "Telegram is not configured."}
    else:
        status = client.send_message(
            f"[{source_mode.title()}] {event_type.replace('_', ' ').title()}\n{message}"
        )
    update_telegram_status(
        notification["notification_id"],
        status["status"],
        status.get("detail"),
        db_path=db_path,
    )
    notification["telegram_status"] = status["status"]
    notification["telegram_detail"] = status.get("detail")
    if status["status"] in {"sent", "failed"}:
        notification["telegram_attempt_count"] = (
            int(notification.get("telegram_attempt_count", 0)) + 1
        )
    return notification


def retry_telegram_delivery(
    notification_id: str,
    *,
    db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
) -> Dict[str, Any]:
    """Retry failed delivery once; a successful or concurrently retried event is never resent."""
    record = get_notification(notification_id, db_path=db_path)
    if record is None:
        raise ValueError("Notification was not found.")
    if record["telegram_status"] == "sent":
        return record
    if not claim_failed_notification_retry(notification_id, db_path=db_path):
        return get_notification(notification_id, db_path=db_path) or record

    client = telegram_client()
    if not client.configured:
        status = {
            "status": "not_configured",
            "detail": "Telegram is not configured; no delivery was attempted.",
        }
    else:
        status = client.send_message(
            f"[{record['source_mode'].title()}] "
            f"{record['event_type'].replace('_', ' ').title()}\n{record['message']}"
        )
    update_telegram_status(
        notification_id,
        status["status"],
        status.get("detail"),
        db_path=db_path,
    )
    return get_notification(notification_id, db_path=db_path) or record


def notify_analysis(
    records: Iterable[Dict[str, Any]],
    *,
    source_mode: str,
    run_id: Optional[str] = None,
    db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
) -> Dict[str, Any]:
    """Create per-recommendation in-app events and only one Telegram run summary."""
    records = list(records)
    actionable = 0
    approval_required = 0
    escalated = 0
    for record in records:
        recommendation_id = record.get("recommendation_id")
        if not recommendation_id:
            continue
        decision = record.get("decision_status", record.get("status", "unknown"))
        actions = record.get("chosen_actions") or []
        if decision == "accepted" and actions:
            actionable += 1
            notify(
                event_type="actionable_recommendation",
                recommendation_id=recommendation_id,
                source_mode=source_mode,
                message=(
                    f"VM {record.get('vm_id')} has an actionable recommendation: "
                    f"{', '.join(actions)}. Estimated monthly savings: "
                    f"${float(record.get('estimated_monthly_savings') or 0):,.2f}."
                ),
                db_path=db_path,
            )
        if record.get("authorization_required"):
            approval_required += 1
            notify(
                event_type="approval_required",
                recommendation_id=recommendation_id,
                source_mode=source_mode,
                message=(
                    f"VM {record.get('vm_id')} requires human authorization. "
                    f"Reasons: {', '.join(record.get('authorization_reasons') or []) or 'review required'}."
                ),
                db_path=db_path,
            )
        if decision == "escalate":
            escalated += 1
            notify(
                event_type="arbitration_escalation",
                recommendation_id=recommendation_id,
                source_mode=source_mode,
                message=(
                    f"VM {record.get('vm_id')} was escalated for human review. "
                    "Approval alone does not resolve the arbitration escalation."
                ),
                db_path=db_path,
            )

    summary = (
        f"Analysis completed: {len(records)} recommendations; {actionable} actionable; "
        f"{approval_required} require approval; {escalated} escalated."
    )
    return notify(
        event_type="analysis_run_summary",
        source_mode=source_mode,
        message=summary,
        dedupe_key=f"{source_mode}:analysis:{run_id or uuid4()}",
        send_telegram=True,
        db_path=db_path,
    )


def send_test_notification(
    *, source_mode: str, db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH
) -> Dict[str, Any]:
    return notify(
        event_type="telegram_test",
        source_mode=source_mode,
        message="Test notification from AI Cloud Waste Negotiator.",
        dedupe_key=f"{source_mode}:telegram_test:{uuid4()}",
        send_telegram=True,
        db_path=db_path,
    )


def record_research_authorization_decision(
    recommendation_id: str,
    decision: str,
    reviewer: str,
    comment: Optional[str] = None,
    *,
    db_path: Optional[Path] = None,
    notifications_db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
    send_telegram: bool = True,
) -> Dict[str, Any]:
    """Persist a research decision first, then issue a non-fatal notification."""
    from src.persistence import get_recommendation, record_authorization_decision

    audit = record_authorization_decision(
        recommendation_id,
        decision,
        reviewer,
        comment,
        db_path=db_path,
    )
    record = get_recommendation(recommendation_id, db_path=db_path)
    notification_error = _notify_authorization(
        record,
        audit,
        "research",
        notifications_db_path,
        send_telegram,
    )
    if notification_error:
        audit["notification_error"] = notification_error
    return audit


def record_live_authorization_decision(
    recommendation_id: str,
    decision: str,
    reviewer: str,
    comment: Optional[str] = None,
    *,
    db_path: Path,
    notifications_db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
    send_telegram: bool = True,
) -> Dict[str, Any]:
    """Persist a live authorization decision with no cloud/execution side effect."""
    from src.cloud.live_store import (
        decide_live_authorization,
        get_live_recommendation,
    )

    audit = decide_live_authorization(
        recommendation_id,
        decision,
        reviewer,
        comment,
        db_path=db_path,
    )
    record = get_live_recommendation(recommendation_id, db_path=db_path)
    notification_error = _notify_authorization(
        record,
        audit,
        "live",
        notifications_db_path,
        send_telegram,
    )
    if notification_error:
        audit["notification_error"] = notification_error
    return audit


def _notify_authorization(
    record: Optional[Dict[str, Any]],
    audit: Dict[str, Any],
    source_mode: str,
    notifications_db_path: Path,
    send_telegram: bool,
) -> Optional[str]:
    if not record:
        return "Authorization was saved, but its recommendation record could not be reloaded for notification."
    status_field = "decision_status" if source_mode == "research" else "status"
    event_type = (
        "recommendation_approved"
        if audit["decision"] == "approved"
        else "recommendation_rejected"
    )
    message = (
        f"{source_mode.title()} recommendation for VM {record.get('vm_id')} was "
        f"{audit['decision']} by {audit['reviewer']}."
    )
    if audit.get("comment"):
        message += f" Comment/reason: {audit['comment']}."
    if source_mode == "live":
        message += " Authorization only; no GCP resource was changed."
    elif record.get(status_field) == "escalate":
        message += " The arbitration escalation remains unresolved."
    elif audit["decision"] == "rejected":
        message += " The recommendation will not execute."
    try:
        notify(
            event_type=event_type,
            recommendation_id=audit["recommendation_id"],
            source_mode=source_mode,
            message=message,
            send_telegram=send_telegram,
            db_path=notifications_db_path,
        )
    except Exception:
        return (
            "Authorization was saved, but the notification could not be persisted. "
            "The authorization decision remains in effect."
        )
    return None
