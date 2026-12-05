"""Independent SQLite store for in-app notifications across both operating modes."""

import sqlite3
import uuid
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_NOTIFICATIONS_DB_PATH = Path(
    os.environ.get(
        "GENAI_NOTIFICATIONS_DB_PATH",
        str(Path(__file__).resolve().parents[2] / "data" / "notifications.db"),
    )
)


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_notifications_db(
    db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
) -> None:
    with _connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                notification_id TEXT PRIMARY KEY,
                recommendation_id TEXT,
                event_type TEXT NOT NULL,
                source_mode TEXT NOT NULL CHECK(source_mode IN ('research', 'live')),
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                telegram_status TEXT NOT NULL,
                telegram_detail TEXT,
                telegram_attempt_count INTEGER NOT NULL DEFAULT 0,
                dedupe_key TEXT NOT NULL UNIQUE
            )
            """
        )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(notifications)")
        }
        if "telegram_attempt_count" not in columns:
            connection.execute(
                "ALTER TABLE notifications ADD COLUMN telegram_attempt_count INTEGER NOT NULL DEFAULT 0"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications(created_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_mode ON notifications(source_mode)"
        )


def create_notification(
    *,
    recommendation_id: Optional[str],
    event_type: str,
    source_mode: str,
    message: str,
    dedupe_key: str,
    telegram_status: str = "not_requested",
    telegram_detail: Optional[str] = None,
    db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
) -> Tuple[Dict[str, Any], bool]:
    if source_mode not in {"research", "live"}:
        raise ValueError("source_mode must be 'research' or 'live'.")
    if not event_type.strip() or not message.strip() or not dedupe_key.strip():
        raise ValueError("event_type, message, and dedupe_key are required.")
    initialize_notifications_db(db_path)
    notification_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO notifications (
                notification_id, recommendation_id, event_type, source_mode,
                message, created_at, is_read, telegram_status, telegram_detail,
                dedupe_key
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                notification_id,
                recommendation_id,
                event_type,
                source_mode,
                message,
                created_at,
                telegram_status,
                telegram_detail,
                dedupe_key,
            ),
        )
        created = cursor.rowcount == 1
        row = connection.execute(
            "SELECT * FROM notifications WHERE dedupe_key = ?", (dedupe_key,)
        ).fetchone()
    return _decode(row), created


def update_telegram_status(
    notification_id: str,
    status: str,
    detail: Optional[str] = None,
    *,
    db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
) -> bool:
    if status not in {"sent", "failed", "not_configured", "not_requested", "retrying"}:
        raise ValueError("Unsupported Telegram delivery status.")
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE notifications
            SET telegram_status = ?,
                telegram_detail = ?,
                telegram_attempt_count = telegram_attempt_count
                    + CASE WHEN ? IN ('sent', 'failed') THEN 1 ELSE 0 END
            WHERE notification_id = ?
            """,
            (status, detail, status, notification_id),
        )
    return cursor.rowcount == 1


def get_notification(
    notification_id: str, *, db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH
) -> Optional[Dict[str, Any]]:
    initialize_notifications_db(db_path)
    with _connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM notifications WHERE notification_id = ?",
            (notification_id,),
        ).fetchone()
    return _decode(row) if row is not None else None


def claim_failed_notification_retry(
    notification_id: str, *, db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH
) -> bool:
    """Atomically claim failed/unconfigured delivery for at-most-one concurrent retry."""
    initialize_notifications_db(db_path)
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE notifications
            SET telegram_status = 'retrying',
                telegram_detail = 'Telegram retry is in progress.'
            WHERE notification_id = ?
              AND telegram_status IN ('failed', 'not_configured')
            """,
            (notification_id,),
        )
    return cursor.rowcount == 1


def list_notifications(
    *,
    source_mode: Optional[str] = None,
    event_type: Optional[str] = None,
    unread_only: bool = False,
    limit: int = 200,
    db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH,
) -> List[Dict[str, Any]]:
    if limit < 1:
        raise ValueError("limit must be positive.")
    initialize_notifications_db(db_path)
    clauses = []
    parameters: List[Any] = []
    if source_mode:
        if source_mode not in {"research", "live"}:
            raise ValueError("source_mode must be 'research' or 'live'.")
        clauses.append("source_mode = ?")
        parameters.append(source_mode)
    if event_type:
        clauses.append("event_type = ?")
        parameters.append(event_type)
    if unread_only:
        clauses.append("is_read = 0")
    where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    parameters.append(limit)
    with _connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT * FROM notifications{where_clause} "
            "ORDER BY created_at DESC, notification_id DESC LIMIT ?",
            parameters,
        ).fetchall()
    return [_decode(row) for row in rows]


def notification_event_types(
    *, db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH
) -> List[str]:
    initialize_notifications_db(db_path)
    with _connect(db_path) as connection:
        rows = connection.execute(
            "SELECT DISTINCT event_type FROM notifications ORDER BY event_type"
        ).fetchall()
    return [row["event_type"] for row in rows]


def mark_notification_read(
    notification_id: str, *, db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH
) -> bool:
    with _connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE notifications SET is_read = 1 WHERE notification_id = ?",
            (notification_id,),
        )
    return cursor.rowcount == 1


def mark_all_notifications_read(
    *, db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH
) -> int:
    with _connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE notifications SET is_read = 1 WHERE is_read = 0"
        )
    return cursor.rowcount


def unread_notification_count(
    *, source_mode: Optional[str] = None, db_path: Path = DEFAULT_NOTIFICATIONS_DB_PATH
) -> int:
    initialize_notifications_db(db_path)
    query = "SELECT COUNT(*) FROM notifications WHERE is_read = 0"
    parameters = ()
    if source_mode:
        query += " AND source_mode = ?"
        parameters = (source_mode,)
    with _connect(db_path) as connection:
        return int(connection.execute(query, parameters).fetchone()[0])


def _decode(row: sqlite3.Row) -> Dict[str, Any]:
    record = dict(row)
    record["is_read"] = bool(record["is_read"])
    return record
