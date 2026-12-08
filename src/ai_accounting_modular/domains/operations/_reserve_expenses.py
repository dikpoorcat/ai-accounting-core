"""Expense recognition for the direct reserve collection of an already advanced amount."""

from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5

from ai_accounting_modular.contracts.public import ContractError, ResourceCutoff, content_digest

from ._common import EXPENSE_ACCOUNTS, amount, base_plan, issue, line, referenced_result, reject
from ._relationships import _adopt_obligation, _resource


def check_reserve_receipt(fact):
    actual_on, receipt = fact.get("effective_on"), fact["data"].get("receipt_source")
    missing = []
    if actual_on is None:
        problem = issue(
            fact, "/effective_on", "需要实际收回并列支备用金的日期。", precision=("day",)
        )
        problem["meaning"] = "备用金费用和应收核销的实际日期"
        if receipt is not None:
            problem["reusable_sources"] = [deepcopy(receipt)]
        missing.append(problem)
    if receipt is None:
        problem = issue(
            fact,
            "/data/receipt_source",
            "需要定位确认了本次收回并列支备用金的原件或有效说明。",
            precision=("source",),
        )
        problem["meaning"] = "本次实际收回并列支备用金的主依据"
        missing.append(problem)
    if missing:
        raise ContractError(
            "needs_information", "备用金收回并列支尚有必要资料缺项。", fact_issues=missing
        )
    if actual_on[:7] != fact["period"]:
        reject("收到并列支备用金的实际日必须属于业务月份。", "invalid_input")


def receipt_natural_key(fact):
    data = fact["data"]
    return content_digest({"obligation": data["source"], "receipt": data["receipt_source"]})


def _remittance_ref(fact):
    return {"business_id": fact["data"]["source"]["business_id"], "slot": "remittance"}


def remittance_dependency(fact):
    ref = _remittance_ref(fact)
    return {
        "consumer_business_id": fact["business_id"],
        "consumer_result_slot": "main",
        "producer_kind": "business",
        "producer_id": ref["business_id"],
        "producer_public_slot": ref["slot"],
        "read_mode": "balance",
        "relation_kind": "settlement",
        "resource_components": ["money"],
        "period_from": "0001-01",
        "period_to": fact["period"],
        "effective_on": fact["effective_on"],
        "excluded_result_slots": [{"business_id": fact["business_id"], "result_slot": "main"}],
    }


def _paid_remittance(fact, context, original):
    cutoff = ResourceCutoff(fact["period"], fact["effective_on"])
    (state,) = context.resource_states(
        [_remittance_ref(fact)],
        "obligation",
        cutoff,
        excluding_consumer=(fact["business_id"], "main"),
        components=("money",),
    )
    remittance = state.definition
    obligation = remittance.value
    if (
        remittance.source != original.source
        or obligation["direction"] != "payable"
        or obligation["category"] != "pass_through"
    ):
        reject("原代收代付缺少同一正式结果的转付义务。")
    if state.money_settled_fen < amount(obligation):
        reject("截至本次收回日，原转付义务须已通过公司实际资金足额支付。")
    return state


def _adopt_remittance_payments(plan, state):
    basis = plan["basis"]
    _adopt_obligation(plan, state.definition)
    seen = {(ref["business_id"], ref["result_slot"]) for ref in basis["source_results"]}
    for use in state.uses:
        ref = use.source
        key = ref["business_id"], ref["result_slot"]
        if key not in seen:
            seen.add(key)
            basis["source_results"].append(deepcopy(ref))
        settlement = use.value
        basis["adopted_quantities"].append(
            {
                "type": "reserve_remittance_payment",
                "source": deepcopy(settlement["source"]),
                "consumer": deepcopy(settlement["consumer"]),
                "settlement_id": settlement["settlement_id"],
                "movement_id": settlement["movement_id"],
                "actual_on": settlement["actual_on"],
                "amount_fen": settlement["amount_fen"],
            }
        )


def receivable_reserve_expense(fact, context):
    data, actual_on = fact["data"], fact["effective_on"]
    source, total = data["source"], amount(data)
    original = referenced_result(fact, context, source)
    if original.target["kind"] != "operations.pass_through" or source["slot"] != "collection":
        reject("本项业务只接受原代收代付的应收槽。", "invalid_input")
    collection = _resource(context, source)
    obligation = collection.value
    if (
        collection.source != original.source
        or obligation["direction"] != "receivable"
        or obligation["category"] != "pass_through"
        or "offset" not in obligation["allowed_settlements"]
    ):
        reject("原代收代付缺少可核销的正式应收。")
    if obligation.get("party_id") != data["payer_id"]:
        reject("本次实际付款人必须与正式应收对象一致。", "invalid_input")
    remittance = _paid_remittance(fact, context, original)
    plan = base_plan(
        fact,
        context,
        {"amount_fen": data["amount_fen"], "treatment": "receivable_reserve_expense"},
        adopt_effective_on=True,
        source_locations=(data["receipt_source"],),
    )
    plan["basis"]["input"].pop("receipt_source")
    _adopt_obligation(plan, collection)
    _adopt_remittance_payments(plan, remittance)
    line(plan, EXPENSE_ACCOUNTS["administration"], debit=total, summary="列支备用金费用")
    line(
        plan,
        obligation["account_code"],
        credit=total,
        party=obligation["party_id"],
        summary="收回应收并列备用金费用",
    )
    plan["settlements"].append(
        {
            "settlement_id": str(uuid5(NAMESPACE_URL, f"operations:{fact['business_id']}:reserve")),
            "source": deepcopy(collection.reference),
            "consumer": {"business_id": fact["business_id"], "slot": "main"},
            "period": fact["period"],
            "amount_fen": data["amount_fen"],
            "method": "offset",
            "actual_on": actual_on,
        }
    )
    return plan
