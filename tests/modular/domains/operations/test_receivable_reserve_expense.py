"""A sourced reserve receipt clears the original receivable in the real kernel."""

from copy import deepcopy
from hashlib import sha256
from uuid import uuid4

import pytest

from ai_accounting_modular.contracts.public import PageQuery
from ai_accounting_modular.host.public import create_offline_application
from ai_accounting_modular.ledger.public import LedgerQuery, SettlementEventQuery
from ai_accounting_modular.records.public import open_standard_bundle
from ai_accounting_modular.storage.public import company_structure_contract
from tests.modular.application._working_case import case as case
from tests.modular.application.test_isolated_targets import read_target
from tests.modular.application.test_isolated_targets import request as isolated_request
from tests.modular.ledger._financial_snapshot_review_support import BANK, PARTY_A, SOURCE, opening

KIND = "operations.receivable_reserve_expense"
PAYER = "55afc027-c9aa-4010-9126-349899a0645c"
PERIOD = "2026-01"


def fact(kind, data, *, day=None):
    entry = {
        "business_id": str(uuid4()),
        "kind": kind,
        "period": day[:7] if day else PERIOD,
        "evidence_ids": [SOURCE],
        "data": data,
    }
    if day:
        entry["effective_on"] = day
    return entry


def ref(entry, slot):
    return {"business_id": entry["business_id"], "slot": slot}


def owner_source():
    value = "合成收支凭据：期初银行余额、代付款、收款、备用金即时列支及工资。"
    return {
        "source_id": SOURCE,
        "kind": "owner_statement",
        "text": value,
        "sha256": sha256(value.encode()).hexdigest(),
        "archive_month": PERIOD,
    }


def setup_facts():
    parties = [
        (PAYER, "person", "合成付款员工", {}),
        (PARTY_A, "organization", "合成收缴机构", {}),
        (
            BANK,
            "bank_account",
            "合成银行账户",
            {
                "bank_name": "合成银行",
                "account_number": "synthetic-reserve",
                "currency": "CNY",
                "owner": "company",
            },
        ),
    ]
    objects = [
        {"object_id": key, "kind": kind, "name": name, "data": data, "expected_seq": 0}
        for key, kind, name, data in parties
    ]
    original = fact(
        "operations.pass_through",
        {"payer_id": PAYER, "beneficiary_id": PARTY_A, "amount_fen": "10000"},
    )
    return [opening(cash="100000"), original], {"objects": objects, "sources": [owner_source()]}


def bank_payment(original, slot, amount, day):
    return fact(
        "money.movement",
        {
            "type": "settlement",
            "funds_account_id": BANK,
            "direction": "outflow" if slot == "remittance" else "inflow",
            "amount_fen": amount,
            "payment_method": "individual",
            "allocations": [{"source": ref(original, slot), "amount_fen": amount}],
        },
        day=day,
    )


def reserve_receipt(original, amount="10000", *, day="2026-01-20", row="备用金收款第1行"):
    received = fact(
        KIND,
        {
            "source": ref(original, "collection"),
            "payer_id": PAYER,
            "amount_fen": amount,
            "reserve_channel_name": "合成备用金",
            "receipt_source": {"source_id": SOURCE, "location": row},
        },
        day=day,
    )
    # The exact receipt locator must be retained without duplicating its source in the envelope.
    received["evidence_ids"] = []
    return received


def offset(receivable, receivable_slot, payable, payable_slot, amount):
    return fact(
        "money.transfer",
        {
            "type": "offset",
            "offset_kind": "mutual_debt",
            "first": {"source": ref(receivable, receivable_slot), "amount_fen": amount},
            "second": {"source": ref(payable, payable_slot), "amount_fen": amount},
        },
        day="2026-01-16",
    )


def submit(case, *facts, **extra):
    result = case.app.accounting_apply(case.request(*facts, **extra))
    assert result["completion"] == "complete", result
    return result


def position(ledger, read, original, slot="collection"):
    (item,) = ledger.resolve([ref(original, slot)], "obligation", read)
    return item["balance"]


def main(case, entry):
    return case.get(entry["business_id"])["businesses"][0]["results"][0]


def snapshot(ledger, read, month=PERIOD):
    return ledger.financial_snapshot(
        {
            "company_id": read.company_id,
            "period_from": month,
            "period_to": month,
            "view": read.view,
        },
        read,
    )


def voucher_lines(voucher):
    return [
        (line["account_code"], line["debit_fen"], line["credit_fen"], line.get("party_id"))
        for line in voucher["lines"]
    ]


def test_exact_payments_support_one_expense_and_preserve_money_and_tax(case):
    (initial, original), prerequisites = setup_facts()
    first = bank_payment(original, "remittance", "4000", "2026-01-04")
    second = bank_payment(original, "remittance", "6000", "2026-01-20")
    ledger = case.kernel.ledger
    submit(case, original, first, initial, **prerequisites)
    with case.kernel.storage.read_unit(case.company) as read:
        prior_tax = ledger.tax_sales(PERIOD, PERIOD, read)

    collected = bank_payment(original, "collection", "2500", "2026-01-19")
    submit(case, collected)
    receipt = reserve_receipt(original, "7500")
    payload = case.request(receipt, second)
    committed = case.app.accounting_apply(payload)
    assert committed["completion"] == "complete", committed
    assert case.app.accounting_apply(payload)["accounting"] == "unchanged"

    saved = main(case, receipt)
    basis = saved["basis"]
    assert basis["effective_on"] == receipt["effective_on"]
    assert receipt["data"]["receipt_source"] in basis["source_locations"]
    (voucher,) = saved["vouchers"]
    assert voucher_lines(voucher) == [
        ("5602", "7500", "0", None),
        ("122105", "0", "7500", PAYER),
    ]
    proofs = [
        item for item in basis["adopted_quantities"] if item["type"] == "reserve_remittance_payment"
    ]
    assert [
        (item["source"], item["consumer"], item["actual_on"], item["amount_fen"])
        for item in sorted(proofs, key=lambda item: item["actual_on"])
    ] == [
        (ref(original, "remittance"), ref(first, "main"), first["effective_on"], "4000"),
        (ref(original, "remittance"), ref(second, "main"), second["effective_on"], "6000"),
    ]
    with case.kernel.storage.read_unit(case.company) as read:
        moves = ledger.fund_movements(BANK, PERIOD, PERIOD, read)
        assert len(moves) == 3
        assert {
            item.value["movement_id"] for item in moves if item.value["direction"] == "outflow"
        } == {item["movement_id"] for item in proofs}
        adopted_payments = ledger.query_business_settlements(
            SettlementEventQuery(PERIOD, PERIOD, source_refs=(ref(original, "remittance"),)),
            PageQuery(10),
            read,
        ).items
        assert len(adopted_payments) == 2
        by_settlement = {item["settlement_id"]: item for item in proofs}
        for event in adopted_payments:
            assert event.use.source in basis["source_results"]
            assert event.use.component == "money"
            exact = by_settlement[event.use.value["settlement_id"]]
            assert all(
                value == event.use.value[key] for key, value in exact.items() if key != "type"
            )
        assert {(item["business_id"], item["result_slot"]) for item in basis["source_results"]} >= {
            (first["business_id"], "main"),
            (second["business_id"], "main"),
            (original["business_id"], "main"),
        }
        collection = position(ledger, read, original)
        assert collection["money_settled_fen"] == "2500"
        assert collection["offset_settled_fen"] == "7500"
        assert collection["remaining_fen"] == "0"
        remittance = position(ledger, read, original, "remittance")
        assert remittance["money_settled_fen"] == "10000"
        assert remittance["remaining_fen"] == "0"
        assert ledger.query_obligations(LedgerQuery((receipt["business_id"],)), read).total == 0
        assert ledger.tax_sales(PERIOD, PERIOD, read) == prior_tax
        grain = snapshot(ledger, read)
        assert grain["balance_sheet"]["1"]["ending"]["amount_fen"] == "92500"
        assert grain["profit_statement"]["14"]["current"]["amount_fen"] == "7500"
        assert grain["pre_tax"]["profit_before_tax"]["amount_fen"] == "-7500"
        assert grain["cash_flow_statement"]["2"]["current"]["amount_fen"] == "2500"
        assert grain["cash_flow_statement"]["20"]["current"]["amount_fen"] == "-7500"


@pytest.mark.parametrize("problem", ("unpaid", "partial", "future", "offset"))
def test_remittance_must_already_be_fully_paid_in_real_money(case, problem):
    (initial, original), prerequisites = setup_facts()
    more = []
    if problem in {"partial", "future"}:
        amount, day = ("9999", "2026-01-19") if problem == "partial" else ("10000", "2026-01-21")
        more.append(bank_payment(original, "remittance", amount, day))
    elif problem == "offset":
        opposite = fact(
            "operations.pass_through",
            {"payer_id": PARTY_A, "beneficiary_id": PAYER, "amount_fen": "10000"},
        )
        more.extend([opposite, offset(opposite, "collection", original, "remittance", "10000")])
    receipt = reserve_receipt(original, "100")
    rejected = case.app.accounting_apply(
        case.request(receipt, *more, original, initial, **prerequisites)
    )
    assert rejected["completion"] == "not_saved", rejected
    assert case.get(original["business_id"], receipt["business_id"])["businesses"] == []


@pytest.mark.parametrize(
    "problem",
    (
        "missing_date",
        "missing_receipt_locator",
        "unregistered_source",
        "wrong_payer",
        "wrong_slot",
        "wrong_kind",
        "zero",
    ),
)
def test_missing_or_incompatible_receipt_facts_are_not_posted(case, problem):
    (initial, original), prerequisites = setup_facts()
    paid = bank_payment(original, "remittance", "10000", "2026-01-07")
    submit(case, original, initial, paid, **prerequisites)
    receipt = reserve_receipt(original)
    if problem == "missing_date":
        receipt.pop("effective_on")
    elif problem == "missing_receipt_locator":
        receipt["data"].pop("receipt_source")
    elif problem == "unregistered_source":
        receipt["data"]["receipt_source"]["source_id"] = str(uuid4())
    elif problem == "wrong_payer":
        receipt["data"]["payer_id"] = PARTY_A
    elif problem == "wrong_slot":
        receipt["data"]["source"]["slot"] = "remittance"
    elif problem == "wrong_kind":
        deposit = fact(
            "operations.deposit",
            {"type": "direct", "counterparty_id": PAYER, "amount_fen": "10000"},
        )
        submit(case, deposit)
        receipt["data"]["source"] = ref(deposit, "deposit")
    else:
        receipt["data"]["amount_fen"] = "0"
    result = case.app.accounting_apply(case.request(receipt))
    if problem in {"missing_date", "missing_receipt_locator"}:
        field = "/effective_on" if problem == "missing_date" else "/data/receipt_source"
        assert result["completion"] == "not_saved" and result["error"] == "needs_information", (
            result
        )
        assert field in {item["field"] for item in result["fact_issues"]}
    elif problem == "zero":
        assert result["status"] == "rejected" and result["code"] == "invalid_input", result
    else:
        assert result["completion"] == "not_saved", result
    assert case.get(receipt["business_id"])["businesses"] == []
    with case.kernel.storage.read_unit(case.company) as read:
        assert position(case.kernel.ledger, read, original)["remaining_fen"] == "10000"


def test_partial_receipts_and_wage_offset_share_capacity_but_not_receipt_identity(case):
    (initial, original), prerequisites = setup_facts()
    paid = bank_payment(original, "remittance", "10000", "2026-01-07")
    employment = fact(
        "people.employment",
        {
            "employee_id": PAYER,
            "effective_from": PERIOD,
            "social_insurance_participating": False,
            "housing_fund_participating": False,
            "contribution_shortfall": "reject",
        },
    )
    wage = fact(
        "people.remuneration",
        {
            "type": "wage",
            "person_id": PAYER,
            "gross_fen": "15000",
            "expense_area": "administration",
            "employment_id": employment["business_id"],
            "tax_basis": {
                "tax_period": PERIOD,
                "tax_fen": "0",
                "basis_type": "final_statement",
                "source": {"source_id": SOURCE},
            },
        },
    )
    deducted = offset(original, "collection", wage, "net_pay", "2000")
    submit(case, deducted, paid, wage, initial, original, employment, **prerequisites)
    first_receipt = reserve_receipt(original, "3000")
    submit(case, first_receipt)
    duplicate = reserve_receipt(original, "1", day="2026-01-21")
    rejected = case.app.accounting_apply(case.request(duplicate))
    assert rejected["error"] == "conflict", rejected
    over = reserve_receipt(original, "5001", row="备用金收款第2行")
    assert case.app.accounting_apply(case.request(over))["completion"] == "not_saved"
    second_receipt = reserve_receipt(original, "5000", row="备用金收款第2行")
    submit(case, second_receipt)
    with case.kernel.storage.read_unit(case.company) as read:
        assert position(case.kernel.ledger, read, original)["remaining_fen"] == "0"
        assert position(case.kernel.ledger, read, wage, "net_pay")["remaining_fen"] == "13000"
    additional_wage_offset = offset(original, "collection", wage, "net_pay", "1")
    incoming_bank = bank_payment(original, "collection", "1", "2026-01-28")
    for invalid in (duplicate, over, additional_wage_offset, incoming_bank):
        assert case.app.accounting_apply(case.request(invalid))["completion"] == "not_saved"
        assert case.get(invalid["business_id"])["businesses"] == []


def test_open_correction_and_later_remittance_changes_remain_atomic(case):
    (initial, original), prerequisites = setup_facts()
    paid = bank_payment(original, "remittance", "10000", "2026-01-07")
    receipt = reserve_receipt(original, "7000")
    ledger = case.kernel.ledger
    submit(case, initial, original, paid, **prerequisites)
    with case.kernel.storage.read_unit(case.company) as read:
        cash_before = ledger.fund_movements(BANK, PERIOD, PERIOD, read)
        before_snapshot = snapshot(ledger, read)
        assert len(cash_before) == 1
    submit(case, receipt)
    with case.kernel.storage.read_unit(case.company) as read:
        assert ledger.fund_movements(BANK, PERIOD, PERIOD, read) == cash_before
        after_snapshot = snapshot(ledger, read)
        assert after_snapshot["cash_flow_statement"] == before_snapshot["cash_flow_statement"]
        assert after_snapshot["balance_sheet"]["1"] == before_snapshot["balance_sheet"]["1"]
        assert before_snapshot["pre_tax"]["profit_before_tax"]["amount_fen"] == "0"
        assert after_snapshot["pre_tax"]["profit_before_tax"]["amount_fen"] == "-7000"
    before = main(case, receipt)["vouchers"][0]
    corrected = deepcopy(receipt)
    corrected["data"]["amount_fen"] = "6500"
    submit(case, mutations=[{"op": "replace", "expected_seq": 1, "fact": corrected}])
    after = main(case, corrected)["vouchers"][0]
    assert (after["voucher_id"], after["number"]) == (before["voucher_id"], before["number"])
    assert voucher_lines(after)[0] == ("5602", "6500", "0", None)

    withdraw_paid = {"op": "withdraw", "expected_seq": 1, "business_id": paid["business_id"]}
    late = deepcopy(paid)
    late["effective_on"] = "2026-01-26"
    for operation in (withdraw_paid, {"op": "replace", "expected_seq": 1, "fact": late}):
        rejected = case.app.accounting_apply(case.request(mutations=[operation]))
        assert rejected["completion"] == "not_saved", rejected
        assert main(case, corrected)["vouchers"] == [after]
        assert case.get(paid["business_id"])["businesses"][0]["fact"] == paid
    submit(
        case,
        mutations=[{"op": "withdraw", "expected_seq": 2, "business_id": receipt["business_id"]}],
    )
    with case.kernel.storage.read_unit(case.company) as read:
        assert position(case.kernel.ledger, read, original)["remaining_fen"] == "10000"
        assert (
            case.kernel.ledger.query_vouchers(LedgerQuery((receipt["business_id"],)), read).total
            == 0
        )
    submit(case, mutations=[withdraw_paid])


def test_closed_correction_keeps_formal_proof_and_rebuilds_final_document_on_v7(case, tmp_path):
    (initial, original), prerequisites = setup_facts()
    paid = bank_payment(original, "remittance", "10000", "2026-01-07")
    receipt = reserve_receipt(original, "9000")
    submit(case, receipt, paid, original, initial, **prerequisites)
    ledger = case.kernel.ledger
    with case.kernel.storage.read_unit(case.company) as read:
        (outbound,) = ledger.fund_movements(BANK, PERIOD, PERIOD, read)
        company_root = case.kernel.storage.company_metadata(read).company_root
    row_id = str(uuid4())
    statement = fact(
        "money.bank_statement",
        {
            "funds_account_id": BANK,
            "opening_fen": "100000",
            "closing_fen": "90000",
            "rows": [
                {
                    "row_id": row_id,
                    "source": {"source_id": SOURCE},
                    "actual_on": paid["effective_on"],
                    "direction": "outflow",
                    "amount_fen": "10000",
                }
            ],
        },
    )
    reconciliation = fact(
        "money.reconciliation",
        {
            "statement_id": statement["business_id"],
            "matches": [
                {
                    "statement_row_ids": [row_id],
                    "fund_movement_ids": [outbound.value["movement_id"]],
                }
            ],
        },
    )
    submit(case, statement, reconciliation)
    checked = case.prepare_close()
    assert checked["ready"], checked
    assert case.close(checked)["state"] == "closed"
    correction = deepcopy(receipt)
    correction["data"]["amount_fen"] = "8500"
    submit(
        case,
        correction_period="2026-02",
        mutations=[{"op": "replace", "expected_seq": 1, "fact": correction}],
    )
    with case.kernel.storage.read_unit(case.company, view="as_posted", as_of=PERIOD) as read:
        (frozen,) = ledger.get_results([receipt["business_id"]], read)
        assert receipt["data"]["receipt_source"] in frozen["basis"]["source_locations"]
        assert any(
            quantity["type"] == "reserve_remittance_payment"
            and quantity["consumer"] == ref(paid, "main")
            for quantity in frozen["basis"]["adopted_quantities"]
        )
        assert voucher_lines(frozen["vouchers"][0])[0] == ("5602", "9000", "0", None)
        assert position(ledger, read, original)["remaining_fen"] == "1000"
    with case.kernel.storage.read_unit(case.company) as read:
        vouchers = ledger.query_vouchers(LedgerQuery((receipt["business_id"],)), read).items
        assert {(row["period"], row["role"]) for row in vouchers} == {
            (PERIOD, "original"),
            ("2026-02", "reversal"),
            ("2026-02", "replacement"),
        }
        assert position(ledger, read, original)["remaining_fen"] == "1500"

    bundle = open_standard_bundle(company_root / "standard/current.json")
    assert [item for item in bundle.facts if item["kind"] == KIND] == [correction]
    assert company_structure_contract()["version"] == 7
    offline = create_offline_application()
    destination = tmp_path / "rebuilt"
    rebuilt = offline.accounting_isolated(
        isolated_request("rebuild", "run", bundle.manifest_path, destination)
    )
    assert rebuilt["state"] == "created", rebuilt
    with read_target(offline, destination) as read:
        assert offline.ledger.closed_through(read) is None
        (one,) = offline.ledger.query_vouchers(LedgerQuery((receipt["business_id"],)), read).items
        assert one["period"] == PERIOD and one["role"] == "original"
        assert voucher_lines(one)[0] == ("5602", "8500", "0", None)
        assert position(offline.ledger, read, original)["remaining_fen"] == "1500"
        assert [
            item.value for item in offline.ledger.fund_movements(BANK, PERIOD, PERIOD, read)
        ] == [outbound.value]
