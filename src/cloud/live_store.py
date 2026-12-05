"""SQLite persistence isolated from research and simulated-execution records."""

import json
import sqlite3
import uuid
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional


DEFAULT_LIVE_DB_PATH = Path(
    os.environ.get(
        "GENAI_LIVE_DB_PATH",
        str(Path(__file__).resolve().parents[2] / "data" / "live_app.db"),
    )
)


def initialize_live_db(db_path: Path = DEFAULT_LIVE_DB_PATH) -> None:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS live_recommendations (
                recommendation_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                vm_id TEXT NOT NULL,
                resource_json TEXT NOT NULL,
                status TEXT NOT NULL,
                chosen_actions_json TEXT NOT NULL,
                current_configuration_json TEXT NOT NULL,
                proposed_configuration_json TEXT NOT NULL,
                estimated_monthly_savings REAL NOT NULL,
                confidence REAL,
                risk_penalty REAL,
                arbitration_score REAL,
                rounds_used INTEGER,
                explanation_text TEXT NOT NULL,
                explanation_json TEXT NOT NULL,
                authorization_required INTEGER NOT NULL,
                authorization_status TEXT NOT NULL,
                authorization_reasons_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS live_authorization_audit (
                audit_id TEXT PRIMARY KEY,
                recommendation_id TEXT NOT NULL UNIQUE,
                decision TEXT NOT NULL CHECK(decision IN ('approved', 'rejected')),
                reviewer TEXT NOT NULL,
                decided_at TEXT NOT NULL,
                comment TEXT,
                FOREIGN KEY(recommendation_id)
                    REFERENCES live_recommendations(recommendation_id)
            )
            """
        )


def save_live_recommendation(
    *,
    project_id: str,
    vm_id: str,
    resource: Dict[str, Any],
    result: Any,
    explanation: Dict[str, Any],
    authorization: Dict[str, Any],
    db_path: Path = DEFAULT_LIVE_DB_PATH,
) -> str:
    initialize_live_db(db_path)
    structured = explanation.get("structured", explanation)
    plan = result.chosen_plan
    recommendation_id = str(uuid.uuid4())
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
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recommendation_id, project_id, vm_id, _json(resource), result.status,
                _json(plan.get("actions", [])), _json(structured.get("current_configuration")),
                _json(structured.get("proposed_configurations")),
                float(structured.get("estimated_monthly_savings") or 0.0),
                structured.get("confidence"), structured.get("risk_penalty"),
                structured.get("arbitration_score"), result.rounds_used,
                explanation.get("text", ""), _json(structured),
                int(authorization["authorization_required"]),
                authorization["authorization_status"], _json(authorization["reasons"]),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    return recommendation_id


def list_live_recommendations(
    project_id: Optional[str] = None,
    *,
    limit: int = 1000,
    db_path: Path = DEFAULT_LIVE_DB_PATH,
) -> list:
    if not Path(db_path).exists():
        return []
    initialize_live_db(db_path)
    query = "SELECT * FROM live_recommendations"
    parameters = []
    if project_id:
        query += " WHERE project_id = ?"
        parameters.append(project_id)
    query += " ORDER BY created_at DESC LIMIT ?"
    parameters.append(limit)
    with sqlite3.connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(query, parameters).fetchall()
    return [_decode_record(dict(row)) for row in rows]


def get_live_recommendation(
    recommendation_id: str, *, db_path: Path = DEFAULT_LIVE_DB_PATH
) -> Optional[Dict[str, Any]]:
    return next(
        (
            row for row in list_live_recommendations(db_path=db_path, limit=100000)
            if row["recommendation_id"] == recommendation_id
        ),
        None,
    )


def decide_live_authorization(
    recommendation_id: str,
    decision: str,
    reviewer: str,
    comment: Optional[str] = None,
    *,
    db_path: Path = DEFAULT_LIVE_DB_PATH,
) -> Dict[str, Any]:
    """Persist one authorization decision; live mode has no execution side effect."""
    if decision not in {"approved", "rejected"}:
        raise ValueError("Decision must be 'approved' or 'rejected'.")
    if decision == "rejected" and not (comment and comment.strip()):
        raise ValueError("A rejection reason is required.")
    if not reviewer or not reviewer.strip():
        raise ValueError("Reviewer identity is required.")
    initialize_live_db(db_path)
    audit_id = str(uuid.uuid4())
    decided_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE live_recommendations
            SET authorization_status = ?
            WHERE recommendation_id = ?
              AND authorization_required = 1
              AND authorization_status = 'pending'
              AND status IN ('accepted', 'escalate')
            """,
            (decision, recommendation_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(
                "Live recommendation is missing, does not require authorization, "
                "or already has a decision."
            )
        connection.execute(
            """
            INSERT INTO live_authorization_audit (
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


def get_live_authorization_audit(
    recommendation_id: str, *, db_path: Path = DEFAULT_LIVE_DB_PATH
) -> Optional[Dict[str, Any]]:
    if not Path(db_path).exists():
        return None
    initialize_live_db(db_path)
    with sqlite3.connect(db_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT * FROM live_authorization_audit WHERE recommendation_id = ?",
            (recommendation_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _decode_record(record: Dict[str, Any]) -> Dict[str, Any]:
    for column, key in (
        ("resource_json", "resource"),
        ("chosen_actions_json", "chosen_actions"),
        ("current_configuration_json", "current_configuration"),
        ("proposed_configuration_json", "proposed_configuration"),
        ("explanation_json", "explanation"),
        ("authorization_reasons_json", "authorization_reasons"),
    ):
        record[key] = json.loads(record.pop(column))
    record["authorization_required"] = bool(record["authorization_required"])
    return record
