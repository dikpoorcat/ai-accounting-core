"""The actual CLI and stdio MCP share the typed reserve-receipt operation."""

import asyncio
import json
import subprocess
import sys
from uuid import uuid4

from jsonschema import Draft202012Validator
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.modular.domains.operations.test_receivable_reserve_expense import (
    KIND,
    bank_payment,
    ref,
    reserve_receipt,
    setup_facts,
)

from .conftest import native_login


def test_cli_and_mcp_post_partial_reserve_receipts_to_the_same_obligation(local, tmp_path):
    runtime, company, _ = local
    launch = [
        sys.executable,
        "-I",
        "-X",
        "utf8",
        "-m",
        "ai_accounting_modular.host.runtime.cli",
        "--catalog",
        str(runtime.catalog_path),
    ]
    path = tmp_path / "request.json"

    def cli(command, payload):
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        process = subprocess.run(
            [*launch, "call", command, "--input", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert process.returncode == 0, (process.stdout, process.stderr)
        return json.loads(process.stdout)

    def request(*facts, **extra):
        return {
            "contract": "ai-accounting-modular/1",
            "company_id": company.company_id,
            "command_id": str(uuid4()),
            "mutations": [{"op": "create", "expected_seq": 0, "fact": value} for value in facts],
            **extra,
        }

    (opening, original), prerequisites = setup_facts()
    payment = bank_payment(original, "remittance", "10000", "2026-01-08")
    first = reserve_receipt(original, "3000")
    second = reserve_receipt(original, "7000", row="备用金收款第2行")
    runtime.start()
    native_login(runtime)
    assert (
        cli("accounting-apply", request(original, payment, opening, **prerequisites))["completion"]
        == "complete"
    )
    schema_request = {"command": "accounting_apply", "kinds": [KIND]}
    schema = cli("accounting-schema", schema_request)
    first_request = request(first)
    Draft202012Validator(schema["request_schema"]).validate(first_request)
    assert cli("accounting-apply", first_request)["completion"] == "complete"
    review = {
        "company_id": company.company_id,
        "action": "inspect",
        "cutoff_period": "2026-01",
        "subject": {"type": "obligation", **ref(original, "collection")},
    }
    before = cli("accounting-review", {**review, "collection": "obligations"})
    assert before["items"][0]["amounts"]["remaining_fen"] == "7000"

    async def check_mcp():
        server = StdioServerParameters(command=sys.executable, args=[*launch[1:], "mcp"])
        async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("accounting_schema", schema_request)
            assert not result.isError and result.structuredContent == schema
            guide = await session.read_resource(f"accounting://guides/business/{KIND}")
            text = guide.contents[0].text
            assert "备用金" in text and "remittance" in text
            applied = await session.call_tool(
                "accounting_command",
                {"command": "accounting_apply", "payload": request(second)},
            )
            assert not applied.isError
            assert applied.structuredContent["completion"] == "complete", applied.structuredContent
            inspected = await session.call_tool(
                "accounting_command",
                {
                    "command": "accounting_review",
                    "payload": {**review, "collection": "settlements"},
                },
            )
            assert not inspected.isError
            return inspected.structuredContent

    reviewed_mcp = asyncio.run(check_mcp())
    assert reviewed_mcp == cli("accounting-review", {**review, "collection": "settlements"})
    items = reviewed_mcp["items"]
    assert {row["use"]["value"]["amount_fen"] for row in items} == {"3000", "7000"}
    assert all(row["movement"] is None and row["consumer_kind"] == KIND for row in items)
    after = cli("accounting-review", {**review, "collection": "obligations"})
    assert after["items"][0]["amounts"]["remaining_fen"] == "0"
