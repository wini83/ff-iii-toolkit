import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from ff_iii_luciferin.api import FireflyAPIError
from ff_iii_luciferin.domain.models import AccountBalance, SimplifiedAccount
from ff_iii_luciferin.services.transactions import FetchTransactionsStats

from api.routers import alior_review as router
from services.reconciliation import alior_review as review_service
from services.reconciliation.alior_corrections import (
    CorrectionSelection,
    WriteUnverified,
    apply_corrections,
    expense_account,
)
from services.reconciliation.alior_pdf import AliorStatement
from tests.routers.test_alior_review import ROOT, application
from tests.services.test_alior_matching import BLIK, operation
from tests.services.test_alior_proposals import PAYMENT, SHOP, payment, propose
from tests.services.test_reconciliation import ASSET, DAY


def test_corrections_report_partial_results_and_retry_without_duplicate_writes(
    monkeypatch,
):
    async def exercise():
        entries = {
            tx_id: payment(tx_id, amount=Decimal(17 + tx_id)) for tx_id in (1, 2, 3)
        }
        statement = AliorStatement(
            "0" * 26,
            "PLN",
            DAY,
            DAY,
            Decimal("100"),
            Decimal("43"),
            tuple(operation(PAYMENT, str(-tx.amount)) for tx in entries.values()),
        )
        owner, preview_id = uuid4(), uuid4()
        once_unreadable = False
        account = SimplifiedAccount(19, "shop.example", "expense", active=True)
        accounts = [
            SimplifiedAccount(ASSET.id, "Alior", "asset", iban=ASSET.iban, active=True)
        ]
        markers = set()
        progress_payloads = {}

        @asynccontextmanager
        async def lock(*args, **kwargs):
            yield

        async def preview(key, user):
            if key != preview_id or user != owner:
                raise router.PreviewNotFound()
            return SimpleNamespace(statement=statement)

        async def set_marker(key, value, *, nx=False, ex=None):
            if ex is not None:
                progress_payloads[key] = value
                return True
            assert value == "pending" and nx
            if key in markers:
                return False
            markers.add(key)
            return True

        async def delete_marker(key):
            markers.discard(key)

        store = SimpleNamespace(
            get=preview,
            redis=SimpleNamespace(
                lock=lock,
                set=set_marker,
                delete=delete_marker,
                get=AsyncMock(side_effect=lambda key: progress_payloads.get(key)),
            ),
        )
        app = application(store)
        firefly = AsyncMock()

        async def create_account(**kwargs):
            assert kwargs == {"name": account.name, "account_type": "expense"}
            accounts.append(account)
            raise FireflyAPIError("Lost create response")

        async def get_transaction(tx_id):
            nonlocal once_unreadable
            if tx_id == 2 and once_unreadable:
                once_unreadable = False
                raise FireflyAPIError("Lost read-back")
            return entries[tx_id]

        async def update_transaction(tx_id, update, **kwargs):
            nonlocal once_unreadable
            assert kwargs == {"apply_rules": False, "fire_webhooks": False}
            assert update.destination_id == account.id
            entries[tx_id] = replace(
                entries[tx_id],
                description=update.description,
                notes=update.notes,
                tags=update.tags,
                destination_account=replace(SHOP, id=account.id, name=account.name),
            )
            if tx_id == 2:
                once_unreadable = True
                raise FireflyAPIError("Lost write response")
            return entries[tx_id]

        async def fetch(*args, **kwargs):
            return list(entries.values()), FetchTransactionsStats()

        firefly.fetch_accounts.side_effect = lambda **kwargs: accounts
        firefly.get_account_balance.side_effect = lambda account_id, on_date: (
            AccountBalance(
                account_id,
                Decimal("43") if on_date == DAY else Decimal("100"),
                "PLN",
                on_date,
            )
        )
        firefly.get_transaction.side_effect = get_transaction
        firefly.update_transaction.side_effect = update_transaction
        firefly.create_account.side_effect = create_account
        monkeypatch.setattr(router, "review_client", lambda: firefly)
        monkeypatch.setattr(review_service, "fetch_transactions_with_stats", fetch)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"x-test-user": str(owner)},
        ) as api:
            path = f"{ROOT}/{preview_id}"

            async def proposals():
                response = await api.get(f"{path}/comparison")
                assert response.status_code == 200
                return {
                    row["proposals"]["transaction_id"]: row["proposals"]
                    for row in response.json()["comparison"]["rows"]
                    if row["proposals"]
                }

            progress_id = uuid4()

            async def apply(selections, preview_path=path):
                return await api.post(
                    f"{preview_path}/corrections",
                    json={"account_id": ASSET.id, "selections": selections},
                    headers={"X-Progress-ID": str(progress_id)},
                )

            original = await proposals()
            selections = [
                {
                    "transaction_id": tx_id,
                    "revision": original[tx_id]["revision"],
                    "enrich_blik": True,
                    "create_expense_account": True,
                }
                for tx_id in entries
            ]
            assert (await apply(selections, f"{ROOT}/{uuid4()}")).status_code == 404
            stale = [*selections[:2], {**selections[2], "revision": "0" * 64}]
            assert (await apply(stale)).status_code == 409
            firefly.update_transaction.assert_not_awaited()

            partial = await apply(selections)
            assert partial.status_code == 200
            assert [outcome["status"] for outcome in partial.json()["outcomes"]] == [
                "applied",
                "pending_verification",
                "not_processed",
            ]
            progress = await api.get(f"{path}/corrections/progress/{progress_id}")
            assert progress.status_code == 200
            assert [item["status"] for item in progress.json()["outcomes"]] == [
                "applied",
                "pending_verification",
            ]
            hidden = await api.get(
                f"{path}/corrections/progress/{progress_id}",
                headers={"x-test-user": str(uuid4())},
            )
            assert hidden.status_code == 404
            assert (await apply(selections)).status_code == 409

            fresh = await proposals()
            assert set(fresh) == {3}
            result = await apply(
                [
                    {
                        "transaction_id": 3,
                        "revision": fresh[3]["revision"],
                        "enrich_blik": True,
                        "account_id": account.id,
                    }
                ]
            )
            assert result.status_code == 200
            assert result.json()["outcomes"][0]["status"] == "applied"
            assert firefly.update_transaction.await_count == 3
            firefly.create_account.assert_awaited_once()
            for current in entries.values():
                assert current.notes.count("Payment domain: shop.example") == 1
                assert set(current.tags) == {"existing", "blik_done"}

    asyncio.run(exercise())


@pytest.mark.parametrize("confirm_both", [False, True])
def test_manual_pair_unlocks_only_its_corrections_and_rejects_stale_pairs(
    monkeypatch, confirm_both
):
    async def exercise():
        entries = {i: payment(i, description=BLIK, tags=[]) for i in (1, 2)}
        bank = (
            operation(f"{BLIK} first.example BPID:AB12"),
            operation(f"{BLIK} second.example BPID:CD34"),
        )
        statement = AliorStatement(
            "0" * 26, "PLN", DAY, DAY, Decimal("100"), Decimal("64"), bank
        )
        owner, preview_id = uuid4(), uuid4()

        @asynccontextmanager
        async def lock(*args, **kwargs):
            yield

        async def preview(key, user):
            if key != preview_id or user != owner:
                raise router.PreviewNotFound()
            return SimpleNamespace(statement=statement)

        store = SimpleNamespace(get=preview, redis=SimpleNamespace(lock=lock))
        firefly = AsyncMock()
        firefly.fetch_accounts.return_value = [
            SimplifiedAccount(ASSET.id, "Alior", "asset", iban=ASSET.iban, active=True)
        ]
        firefly.get_account_balance.side_effect = lambda account_id, on_date: (
            AccountBalance(account_id, Decimal("100"), "PLN", on_date)
        )
        firefly.get_transaction.side_effect = entries.__getitem__

        async def fetch(*args, **kwargs):
            return list(entries.values()), FetchTransactionsStats()

        async def write(tx_id, update, **kwargs):
            entries[tx_id] = replace(
                entries[tx_id],
                description=update.description,
                notes=update.notes,
                tags=update.tags,
            )

        firefly.update_transaction.side_effect = write
        monkeypatch.setattr(router, "review_client", lambda: firefly)
        monkeypatch.setattr(review_service, "fetch_transactions_with_stats", fetch)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application(store)),
            base_url="http://test",
            headers={"x-test-user": str(owner)},
        ) as api:
            path = f"{ROOT}/{preview_id}"

            async def compare(pairs):
                return await api.post(
                    f"{path}/comparison",
                    json={"account_id": ASSET.id, "manual_pairs": pairs},
                )

            original = await api.get(f"{path}/comparison")
            (group,) = original.json()["comparison"]["rows"]
            options = group["pairing"]
            assert options["operation_indices"] == [0, 1]
            assert group["proposals"] is None
            pair = {
                "operation_index": 1,
                "transaction_id": 1,
                "revision": options["revisions"]["1"],
            }
            assert (
                await compare([pair, {**pair, "operation_index": 0}])
            ).status_code == 409
            assert (
                await compare([pair, {**pair, "transaction_id": 2}])
            ).status_code == 409
            changed = await compare([pair])
            assert changed.status_code == 200
            matched, remaining = changed.json()["comparison"]["rows"]
            confirmed = matched["manual_pair"]
            assert {k: confirmed[k] for k in pair} == pair
            assert confirmed["proof"]
            assert matched["reason"] == "manual_pair"
            assert matched["bank"][0]["description"] == bank[1].description
            assert remaining["pairing"]["operation_indices"] == [0]
            assert list(remaining["pairing"]["revisions"]) == ["2"]
            assert remaining["proposals"] is None
            proposal = matched["proposals"]
            assert "second.example" in proposal["blik"]["description"]
            assert not proposal["requires_blik_pair_confirmation"]
            firefly.update_transaction.assert_not_awaited()
            invalid_proof = await compare([{**confirmed, "proof": "0" * 64}])
            assert invalid_proof.json()["dropped_manual_pairs"] == 1

            unpaired = await compare([])
            assert unpaired.json()["comparison"]["rows"][0]["proposals"] is None
            selection = {
                "transaction_id": 1,
                "revision": proposal["revision"],
                "enrich_blik": True,
            }
            original_tx = entries[1]
            entries[1] = replace(original_tx, notes="Changed in Firefly")
            payload = {
                "account_id": ASSET.id,
                "selections": [selection],
                "manual_pairs": [confirmed],
            }
            stale = await api.post(f"{path}/corrections", json=payload)
            assert stale.status_code == 409
            firefly.update_transaction.assert_not_awaited()
            refreshed = await compare([confirmed])
            assert refreshed.json()["dropped_manual_pairs"] == 1

            entries[1] = original_tx
            if confirm_both:
                other = {
                    "operation_index": 0,
                    "transaction_id": 2,
                    "revision": options["revisions"]["2"],
                }
                both = await compare([confirmed, other])
                assert both.status_code == 200
                assert both.json()["dropped_manual_pairs"] == 0
                other_confirmed = next(
                    row["manual_pair"]
                    for row in both.json()["comparison"]["rows"]
                    if row["manual_pair"]["transaction_id"] == 2
                )
                payload["manual_pairs"].append(other_confirmed)
            corrected = await api.post(f"{path}/corrections", json=payload)
            assert corrected.status_code == 200
            (outcome,) = corrected.json()["outcomes"]
            assert outcome["status"] == "applied"
            renewed = outcome["updated_manual_pair"]
            assert renewed["revision"] != pair["revision"]
            assert renewed["proof"] != confirmed["proof"]
            assert "second.example" in entries[1].description
            assert "BPID:cd34" in entries[1].description
            assert entries[2].description == BLIK
            firefly.update_transaction.assert_awaited_once()
            after = await compare([renewed, *payload["manual_pairs"][1:]])
            assert after.json()["dropped_manual_pairs"] == 0
            refreshed_rows = after.json()["comparison"]["rows"]
            assert refreshed_rows[0]["manual_pair"] == renewed
            if confirm_both:
                assert refreshed_rows[1]["manual_pair"] == other_confirmed
            else:
                assert refreshed_rows[1]["pairing"]["operation_indices"] == [0]

    asyncio.run(exercise())


@pytest.mark.parametrize("status_code", [400, 422])
def test_rejected_transaction_update_does_not_stop_the_batch(status_code):
    async def exercise():
        entries = {
            tx_id: payment(tx_id, amount=Decimal(17 + tx_id)) for tx_id in (1, 2)
        }
        rows = propose(
            [operation(PAYMENT, str(-tx.amount)) for tx in entries.values()],
            list(entries.values()),
        )
        proposals = {row.proposals.transaction_id: row.proposals for row in rows}

        async def update_transaction(tx_id, update, **kwargs):
            if tx_id == 1:
                raise FireflyAPIError("Validation failed", status_code=status_code)
            entries[tx_id] = replace(
                entries[tx_id],
                description=update.description,
                notes=update.notes,
                tags=update.tags,
            )

        firefly = AsyncMock()
        firefly.get_transaction.side_effect = entries.__getitem__
        firefly.update_transaction.side_effect = update_transaction
        result = await apply_corrections(
            firefly,
            AsyncMock(),
            rows,
            [
                CorrectionSelection(
                    transaction_id=tx_id,
                    revision=proposals[tx_id].revision,
                    enrich_blik=True,
                )
                for tx_id in entries
            ],
        )
        assert [(item.transaction_id, item.status) for item in result.outcomes] == [
            (1, "rejected"),
            (2, "applied"),
        ]
        assert "blik_done" not in entries[1].tags
        assert "blik_done" in entries[2].tags

    asyncio.run(exercise())


def test_retry_waits_for_an_unverified_account_creation():
    async def exercise():
        firefly = AsyncMock()
        firefly.fetch_accounts.return_value = []
        firefly.create_account.side_effect = FireflyAPIError("Lost create response")
        redis = AsyncMock()
        redis.set.side_effect = [True, False]

        with pytest.raises(WriteUnverified, match="Could not verify"):
            await expense_account(firefly, redis, "Shop.Example")
        with pytest.raises(WriteUnverified, match="still unverified"):
            await expense_account(firefly, redis, "Shop.Example")
        assert redis.set.call_args_list[0] == redis.set.call_args_list[1]
        firefly.create_account.assert_awaited_once()

        firefly.fetch_accounts.return_value = [
            SimplifiedAccount(19, "Shop.Example", "expense", active=True)
        ]
        assert await expense_account(firefly, redis, "Shop.Example") == 19
        firefly.create_account.assert_awaited_once()
        redis.delete.assert_awaited_once()

    asyncio.run(exercise())


def test_expense_account_name_is_case_sensitive():
    async def exercise():
        firefly = AsyncMock()
        redis = AsyncMock()
        lower = SimplifiedAccount(19, "spotify", "expense", active=True)
        upper = SimplifiedAccount(20, "SPOTIFY", "expense", active=True)
        firefly.fetch_accounts.return_value = [lower, upper]

        assert await expense_account(firefly, redis, "spotify") == 19
        assert await expense_account(firefly, redis, "SPOTIFY") == 20
        firefly.create_account.assert_not_awaited()

        firefly.fetch_accounts.return_value = [upper]
        firefly.create_account.return_value = lower
        assert await expense_account(firefly, redis, "spotify") == 19
        firefly.create_account.assert_awaited_once_with(
            name="spotify", account_type="expense"
        )

    asyncio.run(exercise())
