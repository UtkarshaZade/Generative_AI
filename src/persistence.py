"""SQLite persistence for recommendation and authorization lifecycle records."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Union
from uuid import uuid4


DEFAULT_DATABASE_PATH = Path(__file__).resolve().parent.parent / "data" / "app.db"
AUTHORIZATION_STATUSES = {"pending", "approved", "rejected", "not_required"}
EXECUTION_STATUSES = {"not_started", "pending_approval", "not_executed", "executed", "rolled_back"}
ROLLBACK_STATUSES = {"not_rolled_back", "rolled_back"}


def _database_path(db_path: Optional[Union[str, Path]] = None) -> Path:
    return Path(db_path) if db_path is not None else DEFAULT_DATABASE_PATH


def _connect(db_path: Optional[Union[str, Path]] = None) -> sqlite3.Connection:
    path = _database_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def _connection(db_path: Optional[Union[str, Path]] = None) -> Iterator[sqlite3.Connection]:
    connection = _connect(db_path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _json(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _decode_record(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    record = dict(row)
    for field in (
        "chosen_actions",
        "current_configuration",
        "proposed_configuration",
        "explanation_structured",
        "authorization_reasons",
        "execution_previous_configuration",
        "applied_configuration",
        "rollback_restored_configuration",
    ):
        record[field] = json.loads(record[field]) if record[field] is not None else None
    record["authorization_required"] = bool(record["authorization_required"])
    return record


def initialize_db(db_path: Optional[Union[str, Path]] = None) -> None:
    """Create the recommendation table if it does not already exist."""
    with _connection(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS recommendations (
                recommendation_id TEXT PRIMARY KEY,
                vm_id TEXT NOT NULL,
                decision_status TEXT NOT NULL,
                chosen_actions TEXT NOT NULL,
                current_configuration TEXT,
                proposed_configuration TEXT,
                estimated_monthly_savings REAL,
                confidence REAL,
                risk_penalty REAL,
                arbitration_score REAL,
                rounds_used INTEGER,
                explanation_text TEXT NOT NULL,
                explanation_structured TEXT NOT NULL,
                authorization_required INTEGER NOT NULL,
                authorization_status TEXT NOT NULL,
                authorization_reasons TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        existing_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(recommendations)").fetchall()
        }
        lifecycle_columns = {
            "execution_status": "TEXT NOT NULL DEFAULT 'not_started'",
            "execution_timestamp": "TEXT",
            "execution_previous_configuration": "TEXT",
            "applied_configuration": "TEXT",
            "execution_message": "TEXT",
            "simulated_actual_savings": "REAL",
            "variance_amount": "REAL",
            "variance_percentage": "REAL",
            "monitoring_status": "TEXT",
            "monitoring_timestamp": "TEXT",
            "rollback_status": "TEXT NOT NULL DEFAULT 'not_rolled_back'",
            "rollback_timestamp": "TEXT",
            "rollback_reason": "TEXT",
            "rollback_restored_configuration": "TEXT",
        }
        for column, definition in lifecycle_columns.items():
            if column not in existing_columns:
                connection.execute(
                    f"ALTER TABLE recommendations ADD COLUMN {column} {definition}"
                )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_recommendations_vm_id ON recommendations(vm_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_recommendations_created_at ON recommendations(created_at)"
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS authorization_audit (
                audit_id TEXT PRIMARY KEY,
                recommendation_id TEXT NOT NULL UNIQUE,
                decision TEXT NOT NULL CHECK(decision IN ('approved', 'rejected')),
                reviewer TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                comment TEXT,
                FOREIGN KEY(recommendation_id)
                    REFERENCES recommendations(recommendation_id)
            )
            """
        )


def save_recommendation(
    explanation: Dict[str, Any],
    authorization: Dict[str, Any],
    db_path: Optional[Union[str, Path]] = None,
    recommendation_id: Optional[str] = None,
) -> str:
    """Persist an explanation plus authorization decision and return its ID."""
    initialize_db(db_path)
    structured = explanation.get("structured", explanation)
    if not isinstance(structured, dict):
        raise TypeError("explanation must contain a structured dictionary")
    authorization_required = bool(authorization.get("authorization_required", False))
    authorization_status = str(
        authorization.get(
            "authorization_status",
            "pending" if authorization_required else "not_required",
        )
    )
    if authorization_status not in AUTHORIZATION_STATUSES:
        raise ValueError(f"Unsupported authorization status: {authorization_status}")

    actions = structured.get("selected_actions") or []
    timestamp = datetime.now(timezone.utc).isoformat()
    record_id = recommendation_id or str(uuid4())
    values = (
        record_id,
        str(structured.get("vm_id") or ""),
        str(structured.get("status") or "unknown"),
        _json(actions),
        _json(structured.get("current_configuration")),
        _json(structured.get("proposed_configurations")),
        structured.get("estimated_monthly_savings"),
        structured.get("confidence"),
        structured.get("risk_penalty"),
        structured.get("arbitration_score"),
        structured.get("rounds_used"),
        str(explanation.get("text", "")),
        _json(structured),
        int(authorization_required),
        authorization_status,
        _json(authorization.get("reasons", [])),
        timestamp,
        timestamp,
    )
    with _connection(db_path) as connection:
        connection.execute(
            """
            INSERT INTO recommendations (
                recommendation_id, vm_id, decision_status, chosen_actions,
                current_configuration, proposed_configuration,
                estimated_monthly_savings, confidence, risk_penalty,
                arbitration_score, rounds_used, explanation_text,
                explanation_structured, authorization_required,
                authorization_status, authorization_reasons, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )
    return record_id


def get_recommendation(
    recommendation_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    """Fetch one recommendation record by its ID."""
    initialize_db(db_path)
    with _connection(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM recommendations WHERE recommendation_id = ?",
            (recommendation_id,),
        ).fetchone()
    return _decode_record(row)


def list_recommendations(
    db_path: Optional[Union[str, Path]] = None,
    limit: int = 100,
    vm_id: Optional[str] = None,
    authorization_status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """List newest recommendations, optionally filtered by VM or approval state."""
    if limit < 1:
        raise ValueError("limit must be a positive integer")
    initialize_db(db_path)
    clauses = []
    parameters: List[Any] = []
    if vm_id is not None:
        clauses.append("vm_id = ?")
        parameters.append(vm_id)
    if authorization_status is not None:
        if authorization_status not in AUTHORIZATION_STATUSES:
            raise ValueError(f"Unsupported authorization status: {authorization_status}")
        clauses.append("authorization_status = ?")
        parameters.append(authorization_status)
    where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    parameters.append(limit)
    with _connection(db_path) as connection:
        rows = connection.execute(
            f"SELECT * FROM recommendations{where_clause} "
            "ORDER BY created_at DESC, recommendation_id DESC LIMIT ?",
            parameters,
        ).fetchall()
    return [_decode_record(row) for row in rows]


def update_authorization(
    recommendation_id: str,
    authorization_status: str,
    db_path: Optional[Union[str, Path]] = None,
    reasons: Optional[List[str]] = None,
) -> bool:
    """Update approval state and optionally the recorded authorization reasons."""
    if authorization_status not in AUTHORIZATION_STATUSES:
        raise ValueError(f"Unsupported authorization status: {authorization_status}")
    if authorization_status == "not_required":
        authorization_required = 0
    else:
        authorization_required = 1
    initialize_db(db_path)
    with _connect(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE recommendations
            SET authorization_required = ?,
                authorization_status = ?,
                authorization_reasons = COALESCE(?, authorization_reasons),
                updated_at = ?
            WHERE recommendation_id = ?
            """,
            (
                authorization_required,
                authorization_status,
                _json(reasons),
                datetime.now(timezone.utc).isoformat(),
                recommendation_id,
            ),
        )
    return cursor.rowcount > 0


def record_authorization_decision(
    recommendation_id: str,
    decision: str,
    reviewer: str,
    comment: Optional[str] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Persist one manual approval/rejection and its immutable audit record."""
    if decision not in {"approved", "rejected"}:
        raise ValueError("Decision must be 'approved' or 'rejected'.")
    if decision == "rejected" and not (comment and comment.strip()):
        raise ValueError("A rejection reason is required.")
    if not reviewer or not reviewer.strip():
        raise ValueError("Reviewer identity is required.")

    initialize_db(db_path)
    decided_at = datetime.now(timezone.utc).isoformat()
    audit_id = str(uuid4())
    with _connection(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE recommendations
            SET authorization_status = ?,
                updated_at = ?
            WHERE recommendation_id = ?
              AND authorization_required = 1
              AND authorization_status = 'pending'
              AND decision_status IN ('accepted', 'escalate')
            """,
            (decision, decided_at, recommendation_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                "Recommendation is missing, does not require authorization, "
                "or already has a decision."
            )
        connection.execute(
            """
            INSERT INTO authorization_audit (
                audit_id, recommendation_id, decision, reviewer, decided_at, comment
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                audit_id,
                recommendation_id,
                decision,
                reviewer.strip(),
                decided_at,
                comment.strip() if comment and comment.strip() else None,
            ),
        )
    return {
        "audit_id": audit_id,
        "recommendation_id": recommendation_id,
        "decision": decision,
        "reviewer": reviewer.strip(),
        "decided_at": decided_at,
        "comment": comment.strip() if comment and comment.strip() else None,
    }


def get_authorization_audit(
    recommendation_id: str,
    db_path: Optional[Union[str, Path]] = None,
) -> Optional[Dict[str, Any]]:
    initialize_db(db_path)
    with _connection(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM authorization_audit WHERE recommendation_id = ?",
            (recommendation_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def record_execution(
    recommendation_id: str,
    execution: Dict[str, Any],
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Persist a simulated execution transition."""
    status = str(execution["execution_status"])
    if status not in EXECUTION_STATUSES:
        raise ValueError(f"Unsupported execution status: {status}")
    initialize_db(db_path)
    with _connection(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE recommendations
            SET execution_status = ?,
                execution_timestamp = ?,
                execution_previous_configuration = ?,
                applied_configuration = ?,
                execution_message = ?,
                updated_at = ?
            WHERE recommendation_id = ?
            """,
            (
                status,
                execution.get("simulated_timestamp"),
                _json(execution.get("previous_configuration")),
                _json(execution.get("target_configuration")),
                execution.get("execution_message"),
                datetime.now(timezone.utc).isoformat(),
                recommendation_id,
            ),
        )
    return cursor.rowcount > 0


def record_monitoring(
    recommendation_id: str,
    monitoring: Dict[str, Any],
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Persist deterministic monitoring estimates for a simulated execution."""
    initialize_db(db_path)
    with _connection(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE recommendations
            SET estimated_monthly_savings = ?,
                simulated_actual_savings = ?,
                variance_amount = ?,
                variance_percentage = ?,
                monitoring_status = ?,
                monitoring_timestamp = ?,
                updated_at = ?
            WHERE recommendation_id = ?
            """,
            (
                monitoring["estimated_savings"],
                monitoring["simulated_actual_savings"],
                monitoring["variance_amount"],
                monitoring["variance_percentage"],
                monitoring["monitoring_status"],
                monitoring["simulated_timestamp"],
                datetime.now(timezone.utc).isoformat(),
                recommendation_id,
            ),
        )
    return cursor.rowcount > 0


def record_rollback(
    recommendation_id: str,
    rollback: Dict[str, Any],
    db_path: Optional[Union[str, Path]] = None,
) -> bool:
    """Persist a simulated rollback transition."""
    status = str(rollback.get("rollback_status", "rolled_back"))
    if status not in ROLLBACK_STATUSES:
        raise ValueError(f"Unsupported rollback status: {status}")
    initialize_db(db_path)
    with _connection(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE recommendations
            SET execution_status = 'rolled_back',
                rollback_status = ?,
                rollback_timestamp = ?,
                rollback_reason = ?,
                rollback_restored_configuration = ?,
                updated_at = ?
            WHERE recommendation_id = ?
            """,
            (
                status,
                rollback.get("rollback_timestamp"),
                rollback.get("rollback_reason"),
                _json(rollback.get("restored_configuration")),
                datetime.now(timezone.utc).isoformat(),
                recommendation_id,
            ),
        )
    return cursor.rowcount > 0
