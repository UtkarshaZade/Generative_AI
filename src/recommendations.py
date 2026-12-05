"""Compose arbitration explanations, authorization decisions, and persistence."""

from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from src.authorization import evaluate_authorization
from src.explanations import explain_arbitration_result
from src.persistence import save_recommendation


def process_arbitration_result(
    result: Any,
    vm_context: Optional[Mapping[str, Any]] = None,
    db_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Explain, authorize, and persist one completed arbitration result."""
    explanation = explain_arbitration_result(result, vm_context=vm_context)
    authorization = evaluate_authorization(
        result,
        vm_context=vm_context,
        explanation=explanation,
    )
    recommendation_id = save_recommendation(
        explanation,
        authorization,
        db_path=db_path,
    )
    return {
        "recommendation_id": recommendation_id,
        "explanation": explanation,
        "authorization": authorization,
    }
