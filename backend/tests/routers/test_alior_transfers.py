import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from ff_iii_luciferin.api import FireflyAPIError
from ff_iii_luciferin.domain.models import (
    AccountBalance,
    AccountType,
    Currency,
    FXContext,
    SimplifiedAccount,
    TxType,
)
from ff_iii_luciferin.services.transactions import FetchTransactionsStats

from api.routers import alior_review as router
from services.reconciliation import alior_review as service
from services.reconciliation.alior_pdf import AliorStatement
from tests.routers.test_alior_review import ROOT, application
from tests.services.test_alior_matching import ACCOUNT_NUMBER, operation
from tests.services.test_reconciliation import ASSET, DAY, SHOP, transaction

AMOUNT = Decimal("4490.60")
CREDIT = replace(ASSET, id=22, name="Synthetic credit card", iban=f"PL{ACCOUNT_NUMBER}")
DESTINATION = replace(SHOP, name="(unknown destination account)", iban="PL" + "9" * 26)
SOURCE = replace(SHOP, id=19, name="(unknown source account)", type=AccountType.REVENUE)
TITLE = "spłata karty kredytowej 1234xxxxxxxx9876"


@pytest.mark.parametrize(
    "variant",
    [
        "two",
        "single",
        "own-placeholder",
        "own-ambiguous",
        "own-standing-order",
        "own-standing-order-reconciled",
        "own-standing-order-other-title",
        "own-standing-order-ambiguous",
        "fx",
        "currency",
        "booking",
        "ambiguous",
        "weak",
        "late-reference",
        "unrelated-description",
        "failed-conversion",
        "lost-notes",
    ],
)
def test_credit_card_repair_uses_the_statement_account_and_verifies_writes(
    monkeypatch, variant
):
    single_eligible = {"single", "own-placeholder", "own-standing-order"}
    standing_order_blockers = {
        "own-standing-order-reconciled": "A candidate has already been reconciled.",
        "own-standing-order-other-title": "Another entry needs independent evidence before choosing this transfer.",
        "own-standing-order-ambiguous": "Another entry needs independent evidence before choosing this transfer.",
    }

    async def exercise():
        statement = AliorStatement(
            "0" * 26,
            "PLN",
            DAY,
            DAY + timedelta(days=2),
            Decimal("5000"),
            Decimal("509.40"),
            (
                operation(
                    f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Synthetic Bank Nowa Bankowość Mobilna "
                    "spłata karty kredytowej 1234xxxxxxx x9876",
                    str(-AMOUNT),
                    counterparty=ACCOUNT_NUMBER,
                ),
            ),
        )
        entries = {
            10: transaction(
                10, amount=AMOUNT, description=TITLE, destination_account=DESTINATION
            ),
            11: transaction(
                11,
                amount=AMOUNT,
                description=TITLE,
                type=TxType.DEPOSIT,
                source_account=SOURCE,
                destination_account=CREDIT,
                tags=["imported"],
            ),
        }
        if variant == "single" or variant.startswith("own-"):
            del entries[11]
        if variant.startswith("own-"):
            header = (
                "ZLECENIE STAŁE"
                if variant.startswith("own-standing-order")
                else "PRZELEW WŁASNY"
            )
            title = (
                "Regular payment"
                if variant == "own-standing-order-other-title"
                else "Przelew własny"
            )
            statement = replace(
                statement,
                operations=(
                    replace(
                        statement.operations[0],
                        description=f"{header} {ACCOUNT_NUMBER} Przelew własny "
                        f"Nowa Bankowość Mobilna {title}",
                    ),
                ),
            )
            entries[10] = replace(
                entries[10],
                description="Przelew własny",
                reconciled=variant == "own-standing-order-reconciled",
                tags=["booked"],
            )
            if variant in {"own-ambiguous", "own-standing-order-ambiguous"}:
                entries[12] = replace(entries[10], id=12, transaction_journal_id=112)
        if variant == "booking":
            entries[11] = replace(entries[11], date=DAY + timedelta(days=1))
        if variant == "ambiguous":
            entries[12] = replace(entries[10], id=12, transaction_journal_id=112)
        if variant == "fx":
            entries[11] = replace(
                entries[11],
                fx=FXContext(
                    original_currency=Currency("EUR", "€", 2),
                    original_amount=Decimal("1000"),
                ),
            )
        if variant == "weak":
            entries[11] = replace(entries[11], description="Transfer received")
        if variant == "late-reference":
            reference = "OBATEST0000000001"
            statement = replace(
                statement,
                operations=(
                    replace(
                        statement.operations[0],
                        description=f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Synthetic Bank Nowa Bankowość Mobilna {reference}",
                    ),
                ),
            )
            entries[10] = replace(entries[10], description=reference)
            entries[11] = replace(
                entries[11], description=reference, date=DAY + timedelta(days=2)
            )
        if variant == "unrelated-description":
            entries[11] = replace(
                entries[11],
                type=TxType.TRANSFER,
                source_account=ASSET,
                description="Transakcja kartą debetową, Example merchant",
            )
        owner, preview_id = uuid4(), uuid4()

        @asynccontextmanager
        async def lock(*args, **kwargs):
            yield

        async def get_preview(preview, user):
            if preview != preview_id or user != owner:
                raise router.PreviewNotFound()
            return SimpleNamespace(statement=statement)

        store = SimpleNamespace(get=get_preview, redis=SimpleNamespace(lock=lock))
        app = application(store)
        app.state.snapshot_store = SimpleNamespace(invalidate=AsyncMock())
        firefly = AsyncMock()
        firefly.fetch_accounts.return_value = [
            SimplifiedAccount(ASSET.id, "Alior", "asset", iban=ASSET.iban, active=True),
            SimplifiedAccount(
                CREDIT.id, CREDIT.name, "asset", iban=CREDIT.iban, active=True
            ),
        ]
        firefly.get_transaction.side_effect = entries.__getitem__

        async def balance(account_id, *, on_date):
            currency = (
                "EUR" if variant == "currency" and account_id == CREDIT.id else "PLN"
            )
            return AccountBalance(account_id, Decimal("509.40"), currency, on_date)

        async def fetch(*args, **kwargs):
            return list(entries.values()), FetchTransactionsStats()

        async def update(tx_id, patch, **kwargs):
            assert kwargs == {"apply_rules": False, "fire_webhooks": False}
            tx = entries[tx_id]
            if patch.type is not None:
                assert (patch.type, patch.source_id, patch.destination_id) == (
                    TxType.TRANSFER,
                    ASSET.id,
                    CREDIT.id,
                )
                tx = replace(
                    tx,
                    type=TxType.TRANSFER,
                    source_account=ASSET,
                    destination_account=CREDIT,
                )
                if variant == "lost-notes":
                    tx = replace(tx, notes=None)
            if patch.tags is not None:
                tx = replace(tx, tags=patch.tags)
            entries[tx_id] = tx
            return tx

        firefly.get_account_balance.side_effect = balance
        firefly.update_transaction.side_effect = update
        monkeypatch.setattr(router, "review_client", lambda: firefly)
        monkeypatch.setattr(service, "fetch_transactions_with_stats", fetch)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"x-test-user": str(owner)},
        ) as api:
            path = f"{ROOT}/{preview_id}"

            async def proposal():
                response = await api.get(f"{path}/comparison")
                assert response.status_code == 200, response.text
                return next(
                    row["own_transfer"]
                    for row in response.json()["comparison"]["rows"]
                    if row["own_transfer"]
                )

            plan = await proposal()
            assert plan["destination"]["id"] == CREDIT.id
            assert plan["source"]["id"] == ASSET.id
            request = {
                "account_id": ASSET.id,
                "operation_key": plan["operation_key"],
                "revision": plan["revision"],
                "keep_id": 10,
            }
            if variant in {"failed-conversion", "lost-notes"}:
                if variant == "failed-conversion":
                    firefly.update_transaction.side_effect = FireflyAPIError(
                        "Failed to write"
                    )
                assert (
                    await api.post(f"{path}/own-transfers", json=request)
                ).status_code == 502
                assert entries[10].type == (
                    TxType.WITHDRAWAL
                    if variant == "failed-conversion"
                    else TxType.TRANSFER
                )
                assert (
                    await api.post(
                        f"{path}/own-transfers", json={**request, "duplicate_id": 11}
                    )
                ).status_code == 409
                assert entries[11].tags == ["imported"]
                assert [
                    call.args[0] for call in firefly.update_transaction.await_args_list
                ] == [10]
                return

            if variant not in single_eligible | {"two"}:
                assert plan["manual_reason"]
                if variant in standing_order_blockers:
                    assert plan["manual_reason"] == standing_order_blockers[variant]
                assert (
                    await api.post(f"{path}/own-transfers", json=request)
                ).status_code == 409
                firefly.update_transaction.assert_not_awaited()
                return

            if variant in single_eligible:
                assert [candidate["id"] for candidate in plan["candidates"]] == [10]
                assert plan["manual_reason"] is None
                response = await api.post(f"{path}/own-transfers", json=request)
                assert response.status_code == 200, response.text
                assert entries[10].type == TxType.TRANSFER
                assert firefly.update_transaction.await_count == 1
                reviewed = (await api.get(f"{path}/comparison")).json()["comparison"][
                    "rows"
                ]
                assert all(row["own_transfer"] is None for row in reviewed)
                return

            assert not plan["manual_reason"]
            assert [candidate["id"] for candidate in plan["candidates"]] == [10, 11]
            assert (
                await api.post(
                    f"{path}/own-transfers",
                    json=request,
                    headers={"x-test-user": str(uuid4())},
                )
            ).status_code == 404
            assert (
                await api.post(
                    f"{path}/own-transfers", json={**request, "duplicate_id": 11}
                )
            ).status_code == 409
            firefly.update_transaction.assert_not_awaited()

            response = await api.post(f"{path}/own-transfers", json=request)
            assert response.status_code == 200, response.text
            assert firefly.update_transaction.await_count == 1
            assert entries[11].tags == ["imported"]
            assert (
                await api.post(f"{path}/own-transfers", json=request)
            ).status_code == 409
            plan = await proposal()
            assert plan["candidates"][0]["verified_transfer"]
            assert entries[10].type == TxType.TRANSFER

            # A failed marking leaves the confirmed transfer available for retry.
            firefly.update_transaction.side_effect = FireflyAPIError("Failed to write")
            mark = {**request, "revision": plan["revision"], "duplicate_id": 11}
            assert (
                await api.post(f"{path}/own-transfers", json=mark)
            ).status_code == 502
            assert entries[11].tags == ["imported"]
            firefly.update_transaction.side_effect = update
            response = await api.post(f"{path}/own-transfers", json=mark)
            assert response.status_code == 200, response.text
            assert entries[11].tags == ["imported", "do-usuniecia"]
            tagged = await proposal()
            assert tagged["candidates"][1]["marked_duplicate"]
            assert [
                call.args[0] for call in firefly.update_transaction.await_args_list
            ] == [10, 11, 11]

    asyncio.run(exercise())
