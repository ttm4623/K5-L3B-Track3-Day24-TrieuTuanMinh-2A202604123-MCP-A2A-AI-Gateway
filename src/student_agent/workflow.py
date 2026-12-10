from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .fallback import insufficient_evidence_output
from .resilience import ResilientGateway
from .trace import TraceWriter


_ZERO = Decimal("0.00")
_MONEY_FIELDS = ("payment_value", "value", "amount_brl", "amount")


async def demo_gateway_calls(case: dict[str, Any], gateway: ResilientGateway) -> None:
    case_id = case["case_id"]
    order_ids = case["referenced_order_ids"]
    if case_id != "L3A_MOCK_001" or not order_ids:
        raise ValueError("the gateway demo expects L3A_MOCK_001 with a referenced order")

    order_id = order_ids[0]
    for tool_name in ("get_order", "get_payments", "get_shipment"):
        evidence = await gateway.call(tool_name, case_id=case_id, order_id=order_id)
        print(json.dumps({
            "tool": tool_name,
            "evidence_ref": evidence["evidence_ref"],
            "data": evidence["data"],
        }, ensure_ascii=False, indent=2))


def _first(data: dict[str, Any], *names: str) -> Any:
    return next((data[name] for name in names if data.get(name) is not None), None)


def _rows(data: dict[str, Any] | None, key: str) -> list[dict[str, Any]]:
    if not data:
        return []
    value = data.get(key)
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _decimal(value: Any) -> Decimal:
    if isinstance(value, bool) or value is None:
        return _ZERO
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return _ZERO


def _amount(row: dict[str, Any]) -> Decimal:
    return _decimal(_first(row, *_MONEY_FIELDS))


def _status(row: dict[str, Any]) -> str:
    value = _first(row, "status", "payment_status", "refund_status", "order_status")
    status = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if "pending" in status or "processing" in status:
        return "pending"
    if any(token in status for token in ("failed", "declined", "rejected", "error")):
        return "failed"
    if any(token in status for token in ("refunded", "succeeded", "completed", "processed")):
        return "completed"
    return status


def _captured_payments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captured = {
        "capture", "captured", "paid", "approved", "success", "succeeded", "completed", "settled"
    }
    return [
        row for row in rows
        if _status(row) in captured or not _status(row)
    ]


def _refund_total(rows: list[dict[str, Any]]) -> Decimal:
    active = {
        "pending", "processing", "in_progress", "completed", "succeeded", "refunded", "processed"
    }
    return sum((_amount(row) for row in rows if _status(row) in active), _ZERO)


def _payment_reference(row: dict[str, Any]) -> str | None:
    value = _first(row, "payment_reference", "payment_id", "transaction_id")
    return str(value) if value is not None else None


def _payment_totals(
    payments: list[dict[str, Any]], items: list[dict[str, Any]]
) -> tuple[Decimal, Decimal, Decimal, str | None]:
    captures = _captured_payments(payments)
    captured_total = sum((_amount(row) for row in captures), _ZERO)
    expected_total = sum(
        (_decimal(row.get("price")) + _decimal(row.get("freight_value")) for row in items),
        _ZERO,
    )
    duplicate_total = _ZERO
    groups: dict[tuple[str, Decimal], list[dict[str, Any]]] = {}
    for row in captures:
        authorization = _first(row, "authorization_id", "authorization_reference")
        if authorization is not None:
            groups.setdefault((str(authorization), _amount(row)), []).append(row)
    duplicate_refs: list[str] = []
    for (_, amount), matches in groups.items():
        if len(matches) > 1:
            duplicate_total += amount * (len(matches) - 1)
            duplicate_refs.extend(
                reference for row in matches[1:]
                if (reference := _payment_reference(row)) is not None
            )
    excess_total = max(_ZERO, captured_total - expected_total)
    return captured_total, expected_total, max(duplicate_total, excess_total), (
        duplicate_refs[0] if duplicate_refs else None
    )


def _date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None


def _datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _flatten(value: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        return [
            pair
            for key, child in value.items()
            for pair in _flatten(child, f"{path}.{key}" if path else str(key))
        ]
    if isinstance(value, list):
        return [
            pair
            for index, child in enumerate(value)
            for pair in _flatten(child, f"{path}.{index}")
        ]
    return [(path.lower(), value)]


def _policy_rule(policy: dict[str, Any] | None, issue: str) -> tuple[str, Any] | None:
    if not policy:
        return None
    candidates = {
        "canceled_order_paid": ("canceled_or_unavailable_after_payment", "canceled_order"),
        "unavailable_order_paid": ("canceled_or_unavailable_after_payment", "unavailable_order"),
        "late_delivery_seller": ("late_delivery_seller", "seller_late", "late_delivery"),
        "late_delivery_logistics": ("late_delivery_logistics", "logistics_late", "late_delivery"),
        "payment_mismatch": ("payment_mismatch", "overcharge", "excess_capture"),
        "duplicate_charge": ("duplicate_capture", "duplicate_charge", "duplicate"),
        "refund_pending": ("pending", "refund_sla"),
        "refund_failed": ("failed", "refund_sla"),
        "unsupported_claim": ("unsupported_claim", "no_action"),
    }.get(issue, ())
    entries = _flatten(policy)
    for candidate in candidates:
        match = next(((path, value) for path, value in entries if candidate in path), None)
        if match:
            return match
    return None


def _rule_text(rule: tuple[str, Any] | None) -> str:
    if rule is None:
        return ""
    path, value = rule
    return f"{path} {value}".lower()


def _policy_refund(
    rule: tuple[str, Any] | None,
    *,
    issue: str,
    captured_total: Decimal,
    expected_total: Decimal,
    extra_total: Decimal,
    freight_total: Decimal,
    already_refunded: Decimal,
) -> tuple[Decimal, str | None]:
    text = _rule_text(rule)
    if "refund" not in text:
        return _ZERO, None
    if "full" in text or "entire" in text:
        return max(_ZERO, captured_total - already_refunded), "REFUND_FULL"
    if "shipping" in text or "freight" in text:
        return max(_ZERO, min(captured_total, freight_total) - already_refunded), "REFUND_SHIPPING"
    if any(token in text for token in ("duplicate", "excess", "overcharge", "overpayment")):
        amount = extra_total or max(_ZERO, captured_total - expected_total)
        return max(_ZERO, amount - already_refunded), "REFUND_EXCESS"
    if issue in {"canceled_order_paid", "unavailable_order_paid"} and "refund" in text:
        return max(_ZERO, captured_total - already_refunded), "REFUND_FULL"
    return _ZERO, None


def _preferred_delivery_source(policy: dict[str, Any] | None) -> str | None:
    for path, value in _flatten(policy or {}):
        if not isinstance(value, str):
            continue
        key = path.lower()
        if any(
            token in key for token in ("delivery", "delivered", "shipment", "source", "authority")
        ):
            text = value.lower()
            if "shipment" in text or "carrier" in text or "tracking" in text:
                return "shipment"
            if "order" in text:
                return "order"
    return None


def _route(message: str) -> set[str]:
    text = message.lower()
    routes: set[str] = set()
    payment_words = ("charge", "payment", "paid", "charged", "amount", "card", "money")
    delivery_words = ("late", "deliver", "arriv", "package", "shipment", "received", "where is")
    refund_words = ("refund", "reimburse", "money back")
    order_words = ("cancel", "unavailable", "stock", "out of stock")
    if any(word in text for word in payment_words + order_words + refund_words):
        routes.add("payment")
        routes.add("items")
    if any(word in text for word in delivery_words):
        routes.add("shipment")
        routes.add("items")
    if any(word in text for word in refund_words + order_words + payment_words):
        routes.add("refund")
    if not routes:
        routes.update(("payment", "items", "shipment", "refund"))
    return routes


def _output(
    case_id: str,
    *,
    issue: str,
    status: str,
    confidence: float,
    order_id: str | None,
    items: list[dict[str, Any]],
    payments: list[dict[str, Any]],
    shipment: dict[str, Any] | None,
    evidence_refs: list[str],
    cause_code: str,
    party_type: str = "unknown",
    party_id: str | None = None,
    refund_amount: Decimal = _ZERO,
    refund_entity: str | None = None,
    refund_reason: str | None = None,
    actions: list[str] | None = None,
    conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    amount = max(_ZERO, refund_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    refund_lines = []
    if amount > 0:
        refund_lines.append({
            "reason_code": refund_reason or cause_code,
            "amount_brl": float(amount),
            "entity_id": refund_entity or order_id,
        })
    item_ids = [
        str(value) for row in items
        if (value := _first(row, "item_id", "order_item_id")) is not None
    ]
    seller_ids = [
        str(value) for row in items
        if (value := row.get("seller_id")) is not None
    ]
    payment_refs = [
        reference for row in payments
        if (reference := _payment_reference(row)) is not None
    ]
    shipment_id = _first(shipment or {}, "shipment_id", "tracking_id")
    parties = [{"party_type": party_type, "party_id": party_id}]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": issue,
            "case_status": status,
            "confidence": confidence,
        },
        "affected_entities": {
            "order_ids": [order_id] if order_id else [],
            "item_ids": list(dict.fromkeys(item_ids))[:20],
            "seller_ids": list(dict.fromkeys(seller_ids))[:20],
            "payment_references": list(dict.fromkeys(payment_refs))[:20],
            "shipment_ids": [str(shipment_id)] if shipment_id is not None else [],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": parties,
        },
        "evidence_refs": list(dict.fromkeys(evidence_refs))[:30],
        "data_conflicts": (conflicts or [])[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": float(amount),
            "refund_lines": refund_lines,
        },
        "resolution_actions": list(dict.fromkeys(actions or []))[:8],
    }


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Investigate one complaint using scoped MCP evidence and policy."""
    case_id = case["case_id"]
    refs: list[str] = []
    failures: set[str] = set()
    referenced = case.get("referenced_order_ids", [])
    order_id = referenced[0] if len(referenced) == 1 else None

    def assign(agent: str, code: str) -> None:
        trace.emit(
            case_id=case_id, event_type="task_assigned", actor="coordinator",
            target=agent, decision_code=code,
        )

    def handoff(agent: str, code: str) -> None:
        trace.emit(
            case_id=case_id, event_type="handoff", actor=agent,
            target="coordinator", decision_code=code,
        )

    def finish(output: dict[str, Any], code: str) -> dict[str, Any]:
        trace.emit(
            case_id=case_id, event_type="verification_completed", actor="verifier",
            decision_code=code, evidence_refs=list(dict.fromkeys(refs))[:20],
        )
        return output

    async def call_agent(
        agent: str, decision: str, tool: str, **arguments: str
    ) -> dict[str, Any] | None:
        assign(agent, decision)
        outcome = await gateway.try_call(tool, case_id=case_id, **arguments)
        if not outcome.ok or outcome.evidence is None:
            failures.add(tool)
            handoff(agent, "TOOL_UNAVAILABLE")
            return None
        result = outcome.evidence
        refs.append(result["evidence_ref"])
        trace.emit(
            case_id=case_id, event_type="tool_result_consumed", actor=agent,
            tool_name=tool, evidence_refs=[result["evidence_ref"]],
        )
        handoff(agent, f"{tool.upper()}_READY")
        return result["data"]

    if order_id is None:
        assign("order-agent", "LOOKUP_ORDER")
        handoff("order-agent", "ORDER_ID_MISSING_OR_AMBIGUOUS")
        return finish(
            insufficient_evidence_output(case_id, reason="ORDER_ID_AMBIGUOUS"),
            "INSUFFICIENT_EVIDENCE",
        )

    order = await call_agent("order-agent", "LOOKUP_ORDER", "get_order", order_id=order_id)
    if order is None:
        return finish(
            insufficient_evidence_output(
                case_id, reason="TOOL_ORDER_UNAVAILABLE", evidence_refs=refs
            ),
            "INSUFFICIENT_EVIDENCE",
        )
    if not order.get("found", True):
        return finish(
            insufficient_evidence_output(
                case_id, reason="ORDER_NOT_FOUND", evidence_refs=refs
            ),
            "ORDER_NOT_FOUND",
        )

    routes = _route(str(case.get("customer_message", "")))
    items_data = (
        await call_agent("order-item-agent", "LOOKUP_ITEMS", "get_order_items", order_id=order_id)
        if "items" in routes else None
    )
    payments_data = (
        await call_agent("payment-agent", "RECONCILE_PAYMENTS", "get_payments", order_id=order_id)
        if "payment" in routes else None
    )
    shipment_data = (
        await call_agent("shipment-agent", "CHECK_DELIVERY", "get_shipment", order_id=order_id)
        if "shipment" in routes else None
    )
    refunds_data = (
        await call_agent("refund-agent", "CHECK_REFUND_STATUS", "get_refunds", order_id=order_id)
        if "refund" in routes else None
    )

    items = _rows(items_data, "items")
    payments = _rows(payments_data, "payments")
    refunds = _rows(refunds_data, "refunds")
    message = str(case.get("customer_message", "")).lower()
    order_status = _status(order)
    captured, expected, extra, duplicate_reference = _payment_totals(payments, items)
    freight = sum((_decimal(row.get("freight_value")) for row in items), _ZERO)
    already_refunded = _refund_total(refunds)
    has_order_total = bool(items) and all(
        "price" in row and "freight_value" in row for row in items
    )
    has_capture = captured > 0
    says_cancelled = any(word in message for word in ("cancel", "canceled", "cancelled"))
    says_unavailable = any(
        word in message for word in ("unavailable", "out of stock", "not available")
    )
    says_late = any(word in message for word in ("late", "after the promised", "way after"))
    says_not_received = any(
        phrase in message for phrase in ("never received", "not received", "did not receive")
    )
    says_refund_missing = any(word in message for word in ("refund", "money back", "reimburse"))
    says_payment_problem = any(
        word in message for word in ("charge", "payment", "paid", "amount", "card")
    )

    issue = "insufficient_evidence"
    cause = "INSUFFICIENT_EVIDENCE"
    party_type = "unknown"
    party_id: str | None = None
    confidence = 0.35
    issue_evidence_available = True
    conflict_rows: list[dict[str, Any]] = []
    chosen_delivery: Any = None

    order_delivery = _first(
        order, "delivered_at", "order_delivered_customer_date", "delivered_customer_date"
    )
    shipment_delivery = _first(
        shipment_data or {},
        "delivered_at",
        "delivered_customer_date",
        "order_delivered_customer_date",
    )
    order_estimate = _first(
        order, "estimated_delivery_date", "order_estimated_delivery_date"
    )
    shipment_estimate = _first(shipment_data or {}, "estimated_delivery_date")
    delivered_conflict = bool(
        order_delivery and shipment_delivery and str(order_delivery) != str(shipment_delivery)
    )
    estimate_conflict = bool(
        order_estimate and shipment_estimate and str(order_estimate) != str(shipment_estimate)
    )
    delivery_conflict = delivered_conflict or estimate_conflict
    data_sources: dict[str, Any] | None = None
    chosen_delivery = shipment_delivery or order_delivery
    if delivery_conflict:
        data_sources = await call_agent(
            "policy-agent", "RESOLVE_DELIVERY_SOURCE", "get_policy", topic="data_sources"
        )
        preferred = _preferred_delivery_source(data_sources)
        if delivered_conflict:
            conflict_rows.append({
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": preferred,
                "resolution_code": "POLICY_DATA_SOURCE",
            })
        if estimate_conflict:
            conflict_rows.append({
                "field": "estimated_delivery_date",
                "sources": ["order", "shipment"],
                "selected_source": preferred,
                "resolution_code": "POLICY_DATA_SOURCE",
            })
        if delivered_conflict and preferred == "order":
            chosen_delivery = order_delivery
        elif delivered_conflict and preferred == "shipment":
            chosen_delivery = shipment_delivery
        elif delivered_conflict:
            issue_evidence_available = False
        if estimate_conflict and preferred == "order":
            expected_delivery = order_estimate
        elif estimate_conflict and preferred == "shipment":
            expected_delivery = shipment_estimate
        elif estimate_conflict:
            issue_evidence_available = False
        else:
            expected_delivery = shipment_estimate or order_estimate
    else:
        expected_delivery = shipment_estimate or order_estimate

    refund_statuses = {_status(row) for row in refunds}
    if says_refund_missing and "failed" in refund_statuses:
        issue, cause, confidence = "refund_failed", "REFUND_PROCESSING_FAILED", 0.9
    elif says_refund_missing and "pending" in refund_statuses:
        issue, cause, confidence = "refund_pending", "REFUND_STILL_PROCESSING", 0.82
    elif (
        says_refund_missing
        and "completed" in refund_statuses
        and (
            (extra > 0 and already_refunded >= extra)
            or (captured > 0 and already_refunded >= captured)
        )
    ):
        issue, cause, confidence = "unsupported_claim", "REFUND_ALREADY_COMPLETED", 0.9
    elif order_status in {"unavailable", "out_of_stock"} or (
        says_unavailable and items_data is not None and not items
    ):
        if has_capture:
            issue, cause, confidence = "unavailable_order_paid", "UNAVAILABLE_ORDER_CAPTURED", 0.9
        elif payments_data is not None:
            issue, cause, confidence = "unsupported_claim", "NO_CAPTURE_FOR_UNAVAILABLE_ORDER", 0.86
        else:
            issue_evidence_available = False
    elif order_status in {"canceled", "cancelled"} or says_cancelled:
        if has_capture:
            issue, cause, confidence = "canceled_order_paid", "CANCELED_ORDER_CAPTURED", 0.9
        elif payments_data is not None:
            issue, cause, confidence = "unsupported_claim", "NO_CAPTURE_FOR_CANCELED_ORDER", 0.86
        else:
            issue_evidence_available = False
    elif says_payment_problem and payments_data is not None:
        duplicate = extra > 0 and duplicate_reference is not None
        if duplicate:
            issue, cause, confidence = "duplicate_charge", "DUPLICATE_CAPTURE", 0.93
        elif items_data is None or not has_order_total:
            issue_evidence_available = False
        elif expected > 0 and captured > expected:
            issue, cause, confidence = "payment_mismatch", "CAPTURE_EXCEEDS_ORDER_TOTAL", 0.9
        elif (
            len(_captured_payments(payments)) > 1
            and expected > 0
            and abs(captured - expected) <= Decimal("0.01")
        ):
            issue, cause, confidence = "valid_split_payment", "PAYMENT_SPLIT_WITHIN_TOTAL", 0.9
        elif payments_data.get("found", True):
            issue, cause, confidence = "unsupported_claim", "PAYMENTS_MATCH_ORDER_TOTAL", 0.83
        else:
            issue_evidence_available = False
    elif says_late:
        actual_date = _date(chosen_delivery)
        estimate_date = _date(expected_delivery)
        if actual_date is None or estimate_date is None:
            issue_evidence_available = False
        elif actual_date <= estimate_date:
            issue, cause, confidence = "unsupported_claim", "DELIVERY_WITHIN_PROMISE", 0.9
        else:
            handed = _first(
                shipment_data or {}, "handed_to_carrier_at", "shipped_at", "carrier_handover_at"
            )
            shipping_limits = [
                parsed for row in items
                if (parsed := _datetime(row.get("shipping_limit_date"))) is not None
            ]
            handover_at = _datetime(handed)
            if handover_at is None or not shipping_limits:
                issue_evidence_available = False
            elif handover_at > max(shipping_limits):
                issue, cause, confidence = "late_delivery_seller", "SELLER_HANDED_OVER_LATE", 0.9
                sellers = {
                    str(seller)
                    for row in items
                    if (seller := row.get("seller_id")) is not None
                }
                if len(sellers) == 1:
                    seller = next(iter(sellers))
                    party_type, party_id = "seller", str(seller)
            else:
                issue, cause, confidence = "late_delivery_logistics", "CARRIER_DELIVERY_LATE", 0.9
                carrier = _first(
                    shipment_data or {}, "carrier_id", "logistics_provider_id", "carrier"
                )
                if carrier is not None:
                    party_type, party_id = "logistics_provider", str(carrier)
    elif says_not_received:
        actual_date = _date(chosen_delivery)
        if actual_date is not None or order_status in {"delivered", "completed"}:
            issue, cause, confidence = "unsupported_claim", "DELIVERY_RECORDED", 0.88
        else:
            issue_evidence_available = False
    elif says_refund_missing and refunds_data is not None:
        if "completed" in refund_statuses:
            issue, cause, confidence = "unsupported_claim", "REFUND_ALREADY_COMPLETED", 0.9
        elif not refunds:
            issue_evidence_available = False
    else:
        issue_evidence_available = False

    if not issue_evidence_available:
        issue = "insufficient_evidence"
        cause = "REQUIRED_EVIDENCE_UNAVAILABLE"
        confidence = 0.2

    if issue == "insufficient_evidence":
        output = insufficient_evidence_output(
            case_id, reason=cause, evidence_refs=refs
        )
        output["affected_entities"]["order_ids"] = [order_id]
        output["data_conflicts"] = conflict_rows[:5]
        return finish(output, "INSUFFICIENT_EVIDENCE")

    topic = {
        "canceled_order_paid": "refund",
        "unavailable_order_paid": "refund",
        "late_delivery_seller": "late_delivery",
        "late_delivery_logistics": "late_delivery",
        "valid_split_payment": "payments",
        "payment_mismatch": "payments",
        "duplicate_charge": "payments",
        "refund_pending": "refund_sla",
        "refund_failed": "refund_sla",
        "unsupported_claim": (
            "late_delivery" if says_late or says_not_received else
            "refund_sla" if says_refund_missing else
            "payments"
        ),
    }[issue]
    policy_data = await call_agent(
        "policy-agent", f"APPLY_{topic.upper()}_POLICY", "get_policy", topic=topic
    )
    policy_rule = _policy_rule(policy_data, issue)
    if policy_data is not None:
        trace.emit(
            case_id=case_id, event_type="policy_decided", actor="policy-agent",
            decision_code=(
                policy_rule[0].upper().replace(".", "_") if policy_rule else "NO_MATCHING_RULE"
            )[:80],
            evidence_refs=[refs[-1]],
        )

    refund_amount = _ZERO
    refund_entity = order_id
    refund_reason: str | None = None
    actions: list[str] = []
    status = (
        "no_action"
        if issue in {"unsupported_claim", "valid_split_payment"}
        else "needs_investigation"
    )

    if issue in {"canceled_order_paid", "unavailable_order_paid",
                 "payment_mismatch", "duplicate_charge",
                 "late_delivery_seller", "late_delivery_logistics"}:
        refund_amount, refund_reason = _policy_refund(
            policy_rule,
            issue=issue,
            captured_total=captured,
            expected_total=expected,
            extra_total=extra,
            freight_total=freight,
            already_refunded=already_refunded,
        )
        if refund_amount > 0 and refund_reason:
            status = "action_required"
            actions = [refund_reason]
            if issue == "duplicate_charge" and duplicate_reference:
                refund_entity = duplicate_reference
        elif refund_reason:
            status = "no_action"
        elif issue in {"unsupported_claim", "valid_split_payment"}:
            status = "no_action"
    elif issue == "refund_pending":
        sla_days = next(
            (
                _decimal(value)
                for path, value in _flatten(policy_data or {})
                if isinstance(value, int | float)
                and any(token in path for token in ("sla", "days", "deadline"))
            ),
            None,
        )
        created = next(
            (
                _date(_first(row, "created_at", "requested_at", "refund_created_at"))
                for row in refunds
                if _date(_first(row, "created_at", "requested_at", "refund_created_at"))
            ),
            None,
        )
        received = _date(case.get("received_at"))
        if sla_days is not None and created and received:
            elapsed = (received - created).days
            if Decimal(elapsed) <= sla_days:
                status = "no_action"
                actions = ["WAIT_FOR_REFUND_SLA"]
            else:
                status = "action_required"
                actions = ["ESCALATE_OVERDUE_REFUND"]
        else:
            status = "needs_investigation"
            actions = ["ESCALATE_TO_MANUAL_REVIEW"]
    elif issue == "refund_failed":
        rule_text = _rule_text(policy_rule)
        if "retry" in rule_text:
            status, actions = "action_required", ["RETRY_REFUND"]
        elif "escalat" in rule_text or "manual_review" in rule_text:
            status, actions = "action_required", ["ESCALATE_REFUND"]
        else:
            status, actions = "needs_investigation", ["ESCALATE_TO_MANUAL_REVIEW"]
    elif issue == "unsupported_claim":
        status = "no_action"

    if issue in {
        "canceled_order_paid", "unavailable_order_paid", "payment_mismatch", "duplicate_charge"
    } and "get_refunds" in failures:
        status = "needs_investigation"
        refund_amount = _ZERO
        refund_reason = None
        actions = ["ESCALATE_TO_MANUAL_REVIEW"]

    if delivery_conflict and _preferred_delivery_source(data_sources) is None:
        status = "needs_investigation"
        refund_amount = _ZERO
        refund_reason = None
        actions = ["ESCALATE_TO_MANUAL_REVIEW"]

    if (
        issue in {
            "canceled_order_paid", "unavailable_order_paid", "payment_mismatch",
            "duplicate_charge", "late_delivery_seller", "late_delivery_logistics",
        }
        and status == "needs_investigation"
    ):
        actions = ["ESCALATE_TO_MANUAL_REVIEW"]

    output = _output(
        case_id,
        issue=issue,
        status=status,
        confidence=confidence if status != "needs_investigation" else min(confidence, 0.55),
        order_id=order_id,
        items=items,
        payments=payments,
        shipment=shipment_data,
        evidence_refs=refs,
        cause_code=cause,
        party_type=party_type,
        party_id=party_id,
        refund_amount=refund_amount,
        refund_entity=refund_entity,
        refund_reason=refund_reason,
        actions=actions,
        conflicts=conflict_rows,
    )

    financial = output["financial_resolution"]
    line_total = sum(
        (_decimal(line["amount_brl"]) for line in financial["refund_lines"]), _ZERO
    )
    valid_status = (
        status == "no_action" and line_total == 0
        or status == "action_required" and bool(actions)
        or status == "needs_investigation" and line_total == 0
    )
    valid_refs = all(reference in refs for reference in output["evidence_refs"])
    if (
        line_total != _decimal(financial["recommended_refund_brl"])
        or not valid_status
        or not valid_refs
    ):
        output = insufficient_evidence_output(
            case_id, reason="VERIFIER_DOWNGRADED", evidence_refs=refs
        )
        output["affected_entities"]["order_ids"] = [order_id]
        output["data_conflicts"] = conflict_rows[:5]
        return finish(output, "VERIFIER_DOWNGRADED")
    return finish(output, "PASS")
