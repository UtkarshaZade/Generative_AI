import pandas as pd
import pytest

from src.agents.base import Proposal
from src.arbitration import VMConstraint, check_hard_constraint
from src.data.preprocessing import apply_synthetic_commitments


@pytest.mark.parametrize(
    ("prevalence", "expected_committed"),
    [(0.0, 0), (0.2, 2), (0.4, 4)]
)
def test_synthetic_commitment_prevalence(prevalence, expected_committed):
    df = pd.DataFrame({
        "vmid": [f"vm{i}" for i in range(12)],
        "lifetime": [599.0, 599.9] + [
            600.0, 650.0, 700.0, 750.0, 800.0,
            850.0, 900.0, 1000.0, 1100.0, 1200.0
        ]
    })

    committed = apply_synthetic_commitments(df, prevalence, seed=17)
    repeated = apply_synthetic_commitments(df, prevalence, seed=17)

    committed_ids = set(committed.loc[committed["existing_commitment"] == "1yr_reserved", "vmid"])
    repeated_ids = set(repeated.loc[repeated["existing_commitment"] == "1yr_reserved", "vmid"])

    assert len(committed_ids) == expected_committed
    assert committed_ids == repeated_ids
    assert (committed.loc[committed["lifetime"] < 600.0, "existing_commitment"] == "none").all()
    assert "existing_commitment" not in df.columns
    assert len(df) == len(committed)


@pytest.mark.parametrize("action", ["SWITCH_TO_SPOT", "SWITCH_TO_RESERVED_1YR"])
def test_synthetic_commitment_is_enforced_by_existing_constraint(action):
    df = pd.DataFrame({"lifetime": [600.0]})
    committed = apply_synthetic_commitments(df, commitment_prevalence=1.0, seed=17)
    constraint = VMConstraint(
        vm_id="vm0",
        existing_commitment=committed.loc[0, "existing_commitment"]
    )
    proposal = Proposal(
        vm_id="vm0",
        agent_name="PricingAgent",
        action_type=action,
        current_configuration={},
        proposed_configuration={},
        predicted_monthly_savings=10.0,
        confidence=0.9,
        rationale="Test pricing proposal"
    )

    valid, reason = check_hard_constraint(proposal, constraint)

    assert not valid
    assert "RULE_EXISTING_COMMITMENT_LOCK" in reason


@pytest.mark.parametrize("prevalence", [-0.1, 1.1])
def test_synthetic_commitment_rejects_out_of_range_prevalence(prevalence):
    df = pd.DataFrame({"lifetime": [600.0]})

    with pytest.raises(ValueError, match="commitment_prevalence"):
        apply_synthetic_commitments(df, prevalence)
