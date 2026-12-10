# Architecture Record · Day 24 · Track 3

## 1. System overview

`day24 run` reads each case and calls `solve_case()` sequentially. The coordinator uses the
complaint to identify the alleged issue and route the case; order status, payments, delivery dates
and refund status are grounded in MCP Evidence Gateway results. Specialist handoffs and evidence
consumption are written to the trace. The verifier checks the assembled output before the CLI
validates and writes it.

```text
inputs/<case_id>.json
  → coordinator
  → order/item, payment, shipment, refund and policy agents
  → verifier
  → outputs/<case_id>.json + traces/trace.jsonl
```

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | Complaint, case ID and referenced order ID | Route the request, start specialists, combine evidence and apply the final status | `task_assigned`, receives specialist handoffs, submits draft to verifier |
| Order/item | `case_id`, referenced `order_id` | Check order existence/status and item prices, freight and seller IDs | `get_order`, `get_order_items`; order/item evidence |
| Payment | `case_id`, `order_id` | Compare captured payments with item + freight total; detect duplicate authorization captures and split payments | `get_payments`; payment reconciliation |
| Shipment | `case_id`, `order_id` | Compare delivery and promise calendar dates; compare carrier handoff timestamp to item shipping limits | `get_shipment`; delivery classification |
| Refund | `case_id`, `order_id` | Check existing refund state and prevent recommending a refund already pending or completed | `get_refunds`; refund status |
| Policy | Case ID and applicable topic | Retrieve refund, payment, delivery, SLA or data-source rules | `get_policy`; policy decision and evidence ref |
| Verifier | Draft output and refs consumed by specialists | Check refund arithmetic, status/action consistency and evidence-to-trace linkage | `verification_completed` with `PASS` or a downgrade |

Only the named specialist calls its corresponding tool. The coordinator and verifier do not call
domain tools. Every call carries the current `case_id`; cases with no unique referenced order are
downgraded to `insufficient_evidence` rather than guessed.

## 3. Giao tiếp giữa các agent

The coordinator passes a case ID and the order ID from `referenced_order_ids` to specialists.
Tool results are passed back as evidence envelopes, not as invented summaries. Each specialist
returns control to the coordinator with a `handoff`; the coordinator does not loop or retry on its
own. `ResilientGateway` owns retries and timeouts. The trace's `case_id` correlates assignments,
tool results, handoffs, policy decisions and verification.

## 4. Evidence lifecycle

`EvidenceGateway` validates each MCP evidence envelope against the evidence contract. A specialist
adds the server-issued `evidence_ref` to the case's ref list and emits
`tool_result_consumed` when it uses that result. The final output cites only refs received during
that case; the same ref is also linked from the trace. `case_id` scoping is enforced by the
gateway/server, and `ResilientGateway.forget_case()` clears the client cache after each case.

An entity lookup with `data.found=false` is a valid response and evidence of absence in that
source. A missing order produces `insufficient_evidence` with the returned ref. It is not replaced
with data inferred from the customer's message.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Yes: at most 3 attempts with exponential backoff and jitter; 60-second call timeout | `try_call()` returns a failed outcome; affected cases degrade to `needs_investigation` or `insufficient_evidence`. A raised `GatewayError` is handled by the CLI fallback. | `handoff` / `TOOL_UNAVAILABLE`; CLI fallback uses `verification_completed` / `FALLBACK_TOOL_TRANSIENT` |
| Entity lookup returns `found=false` | No retry; this is a successful evidence response | Cite the absence evidence and return `insufficient_evidence` when the entity is required | `tool_result_consumed`, then verifier decision |
| Entity is outside this case's scope | No retry; invalid request | Do not use the result; degrade the case | `handoff` / `TOOL_UNAVAILABLE` |
| Response violates evidence contract | No retry | Do not use the response; gateway reports invalid response and the case degrades | `handoff` / `TOOL_UNAVAILABLE` |
| LLM error / timeout / malformed JSON | Not used by this rules-only workflow | Not applicable; no external LLM provider is configured | No LLM trace |
| Source conflict | No retry. Query `get_policy(topic="data_sources")` and select the trusted source | If the policy cannot identify a source, do not resolve from the conflicting field; return `insufficient_evidence` or `needs_investigation` | `policy_decided` / `POLICY_DATA_SOURCE` |
| Invalid or unavailable specialist result | Gateway validates evidence; `try_call()` failures are handled without fabricating a result | Keep valid evidence already collected; require investigation when a necessary result is missing. CLI schema validation rejects an invalid final output. | `handoff` / `TOOL_UNAVAILABLE`, then `verification_completed` |

The workflow uses `try_call()` so a failed tool does not normally abort the 100-case run. Therefore
`Fallback cases` in the CLI counts only errors that escape `solve_case`; internal degradations
must also be checked in outputs and traces.

## 6. Verification invariants

- The CLI validates every returned object against `l3a-output-v2.schema.json`.
- Every cited ref came from a successful call for this case and was emitted in
  `tool_result_consumed`.
- `recommended_refund_brl` equals the sum of `refund_lines[].amount_brl`, rounded to two decimals.
- `no_action` outputs contain no refund; `action_required` outputs include a resolution action.
- Missing required evidence or unresolved source conflicts do not produce a guessed amount.
- Confidence is bounded by the schema and lowered when the case needs investigation.
- Gateway scope is tied to `case_id`; entity IDs are copied from case evidence, not from guessed IDs.

## 7. Reproducibility

The workflow is rules-only: no LLM model, provider or API key is used by `solve_case()`. The CLI
processes cases sequentially. Project dependencies and the Python floor are declared in
`pyproject.toml` (Python 3.11+). MCP retries use the default three attempts, exponential backoff,
jitter and 60-second call timeout. No workflow random seed or concurrency setting is used. Fault
rates are configured on the separately running mock server; record them in the `day24 run --note`
value. Development and final runs use `day24 run --note "dev"` and `day24 run --note "final"`.
