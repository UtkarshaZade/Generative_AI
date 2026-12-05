# Research Results Bundle 1B: Multi-Agent Arbitration & Baselines Evaluation
**Project:** AI Cloud Waste Negotiator
**Evaluation date:** 2026-10-12
**Sample:** First 50,000 VMs from the existing Azure 2019 VM table sample
**Scenarios:** Synthetic commitment prevalence 0%, 20%, and 40% (seed 42)

## Methodology and interpretation
All three methods were evaluated against the same selected VM sample and the same chunk-filtered CPU telemetry. The CPU-readings CSV was streamed in configurable chunks; only rows for sampled VM IDs were retained.
B1 selects its highest-savings single proposal without hard-constraint filtering; B2 selects the highest-savings proposal that passes hard constraints; Full uses the unchanged arbitration, risk-adjusted scoring, escalation, and compounded-plan savings logic.
Full may intentionally act on fewer VMs than B2: B2 selects a valid proposal based on its single-proposal savings, while Full may choose no action when risk-adjusted scores are non-positive or escalate close plan scores. This is expected methodology, not a failed checkpoint.
All monetary figures below are **estimated monthly savings**. B1/B2 values are single-proposal estimates; Full uses its existing compounded-plan estimate. Full savings include accepted VMs only; escalated and do-nothing VMs contribute $0.
Synthetic commitments are assigned only to VMs with lifetime >= 600 hours. Source VM data is not modified; the commitment overlay is applied to a scenario copy.

## Scenario comparison

### 0% commitment prevalence
Assigned synthetic commitments: 0 of 3,402 eligible VMs (lifetime >= 600 hours).

| Metric | B1 | B2 | Full Negotiator |
| :--- | :---: | :---: | :---: |
| Total VMs | 50,000 | 50,000 | 50,000 |
| Accepted / acted-on | 4,412 | 4,404 | 3,700 |
| Do nothing | 45,588 | 45,596 | 46,192 |
| Escalated | 0 | 0 | 108 |
| Estimated monthly savings | $226,763.22/mo | $225,104.08/mo | $216,131.28/mo |
| Constraint violations | 10 | 0 | 0 |
| Round-1 rejections | N/A | N/A | 14 |
| Round-2 recoveries | N/A | N/A | 10 |
| Negotiation rounds | 0 | 0 | 50,014 |
| No-action: no valid proposal | N/A | N/A | 45,588 |
| No-action: score <= 0 after risk penalty | N/A | N/A | 604 |

All amounts are estimated monthly savings. B1/B2 use single-proposal estimates; Full Negotiator uses the existing compounded-plan calculation.

Full no-action/outcome breakdown:
- No valid proposal: 45,588
- Score <= 0 after risk penalty: 604
- Escalated: 108
- Reconciliation: 3,700 accepted + 46,192 do-nothing + 108 escalated = 50,000 total.
- Round-1 hard-constraint rejection events: 14; accepted Round-2 recoveries: 10; negotiation rounds: 50,014.

### 20% commitment prevalence
Assigned synthetic commitments: 680 of 3,402 eligible VMs (lifetime >= 600 hours).

| Metric | B1 | B2 | Full Negotiator |
| :--- | :---: | :---: | :---: |
| Total VMs | 50,000 | 50,000 | 50,000 |
| Accepted / acted-on | 4,412 | 3,812 | 3,261 |
| Do nothing | 45,588 | 46,188 | 46,644 |
| Escalated | 0 | 0 | 95 |
| Estimated monthly savings | $226,763.22/mo | $201,568.68/mo | $194,251.75/mo |
| Constraint violations | 658 | 0 | 0 |
| Round-1 rejections | N/A | N/A | 678 |
| Round-2 recoveries | N/A | N/A | 11 |
| Negotiation rounds | 0 | 0 | 50,014 |
| No-action: no valid proposal | N/A | N/A | 46,178 |
| No-action: score <= 0 after risk penalty | N/A | N/A | 466 |

All amounts are estimated monthly savings. B1/B2 use single-proposal estimates; Full Negotiator uses the existing compounded-plan calculation.

Full no-action/outcome breakdown:
- No valid proposal: 46,178
- Score <= 0 after risk penalty: 466
- Escalated: 95
- Reconciliation: 3,261 accepted + 46,644 do-nothing + 95 escalated = 50,000 total.
- Round-1 hard-constraint rejection events: 678; accepted Round-2 recoveries: 11; negotiation rounds: 50,014.

### 40% commitment prevalence
Assigned synthetic commitments: 1,360 of 3,402 eligible VMs (lifetime >= 600 hours).

| Metric | B1 | B2 | Full Negotiator |
| :--- | :---: | :---: | :---: |
| Total VMs | 50,000 | 50,000 | 50,000 |
| Accepted / acted-on | 4,412 | 3,219 | 2,789 |
| Do nothing | 45,588 | 46,781 | 47,124 |
| Escalated | 0 | 0 | 87 |
| Estimated monthly savings | $226,763.22/mo | $179,336.16/mo | $172,803.40/mo |
| Constraint violations | 1,305 | 0 | 0 |
| Round-1 rejections | N/A | N/A | 1,339 |
| Round-2 recoveries | N/A | N/A | 11 |
| Negotiation rounds | 0 | 0 | 50,014 |
| No-action: no valid proposal | N/A | N/A | 46,771 |
| No-action: score <= 0 after risk penalty | N/A | N/A | 353 |

All amounts are estimated monthly savings. B1/B2 use single-proposal estimates; Full Negotiator uses the existing compounded-plan calculation.

Full no-action/outcome breakdown:
- No valid proposal: 46,771
- Score <= 0 after risk penalty: 353
- Escalated: 87
- Reconciliation: 2,789 accepted + 47,124 do-nothing + 87 escalated = 50,000 total.
- Round-1 hard-constraint rejection events: 1,339; accepted Round-2 recoveries: 11; negotiation rounds: 50,014.

## Validation results
All per-scenario validation checks passed:
- 0%: B1 has hard-constraint violations; B2 has zero hard-constraint violations; Full has zero hard-constraint violations; Full outcomes reconcile; Full do-nothing reasons reconcile; Full accepted savings reconcile; Round-2 recovery metrics are valid; Full has Round-2 recovery activity; Full has escalation activity; Escalation metrics reconcile; Negotiation-round metrics reconcile; Commitment assignment is within eligible VMs; Commitment assignment matches prevalence
- 20%: B1 has hard-constraint violations; B2 has zero hard-constraint violations; Full has zero hard-constraint violations; Full outcomes reconcile; Full do-nothing reasons reconcile; Full accepted savings reconcile; Round-2 recovery metrics are valid; Full has Round-2 recovery activity; Full has escalation activity; Escalation metrics reconcile; Negotiation-round metrics reconcile; Commitment assignment is within eligible VMs; Commitment assignment matches prevalence
- 40%: B1 has hard-constraint violations; B2 has zero hard-constraint violations; Full has zero hard-constraint violations; Full outcomes reconcile; Full do-nothing reasons reconcile; Full accepted savings reconcile; Round-2 recovery metrics are valid; Full has Round-2 recovery activity; Full has escalation activity; Escalation metrics reconcile; Negotiation-round metrics reconcile; Commitment assignment is within eligible VMs; Commitment assignment matches prevalence
- Cross-scenario check passed: Increasing commitments reduce B2 and Full acted-on decisions.
- Full outcome counts are mutually exclusive; Full do-nothing reasons reconcile exactly; accepted-plan savings match reported Full savings.
- No validation requires Full to act on more VMs than B2.

## Telemetry loading
- Requested VM IDs: 50,000
- Filtered CPU readings: 181,185 across 4,382 VMs (17.99 MB).
- Configured chunk size: 100,000 rows.
