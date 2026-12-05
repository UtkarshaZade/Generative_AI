import sqlite3
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import requests

from src.cloud.live_store import (
    get_live_authorization_audit,
    initialize_live_db,
)
from src.notifications.service import (
    load_local_dotenv,
    notify,
    notify_analysis,
    retry_telegram_delivery,
    save_chat_id_to_dotenv,
)
from src.notifications.store import (
    get_notification,
    list_notifications,
    mark_all_notifications_read,
    mark_notification_read,
    unread_notification_count,
)
from src.notifications.telegram import TelegramClient
from src.persistence import (
    get_authorization_audit,
    get_recommendation,
    record_authorization_decision,
    save_recommendation,
)
from src.simulated_execution import execute_recommendation


def _save_recommendation(tmp_path, *, status="accepted", decision="pending"):
    db_path = tmp_path / "research.db"
    explanation = {
        "structured": {
            "vm_id": "vm-approve",
            "status": status,
            "selected_actions": ["DOWNSIZE_SKU"],
            "current_configuration": {"vCPU_bucket": "8", "RAM_bucket_GB": "32"},
            "proposed_configurations": [
                {"action": "DOWNSIZE_SKU", "configuration": {"vCPU_bucket": "4"}}
            ],
            "estimated_monthly_savings": 125.0,
            "confidence": 0.9,
            "risk_penalty": 2.0,
            "arbitration_score": 110.5,
            "rounds_used": 1,
        },
        "text": "Recommendation explanation",
    }
    recommendation_id = save_recommendation(
        explanation,
        {
            "authorization_required": True,
            "authorization_status": decision,
            "reasons": ["estimated_monthly_savings_at_or_above_threshold"],
        },
        db_path=db_path,
    )
    return db_path, recommendation_id


def _live_recommendation(db_path, recommendation_id="live-rec-1"):
    initialize_live_db(db_path)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO live_recommendations (
                recommendation_id, project_id, vm_id, resource_json, status,
                chosen_actions_json, current_configuration_json,
                proposed_configuration_json, estimated_monthly_savings,
                confidence, risk_penalty, arbitration_score, rounds_used,
                explanation_text, explanation_json, authorization_required,
                authorization_status, authorization_reasons_json, created_at
            ) VALUES (?, 'gcp-project', 'gce-1', '{}', 'accepted', '[]', '{}',
                '[]', 125, .9, 2, 110.5, 1, 'Review', '{}', 1, 'pending',
                '[\"threshold\"]', '2026-01-01T00:00:00Z')
            """,
            (recommendation_id,),
        )


def test_notification_creation_is_deduplicated(tmp_path):
    db_path = tmp_path / "notifications.db"
    first = notify(
        event_type="actionable_recommendation",
        message="Action available",
        source_mode="research",
        recommendation_id="rec-1",
        db_path=db_path,
    )
    replay = notify(
        event_type="actionable_recommendation",
        message="Action available",
        source_mode="research",
        recommendation_id="rec-1",
        db_path=db_path,
    )

    assert first["notification_id"] == replay["notification_id"]
    assert len(list_notifications(db_path=db_path)) == 1
    assert unread_notification_count(db_path=db_path) == 1


def test_telegram_success_and_failure_are_reported_without_secrets():
    class Response:
        def __init__(self, ok=True, status_error=None):
            self._ok = ok
            self.status_error = status_error

        def raise_for_status(self):
            if self.status_error:
                raise self.status_error

        def json(self):
            return {"ok": self._ok}

    success_session = SimpleNamespace(
        post=lambda *args, **kwargs: Response(),
    )
    success = TelegramClient(
        "private-token", "chat-1", session=success_session
    ).send_message("hello")
    assert success["status"] == "sent"

    failure_session = SimpleNamespace(
        post=lambda *args, **kwargs: (_ for _ in ()).throw(
            requests.Timeout("private-token should not leak")
        )
    )
    failure = TelegramClient(
        "private-token", "chat-1", session=failure_session
    ).send_message("hello")
    assert failure["status"] == "failed"
    assert "private-token" not in failure["detail"]

    rejected_response = TelegramClient(
        "private-token",
        "chat-1",
        session=SimpleNamespace(post=lambda *args, **kwargs: Response(ok=False)),
    ).send_message("hello")
    assert rejected_response["status"] == "failed"
    assert "private-token" not in rejected_response["detail"]


def test_local_dotenv_loading_does_not_override_process_environment(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=file-token\nTELEGRAM_CHAT_ID='chat-from-file'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "process-token")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    load_local_dotenv(env_file)

    assert os.environ["TELEGRAM_BOT_TOKEN"] == "process-token"
    assert os.environ["TELEGRAM_CHAT_ID"] == "chat-from-file"


def test_telegram_get_me_and_private_chat_discovery_hide_credentials():
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    def get(url, **kwargs):
        assert kwargs["timeout"] == 8.0
        if url.endswith("/getMe"):
            return Response({
                "ok": True,
                "result": {
                    "id": 123, "is_bot": True, "first_name": "FinOps",
                    "username": "finops_bot",
                },
            })
        return Response({
            "ok": True,
            "result": [
                {"message": {"chat": {
                    "id": 55, "type": "private", "first_name": "Ada", "username": "ada"
                }}},
                {"message": {"chat": {"id": -9, "type": "group", "title": "Ignored"}}},
                {"message": {"chat": {
                    "id": 55, "type": "private", "first_name": "Ada", "last_name": "Lovelace"
                }}},
            ],
        })

    client = TelegramClient(
        "private-token",
        None,
        session=SimpleNamespace(get=get),
    )
    identity = client.get_me()
    discovered = client.get_updates()

    assert identity == {
        "ok": True, "bot_username": "finops_bot", "bot_name": "FinOps"
    }
    assert discovered["chats"] == [{
        "chat_id": "55", "name": "Ada Lovelace", "username": None
    }]
    assert "private-token" not in repr(identity)
    assert "private-token" not in repr(discovered)


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": False, "description": "private-token invalid"},
        {"ok": True, "result": {}},
    ],
)
def test_telegram_discovery_reports_api_and_malformed_responses_safely(payload):
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    client = TelegramClient(
        "private-token", None, session=SimpleNamespace(get=lambda *_args, **_kwargs: Response())
    )
    result = client.get_updates()
    bot = client.get_me()
    assert result["ok"] is False
    assert bot["ok"] is False
    assert "private-token" not in result["error"]
    assert "private-token" not in bot["error"]


def test_telegram_chat_discovery_handles_no_updates_and_missing_token():
    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True, "result": []}

    empty = TelegramClient(
        "private-token",
        None,
        session=SimpleNamespace(get=lambda *_args, **_kwargs: Response()),
    ).get_updates()
    missing = TelegramClient(None, None).get_updates()

    assert empty == {"ok": True, "chats": [], "updates_found": 0}
    assert missing == {
        "ok": False,
        "error": "Telegram bot token is missing from .env.",
    }


def test_save_chat_id_requires_confirmation_and_preserves_env_settings(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=secret-token\nOTHER_SETTING=value\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Confirm"):
        save_chat_id_to_dotenv("12345", confirmed=False, dotenv_path=env_file)
    with pytest.raises(ValueError, match="valid private chat ID"):
        save_chat_id_to_dotenv("not-a-chat", confirmed=True, dotenv_path=env_file)

    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    save_chat_id_to_dotenv("12345", confirmed=True, dotenv_path=env_file)
    stored = env_file.read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN=secret-token" in stored
    assert "OTHER_SETTING=value" in stored
    assert "TELEGRAM_CHAT_ID=12345" in stored
    assert os.environ["TELEGRAM_CHAT_ID"] == "12345"


def test_failed_telegram_delivery_can_retry_once_and_success_is_not_resent(
    tmp_path, monkeypatch
):
    notifications_db = tmp_path / "notifications.db"

    class FailedTelegram:
        configured = True

        def send_message(self, _message):
            return {"status": "failed", "detail": "Temporary failure."}

    monkeypatch.setattr(
        "src.notifications.service.telegram_client", lambda: FailedTelegram()
    )
    first = notify(
        event_type="analysis_run_summary",
        message="Run finished",
        source_mode="research",
        send_telegram=True,
        db_path=notifications_db,
    )
    assert first["telegram_status"] == "failed"

    successful_sends = []

    class SuccessfulTelegram:
        configured = True

        def send_message(self, message):
            successful_sends.append(message)
            return {"status": "sent", "detail": "Delivered."}

    monkeypatch.setattr(
        "src.notifications.service.telegram_client", lambda: SuccessfulTelegram()
    )
    retried = retry_telegram_delivery(
        first["notification_id"], db_path=notifications_db
    )
    repeated = retry_telegram_delivery(
        first["notification_id"], db_path=notifications_db
    )

    assert retried["telegram_status"] == "sent"
    assert retried["telegram_attempt_count"] == 2
    assert repeated["telegram_status"] == "sent"
    assert len(successful_sends) == 1
    assert get_notification(first["notification_id"], db_path=notifications_db)[
        "telegram_status"
    ] == "sent"


def test_concurrent_telegram_retries_claim_delivery_only_once(tmp_path, monkeypatch):
    notifications_db = tmp_path / "notifications.db"

    class FailedTelegram:
        configured = True

        def send_message(self, _message):
            return {"status": "failed", "detail": "Temporary failure."}

    monkeypatch.setattr(
        "src.notifications.service.telegram_client", lambda: FailedTelegram()
    )
    notice = notify(
        event_type="analysis_run_summary",
        message="Run finished",
        source_mode="research",
        send_telegram=True,
        db_path=notifications_db,
    )
    successful_sends = []
    start = threading.Barrier(2)

    class SuccessfulTelegram:
        configured = True

        def send_message(self, _message):
            successful_sends.append(True)
            time.sleep(0.1)
            return {"status": "sent", "detail": "Delivered."}

    monkeypatch.setattr(
        "src.notifications.service.telegram_client", lambda: SuccessfulTelegram()
    )

    def retry():
        start.wait()
        return retry_telegram_delivery(
            notice["notification_id"], db_path=notifications_db
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: retry(), range(2)))

    assert len(successful_sends) == 1
    assert {result["telegram_status"] for result in results} <= {"sent", "retrying"}
    assert get_notification(
        notice["notification_id"], db_path=notifications_db
    )["telegram_status"] == "sent"


def test_notification_delivery_status_saved_and_analysis_sends_one_summary(
    tmp_path, monkeypatch
):
    calls = []

    class FakeTelegram:
        configured = True

        def send_message(self, message):
            calls.append(message)
            return {"status": "sent", "detail": "Telegram message delivered."}

    monkeypatch.setattr(
        "src.notifications.service.telegram_client", lambda: FakeTelegram()
    )
    records = [
        {
            "recommendation_id": f"rec-{index}",
            "vm_id": f"vm-{index}",
            "decision_status": "accepted",
            "chosen_actions": ["DOWNSIZE_SKU"],
            "authorization_required": True,
            "authorization_reasons": ["threshold"],
            "estimated_monthly_savings": 125.0,
        }
        for index in range(300)
    ]

    summary = notify_analysis(
        records,
        source_mode="research",
        run_id="run-1",
        db_path=tmp_path / "notifications.db",
    )
    notifications = list_notifications(db_path=tmp_path / "notifications.db", limit=1000)

    assert len(calls) == 1
    assert summary["telegram_status"] == "sent"
    assert sum(item["event_type"] == "analysis_run_summary" for item in notifications) == 1
    assert sum(item["event_type"] == "actionable_recommendation" for item in notifications) == 300
    assert sum(item["event_type"] == "approval_required" for item in notifications) == 300


def test_telegram_delivery_failure_does_not_interrupt_notification(tmp_path, monkeypatch):
    class FakeTelegram:
        configured = True

        def send_message(self, _message):
            return {"status": "failed", "detail": "Telegram request failed."}

    monkeypatch.setattr(
        "src.notifications.service.telegram_client", lambda: FakeTelegram()
    )
    record = notify(
        event_type="recommendation_approved",
        message="Approval saved",
        source_mode="research",
        recommendation_id="rec-approved",
        send_telegram=True,
        db_path=tmp_path / "notifications.db",
    )
    assert record["telegram_status"] == "failed"
    assert len(list_notifications(db_path=tmp_path / "notifications.db")) == 1


def test_notifications_can_be_marked_read_and_filtered_by_mode(tmp_path):
    db_path = tmp_path / "notifications.db"
    research = notify(
        event_type="analysis_run_summary",
        message="Research run",
        source_mode="research",
        db_path=db_path,
    )
    notify(
        event_type="analysis_run_summary",
        message="Live run",
        source_mode="live",
        db_path=db_path,
    )

    assert unread_notification_count(source_mode="research", db_path=db_path) == 1
    assert mark_notification_read(research["notification_id"], db_path=db_path)
    assert unread_notification_count(source_mode="research", db_path=db_path) == 0
    assert len(list_notifications(source_mode="live", db_path=db_path)) == 1
    assert mark_all_notifications_read(db_path=db_path) == 1


def test_research_approval_and_rejection_are_audited_and_one_time(tmp_path):
    db_path, recommendation_id = _save_recommendation(tmp_path)
    audit = record_authorization_decision(
        recommendation_id,
        "approved",
        "reviewer-a",
        "Looks safe",
        db_path=db_path,
    )

    stored = get_recommendation(recommendation_id, db_path=db_path)
    assert stored["authorization_status"] == "approved"
    assert get_authorization_audit(recommendation_id, db_path=db_path)["comment"] == "Looks safe"
    assert audit["reviewer"] == "reviewer-a"
    with pytest.raises(ValueError, match="already has a decision"):
        record_authorization_decision(
            recommendation_id, "rejected", "reviewer-b", "Changed mind", db_path=db_path
        )

    rejected_db, rejected_id = _save_recommendation(tmp_path / "other", decision="pending")
    with pytest.raises(ValueError, match="rejection reason"):
        record_authorization_decision(
            rejected_id, "rejected", "reviewer-a", "", db_path=rejected_db
        )
    rejection = record_authorization_decision(
        rejected_id, "rejected", "reviewer-a", "Not acceptable", db_path=rejected_db
    )
    assert rejection["decision"] == "rejected"
    assert get_recommendation(rejected_id, db_path=rejected_db)["authorization_status"] == "rejected"


def test_rejected_recommendation_never_executes(tmp_path):
    db_path, recommendation_id = _save_recommendation(tmp_path)
    record_authorization_decision(
        recommendation_id, "rejected", "reviewer-a", "Do not apply", db_path=db_path
    )
    record = get_recommendation(recommendation_id, db_path=db_path)

    result = execute_recommendation(
        record,
        {"authorization_required": True, "authorization_status": "rejected"},
        db_path=db_path,
    )

    assert result["execution_status"] == "not_executed"
    assert "rejected" in result["execution_message"]
    assert get_recommendation(recommendation_id, db_path=db_path)["execution_status"] == "not_executed"
    replay_with_conflicting_input = execute_recommendation(
        get_recommendation(recommendation_id, db_path=db_path),
        {"authorization_required": True, "authorization_status": "approved"},
        db_path=db_path,
    )
    assert replay_with_conflicting_input["execution_status"] == "not_executed"


def test_approved_escalation_remains_unresolved_and_does_not_execute(tmp_path):
    db_path, recommendation_id = _save_recommendation(
        tmp_path, status="escalate", decision="pending"
    )
    record_authorization_decision(
        recommendation_id, "approved", "reviewer-a", "Review approval", db_path=db_path
    )
    record = get_recommendation(recommendation_id, db_path=db_path)

    result = execute_recommendation(
        record,
        {"authorization_required": True, "authorization_status": "approved"},
        db_path=db_path,
    )

    assert record["decision_status"] == "escalate"
    assert result["execution_status"] == "pending_approval"
    assert "escalation remains unresolved" in result["execution_message"]


def test_live_approval_audit_isolated_and_has_no_cloud_execution_path(tmp_path, monkeypatch):
    live_db = tmp_path / "live.db"
    research_db, research_id = _save_recommendation(tmp_path / "research")
    _live_recommendation(live_db)
    monkeypatch.setattr(
        "src.cloud.gce_client.GCEClient.discover_instances",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Live approval must not call Compute Engine")
        ),
    )

    from src.notifications.service import record_live_authorization_decision

    audit = record_live_authorization_decision(
        "live-rec-1",
        "approved",
        "live-reviewer",
        "Read-only approval",
        db_path=live_db,
        notifications_db_path=tmp_path / "notifications.db",
        send_telegram=False,
    )
    with pytest.raises(ValueError, match="already has a decision"):
        record_live_authorization_decision(
            "live-rec-1", "rejected", "another-reviewer", "Conflict", db_path=live_db
        )
    assert audit["reviewer"] == "live-reviewer"
    assert get_live_authorization_audit("live-rec-1", db_path=live_db)["comment"] == "Read-only approval"
    assert get_recommendation(research_id, db_path=research_db)["authorization_status"] == "pending"
    live_notifications = list_notifications(
        source_mode="live", db_path=tmp_path / "notifications.db"
    )
    assert len(live_notifications) == 1
    assert live_notifications[0]["event_type"] == "recommendation_approved"
    with sqlite3.connect(live_db) as connection:
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert tables == {"live_recommendations", "live_authorization_audit"}


def test_notification_is_created_only_after_successful_manual_authorization(tmp_path):
    db_path, recommendation_id = _save_recommendation(tmp_path)
    notifications_db = tmp_path / "notifications.db"

    from src.notifications.service import record_research_authorization_decision

    record_research_authorization_decision(
        recommendation_id,
        "approved",
        "reviewer-a",
        "Approved after review",
        db_path=db_path,
        notifications_db_path=notifications_db,
        send_telegram=False,
    )

    rows = list_notifications(db_path=notifications_db)
    assert len(rows) == 1
    assert rows[0]["event_type"] == "recommendation_approved"
    assert rows[0]["recommendation_id"] == recommendation_id
