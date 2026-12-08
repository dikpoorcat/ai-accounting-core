"""Public operating-domain factories, facts, and deterministic slot evaluation."""

from copy import deepcopy

from ai_accounting_modular.contracts.public import (
    BusinessQuery,
    ChangeDescription,
    ChangePlan,
    ContractError,
    DirectRelation,
    EvaluationContext,
    Fact,
    PostingPlan,
    ReadContext,
    UnitOfWork,
    validate_contract,
)
from ai_accounting_modular.storage.public import RepositoryFactory, module_schema

from ._advances import advance_fulfillment, advance_refund
from ._candidate_checks import validate_candidate as validate_operating_candidate
from ._common import issue
from ._description import DescriptionContext
from ._expenses import check_expense, expense
from ._income import other_income
from ._overpayment_pool import balance_dependency
from ._publications import publications
from ._relations import direct_relations, fact_relations, reference_edge, references, resource_uses
from ._relationships import deposit, overpayment, pass_through, pass_through_return, reimbursement
from ._repository import OperationsRepository
from ._reserve_expenses import (
    check_reserve_receipt,
    receipt_natural_key,
    receivable_reserve_expense,
    remittance_dependency,
)
from ._returns import expense_recovery, sale_return
from ._roles import check_roles, object_roles
from ._sales import advance, service_sale
from ._tax_description import dependencies as tax_dependencies
from ._tax_description import slots as tax_slots
from ._tax_release import releases

_CALCULATORS = {
    "operations.expense": expense,
    "operations.deposit": deposit,
    "operations.pass_through": pass_through,
    "operations.reimbursement": reimbursement,
    "operations.service_sale": service_sale,
    "operations.advance": advance,
    "operations.pass_through_return": pass_through_return,
    "operations.receivable_reserve_expense": receivable_reserve_expense,
    "operations.overpayment": overpayment,
    "operations.other_income": other_income,
    "operations.expense_recovery": expense_recovery,
    "operations.sale_return": sale_return,
    "operations.advance_fulfillment": advance_fulfillment,
    "operations.advance_refund": advance_refund,
}


def repository_factory() -> RepositoryFactory:
    return RepositoryFactory(module_schema("domains.operations"), OperationsRepository)


def _main_object(fact, posting=None):
    roles = object_roles(fact)
    if roles:
        return roles[0].object_id
    return next(
        (item["party_id"] for item in (posting or {}).get("obligations", ()) if "party_id" in item),
        None,
    )


def _validate_fact(fact):
    if (
        fact.get("kind") == "operations.reimbursement"
        and fact.get("data", {}).get("type") == "personal_payment"
        and "effective_on" not in fact
    ):
        raise ContractError(
            "needs_information",
            "真实个人付款需要实际付款日。",
            fact_issues=[
                issue(fact, "effective_on", "个人实际垫付必须提供真实日期。", precision=("day",))
            ],
        )
    validate_contract("business-facts.schema.json", "Fact", fact)
    if fact["kind"] == "operations.receivable_reserve_expense":
        check_reserve_receipt(fact)


class Operations:
    supported_kinds = tuple(_CALCULATORS)

    def declare_relations(self, changes, context) -> tuple[DirectRelation, ...]:
        context = DescriptionContext(context, changes)
        return tuple(
            relation
            for change in changes
            if change["op"] not in {"withdraw", "handoff_out"}
            for fact in (change.get("fact") or context.get_fact(change["business_id"]),)
            if fact is not None
            for relation in fact_relations(fact, context)
        )

    def describe_change(self, changes, context: EvaluationContext) -> ChangeDescription:
        context = DescriptionContext(context, changes)
        responsibilities, dependencies, published = [], [], []
        for change in changes:
            business_id, op = (
                change.get("business_id", change.get("fact", {}).get("business_id")),
                change["op"],
            )
            responsibility = {
                "business_id": business_id,
                "expected_seq": change["expected_seq"],
                "op": op,
                "complete_result_slots": [],
                "natural_key": None,
            }
            if op in {"withdraw", "handoff_out"}:
                responsibilities.append(responsibility)
                continue
            fact = change.get("fact") or context.get_fact(business_id)
            if fact is None:
                raise ContractError("invalid_input", "经营核算缺少完整业务事实。")
            _validate_fact(fact)
            if fact["business_id"] != business_id:
                raise ContractError("invalid_input", "责任业务身份与事实不一致。")
            if fact["kind"] not in _CALCULATORS:
                raise ContractError("unsupported_business", f"经营模块尚未实现：{fact['kind']}")
            if fact["kind"] == "operations.expense":
                check_expense(fact)
            slots = tax_slots(fact, context)
            responsibility.update(fact=deepcopy(fact), complete_result_slots=slots)
            published.extend(publications(fact, slots))
            dependencies.extend(tax_dependencies(fact, context, slots))
            dependencies.extend(resource_uses(fact))
            if fact["kind"] == "operations.overpayment":
                dependencies.append(balance_dependency(fact))
            if fact["kind"] == "operations.receivable_reserve_expense":
                responsibility["natural_key"] = receipt_natural_key(fact)
                dependencies.append(remittance_dependency(fact))
            responsibilities.append(responsibility)
            roles = object_roles(fact)
            check_roles(fact, context, roles)
            dependencies.extend(direct_relations(fact, context))
            if fact["kind"] == "operations.other_income":
                account_id = fact["data"]["funds_account_id"]
                account = context.get_object(account_id)
                if account is not None and account["kind"] == "platform_account":
                    dependencies.append(
                        {
                            "consumer_business_id": business_id,
                            "consumer_result_slot": "main",
                            "producer_kind": "object",
                            "producer_id": account_id,
                            "producer_public_slot": "main",
                            "read_mode": "collection",
                            "relation_kind": "identity",
                            "period_from": fact["period"],
                            "period_to": fact["period"],
                        }
                    )
            for ref in references(fact, context):
                money_sensitive = fact["kind"] in {
                    "operations.pass_through_return",
                    "operations.overpayment",
                }
                edge = reference_edge(fact, ref)
                if money_sensitive:
                    dependencies.append(
                        {
                            **edge,
                            "read_mode": "collection",
                            "period_from": "0001-01",
                            "period_to": "9999-12"
                            if fact["kind"] == "operations.overpayment"
                            else fact["period"],
                        }
                    )
                if fact["kind"] in {
                    "operations.expense_recovery",
                    "operations.sale_return",
                    "operations.advance_fulfillment",
                    "operations.advance_refund",
                } and ref["business_id"] in {
                    fact["data"].get("expense_id"),
                    fact["data"].get("sale_id"),
                    fact["data"].get("advance_id"),
                }:
                    dependencies.append(
                        {
                            **edge,
                            "read_mode": "collection",
                            "period_from": "0001-01",
                            "period_to": "9999-12",
                        }
                    )
        result = {
            "domain": "operations",
            "businesses": responsibilities,
            "dependencies": dependencies,
            "publications": published,
            "issues": [],
        }
        validate_contract("business-facts.schema.json", "ChangeDescription", result)
        return result

    def evaluate_slot(
        self, business_id: str, result_slot: str, context: EvaluationContext
    ) -> PostingPlan:
        fact = context.get_fact(business_id)
        if fact is None:
            raise ContractError("dependency_conflict", "经营业务当前事实不存在。")
        _validate_fact(fact)
        calculator = _CALCULATORS.get(fact["kind"])
        if calculator is None:
            raise ContractError("unsupported_business", f"经营模块尚未实现：{fact['kind']}")
        check_roles(fact, context, object_roles(fact))
        if result_slot == "main":
            plan = calculator(fact, context)
        elif result_slot in tax_slots(fact, context) and result_slot.startswith("tax:"):
            plan = releases(fact, result_slot[4:], context)
        else:
            raise ContractError("invalid_input", "该经营事实不承担所请求的完整结果槽。")
        validate_contract("business-facts.schema.json", "PostingPlan", plan)
        return plan

    def validate_candidate(self, plan, context):
        validate_contract("business-facts.schema.json", "ChangePlan", plan)
        if plan["domain"] != "operations" or plan["issues"]:
            raise ContractError("invalid_input", "经营候选计划不属于本模块或仍有未解问题。")
        validate_operating_candidate(plan, context)

    def apply_current(self, plan: ChangePlan, uow: UnitOfWork) -> None:
        validate_contract("business-facts.schema.json", "ChangePlan", plan)
        if plan["domain"] != "operations" or plan["issues"]:
            raise ContractError("invalid_input", "不能保存其他领域或仍有核算问题的经营变更。")
        repo = uow.repository("domains.operations")
        main = {
            posting["business_id"]: posting
            for posting in plan["plans"]
            if posting["result_slot"] == "main"
        }
        for responsibility in plan["businesses"]:
            if responsibility["op"] in {"withdraw", "handoff_out"}:
                repo.remove(responsibility["business_id"])
            elif (
                responsibility["op"] == "recalculate" and responsibility["business_id"] not in main
            ):
                # The unchanged main keeps its already-derived object projection.
                continue
            else:
                fact = responsibility["fact"]
                if fact["kind"] not in _CALCULATORS:
                    raise ContractError("unsupported_business", "不能保存尚未实现的经营事实。")
                repo.save(fact, _main_object(fact, main.get(fact["business_id"])))

    def export_current(self, ids, read_context: ReadContext) -> tuple[Fact, ...]:
        return read_context.repository("domains.operations").get(ids)

    def query_current(self, query: BusinessQuery, read_context: ReadContext) -> tuple[Fact, ...]:
        validate_contract("core.schema.json", "BusinessQuery", query)
        if query["company_id"] != read_context.company_id or query["family"] != "operations":
            raise ContractError("invalid_input", "经营查询的公司或领域不一致。")
        if query["period_from"] > query["period_to"]:
            raise ContractError("invalid_input", "查询起月不能晚于止月。")
        if query.get("status") == "withdrawn":
            return ()
        return read_context.repository("domains.operations").query(query)


def create_operations() -> Operations:
    return Operations()
