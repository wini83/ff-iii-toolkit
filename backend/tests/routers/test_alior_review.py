"""Exercise upload, ownership and read-only comparison with synthetic evidence."""

import asyncio
import os
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Annotated
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI, Header
from ff_iii_luciferin.api import FireflyAPIError, FireflyClient
from ff_iii_luciferin.domain.models import AccountBalance, SimplifiedAccount
from ff_iii_luciferin.services.transactions import FetchTransactionsStats
from pydantic import SecretStr

from api.routers import alior_review as router
from services.guards import require_active_user
from services.infrastructure.redis import redis_connection
from services.infrastructure.redis_previews import (
    MAX_PREVIEWS_PER_USER,
    PREVIEW_TTL_SECONDS,
)
from services.reconciliation import alior_review as service
from services.reconciliation.alior_pdf import parse_pdf
from services.reconciliation.alior_preview import RedisAliorPreviewStore
from tests.services.test_alior_pdf import ACCOUNT, _pdf, _statement_page
from tests.services.test_reconciliation import SHOP, transaction

ROOT = "/api/reconciliation/alior/previews"
NRB = ACCOUNT.replace(" ", "")
DAY = date(2026, 9, 1)
CARD_TITLE = "TRANSAKCJA KARTĄ DEBETOWĄ"
MERCHANT = "EXAMPLE SHOP SP. Z O.O."


def statement_pdf():
    return _pdf(
        [
            _statement_page(
                1,
                2,
                [
                    ("2026.09.01", "", "Repeated", "-10,00", "990,00"),
                    ("2026.09.01", "", "Repeated", "-10,00", "980,00"),
                    ("2026.09.01", "", "Missing", "-5,00", "975,00"),
                ],
                closing="966,00",
            ),
            _statement_page(
                2,
                2,
                [
                    (
                        "2026.09.03",
                        "2026.08.29",
                        f"{CARD_TITLE}\n{MERCHANT} Poznan POL\nData transakcji: 2026-08-29",
                        "-9,00",
                        "966,00",
                    ),
                ],
            ),
        ]
    )


def application(store):
    app = FastAPI()
    app.include_router(router.router)
    app.state.alior_preview_store = store

    def current_user(x_test_user: Annotated[UUID, Header()]) -> UUID:
        return x_test_user

    app.dependency_overrides[require_active_user] = current_user
    return app


async def upload(api, content=None):
    return await api.post(
        ROOT,
        files={
            "file": (
                "synthetic.pdf",
                statement_pdf() if content is None else content,
                "application/pdf",
            )
        },
    )


def test_review_reuses_owned_preview_and_reports_differences_with_equal_balances(
    monkeypatch,
):
    async def exercise():
        redis = AsyncMock()
        entries = {}

        async def cache_preview(*args):
            key, payload, ttl = args[3], args[7], args[8]
            assert ttl == PREVIEW_TTL_SECONDS
            entries[key] = payload

        async def read_preview(key):
            return entries.get(key)

        redis.eval.side_effect = cache_preview
        redis.get.side_effect = read_preview
        store = RedisAliorPreviewStore(redis)
        firefly = AsyncMock(base_url="https://firefly.invalid", headers={})
        firefly.fetch_accounts.return_value = [
            SimplifiedAccount(1, "Alior", "asset", iban=f"PL {ACCOUNT}"),
            SimplifiedAccount(2, "Also Alior", "asset", account_number=NRB),
            SimplifiedAccount(3, "Another bank", "asset", account_number="0" * 26),
            SimplifiedAccount(
                SHOP.id, SHOP.name, "expense", account_number="1" * 22 + "4321"
            ),
        ]
        fetch = AsyncMock(
            return_value=(
                [
                    transaction(
                        id=10, date=DAY, amount=Decimal("10"), description="Repeated"
                    ),
                    transaction(
                        id=11, date=DAY, amount=Decimal("10"), description="Repeated"
                    ),
                    transaction(
                        id=12,
                        date=date(2026, 9, 2),
                        amount=Decimal("5"),
                        description="Extra",
                        notes="Invoice reference 17",
                        tags=["booked", "mcc-5411"],
                    ),
                    transaction(
                        id=13,
                        date=date(2026, 8, 29),
                        amount=Decimal("9"),
                        description=f"Transakcja kartą debetową, {MERCHANT}",
                    ),
                ],
                FetchTransactionsStats(),
            )
        )
        monkeypatch.setattr(router, "review_client", lambda: firefly)
        monkeypatch.setattr(router.settings, "FIREFLY_URL", "https://firefly.invalid")
        monkeypatch.setattr(service, "fetch_transactions_with_stats", fetch)

        by_date = {
            date(2026, 8, 31): Decimal("1000.00"),
            date(2026, 9, 30): Decimal("966.00"),
        }

        async def balance(account_id, *, on_date):
            assert account_id == 1
            return AccountBalance(account_id, by_date[on_date], "PLN", on_date)

        firefly.get_account_balance.side_effect = balance
        transport = httpx.ASGITransport(app=application(store))
        headers = {"x-test-user": str(uuid4())}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=headers
        ) as api:
            response = await upload(api)
            assert response.status_code == 201, response.text
            assert response.headers["cache-control"] == "no-store"
            data = response.json()
            assert len(data["operations"]) == 4
            assert data["operations"][2]["page"] == 1
            assert len(entries) == 1
            payload = next(iter(entries.values()))
            assert "%PDF" not in payload and "synthetic.pdf" not in payload
            assert data["opening_balance"] == "1000.00"
            url = f"{ROOT}/{data['id']}"
            loaded = await api.get(url)
            assert loaded.json() == data
            comparison_url = f"{url}/comparison"
            other_user = {"x-test-user": str(uuid4())}
            assert (await api.get(url, headers=other_user)).status_code == 404
            assert (
                await api.get(comparison_url, headers=other_user)
            ).status_code == 404

            undecided = (await api.get(comparison_url)).json()
            assert [account["id"] for account in undecided["accounts"]] == [1, 2]
            assert undecided["comparison"] is None
            fetch.assert_not_awaited()
            assert (
                await api.get(comparison_url, params={"account_id": 3})
            ).status_code == 422
            reviewed = await api.get(comparison_url, params={"account_id": 1})
            assert reviewed.status_code == 200, reviewed.text
            fetch.assert_awaited_once_with(
                firefly,
                tx_type="all",
                start_date=date(2026, 8, 29),
                end_date=date(2026, 10, 1),
            )
            output = reviewed.json()
            assert output["account"]["id"] == 1
            assert output["firefly_url"] == "https://firefly.invalid"
            assert {
                call.kwargs["on_date"]
                for call in firefly.get_account_balance.await_args_list
            } == {date(2026, 8, 31), date(2026, 9, 30)}
            assert all(not result["issues"] for result in output["balances"])
            assert output["balance_movement"]["difference"] == "0.00"
            rows = output["comparison"]["rows"]
            by_status = {row["status"]: row for row in rows}
            assert by_status["missing"]["bank"][0]["description"] == "Missing"
            assert by_status["extra"]["firefly"] == [
                {
                    "id": 12,
                    "date": "2026-09-02",
                    "description": "Extra",
                    "type": "withdrawal",
                    "counterparty_name": SHOP.name,
                    "counterparty_account_suffixes": ["4321"],
                    "notes": "Invoice reference 17",
                    "tags": ["booked", "mcc-5411"],
                }
            ]
            card = by_status["review"]
            assert card["reason"] == "date_difference"
            assert card["firefly"][0]["id"] == 13
            assert card["date_differences"] == [
                {"bank": "2026-09-03", "firefly": "2026-08-29", "days": -5}
            ]
            assert (
                card["bank"][0]["description"] == data["operations"][3]["description"]
            )
            assert card["proposals"]["transaction_id"] == 13
            assert card["proposals"]["page"] == 2
            assert card["proposals"]["counterparty"]["manual_reason"] == (
                "The booking dates differ."
            )
            firefly.update_transaction.assert_not_awaited()
            firefly.create_account.assert_not_awaited()
            group = by_status["balanced_group"]
            assert len(group["bank"]) == len(group["firefly"]) == 2

            firefly.fetch_accounts.return_value = firefly.fetch_accounts.return_value[
                :1
            ]
            by_date[date(2026, 8, 31)] = Decimal("975.00")
            by_date[date(2026, 9, 30)] = Decimal("931.50")
            transactions, stats = fetch.return_value
            fetch.return_value = (
                [
                    replace(tx, tags=["do-usuniecia"]) if tx.id == 12 else tx
                    for tx in transactions
                ],
                stats,
            )
            automatically_selected = await api.get(comparison_url)
            assert automatically_selected.status_code == 200
            assert automatically_selected.json()["account"]["id"] == 1
            assert automatically_selected.json()["balance_movement"] == {
                "bank": "-34.00",
                "firefly": "-43.50",
                "currency": "PLN",
                "difference": "9.50",
                "tagged_movement": "-5",
                "difference_without_tagged": "4.50",
            }

            async def daily_balance(account_id, *, on_date):
                assert account_id == 1
                if on_date.day == 2:
                    raise FireflyAPIError("Balance is not for the end of the day")
                currency = "EUR" if on_date.day == 3 else "PLN"
                return AccountBalance(account_id, Decimal("975.01"), currency, on_date)

            firefly.get_account_balance.side_effect = daily_balance
            daily_url = f"{url}/daily-balances"
            params = {"account_id": 1, "month": "2026-09-01"}
            assert (
                await api.get(daily_url, params=params, headers=other_user)
            ).status_code == 404
            assert (
                await api.get(daily_url, params={**params, "account_id": 3})
            ).status_code == 422
            assert (
                await api.get(daily_url, params={**params, "month": "2026-10-01"})
            ).status_code == 422
            daily_response = await api.get(daily_url, params=params)
            assert daily_response.status_code == 200
            assert daily_response.headers["cache-control"] == "no-store"
            daily = daily_response.json()
            assert daily["currency"] == "PLN"
            assert len(daily["days"]) == 30
            assert daily["days"][:3] == [
                {
                    "day": "2026-09-01",
                    "bank": "975.00",
                    "firefly": "975.01",
                    "difference": "-0.01",
                },
                {
                    "day": "2026-09-02",
                    "bank": "975.00",
                    "firefly": None,
                    "difference": None,
                },
                {
                    "day": "2026-09-03",
                    "bank": "966.00",
                    "firefly": None,
                    "difference": None,
                },
            ]
            assert daily["days"][-1]["bank"] == "966.00"
            entries.clear()
            expired = await api.get(url)
            assert expired.status_code == 404
            assert "Upload the PDF again" in expired.json()["detail"]

    asyncio.run(exercise())


def test_invalid_pdf_does_not_create_preview():
    async def exercise():
        redis = AsyncMock()
        transport = httpx.ASGITransport(app=application(RedisAliorPreviewStore(redis)))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"x-test-user": str(uuid4())},
        ) as api:
            response = await upload(api, b"%PDF-1.4\ninvalid document")
            assert response.status_code == 422
        redis.eval.assert_not_awaited()

    asyncio.run(exercise())


def test_daily_balances_carry_prior_month_movements_into_a_partial_month():
    statement = replace(parse_pdf(statement_pdf()), date_to=date(2026, 10, 2))
    firefly = AsyncMock()
    firefly.fetch_accounts.return_value = [
        SimplifiedAccount(1, "Alior", "asset", iban=NRB)
    ]

    async def daily_balance(account_id, *, on_date):
        return AccountBalance(account_id, Decimal("966.00"), "PLN", on_date)

    firefly.get_account_balance.side_effect = daily_balance
    result = asyncio.run(
        service.read_monthly_balances(
            firefly, statement, account_id=1, month=date(2026, 10, 1)
        )
    )
    assert [point.day for point in result.days] == [
        date(2026, 10, 1),
        date(2026, 10, 2),
    ]
    assert all(point.bank == statement.closing_balance for point in result.days)
    assert all(point.difference == Decimal("0.00") for point in result.days)


def test_daily_balances_deadline_keeps_available_points_and_cancels_pending_reads(
    monkeypatch,
):
    async def exercise():
        statement = replace(parse_pdf(statement_pdf()), date_to=date(2026, 10, 3))
        firefly = AsyncMock()
        firefly.fetch_accounts.return_value = [
            SimplifiedAccount(1, "Alior", "asset", iban=NRB)
        ]
        cancelled = asyncio.Event()

        async def daily_balance(account_id, *, on_date):
            if on_date.day == 2:
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return AccountBalance(account_id, Decimal("965.99"), "PLN", on_date)

        firefly.get_account_balance.side_effect = daily_balance
        monkeypatch.setattr(service, "_DAILY_BALANCE_TIMEOUT", 0.05)
        result = await asyncio.wait_for(
            service.read_monthly_balances(
                firefly, statement, account_id=1, month=date(2026, 10, 1)
            ),
            timeout=1,
        )
        assert cancelled.is_set()
        assert [point.day.day for point in result.days] == [1, 2, 3]
        assert [point.bank for point in result.days] == [Decimal("966.00")] * 3
        assert [point.difference for point in result.days] == [
            Decimal("0.01"),
            None,
            Decimal("0.01"),
        ]
        assert result.days[1].firefly is None

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("amount", "reported_at", "currency", "expected", "difference"),
    [
        ("42", "2026-09-01T23:59:59+02:00", "PLN", [], Decimal("0")),
        (
            "41.99",
            "2026-09-01T23:59:59+02:00",
            "PLN",
            ["amount_mismatch"],
            Decimal("0.01"),
        ),
        (
            "42.01",
            "2026-09-01T23:59:59+02:00",
            "PLN",
            ["amount_mismatch"],
            Decimal("-0.01"),
        ),
        ("41", "2026-09-01T23:59:59+02:00", "EUR", ["currency_mismatch"], None),
        ("41", "2026-09-02T23:59:59+02:00", "PLN", ["date_mismatch"], None),
        ("41", "2026-09-01T12:00:00+02:00", "PLN", ["not_end_of_day"], None),
        (None, "2026-09-01T23:59:59+02:00", "PLN", ["amount_missing"], None),
        ("NaN", "invalid", "PLN", ["invalid"], None),
        (None, None, None, ["unavailable"], None),
    ],
)
def test_firefly_dated_balance_preserves_data_and_reports_issues(
    amount, reported_at, currency, expected, difference
):
    def handle(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/accounts/1"
        assert request.url.params["date"] == "2026-09-01"
        if reported_at is None:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": "1",
                    "attributes": {
                        "current_balance": amount,
                        "current_balance_date": reported_at,
                        "currency_code": currency,
                    },
                }
            },
        )

    async def exercise():
        client = FireflyClient("http://firefly", "synthetic-token")
        await client.close()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client._client = http
            result = await service.compare_balance(
                client, 1, "opening", DAY, Decimal("42"), "PLN"
            )
        assert result.issues == expected
        assert result.difference == difference
        if not expected:
            assert result.firefly == result.bank

    asyncio.run(exercise())


def test_redis_shares_previews_and_expires_without_extending_ttl():
    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to exercise Redis TTL")

    async def exercise():
        owner = uuid4()
        namespace = f"ff-iii-toolkit:{{test-alior-{uuid4()}}}"
        async with redis_connection(SecretStr(url)) as redis:
            assert redis is not None
            store = RedisAliorPreviewStore(redis, namespace=namespace, ttl_seconds=1)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application(store)),
                base_url="http://test",
                headers={"x-test-user": str(owner)},
            ) as api:
                uploaded = await upload(api)
                assert uploaded.status_code == 201
            url_path = f"{ROOT}/{uploaded.json()['id']}"
            other_store = RedisAliorPreviewStore(redis, namespace=namespace)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application(other_store)),
                base_url="http://test",
                headers={"x-test-user": str(owner)},
            ) as api:
                assert (await api.get(url_path)).json() == uploaded.json()
                await asyncio.sleep(1.05)
                assert (await api.get(url_path)).status_code == 404

    asyncio.run(exercise())


def test_redis_owner_can_clear_statement_previews_and_upload_again():
    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("Set TEST_REDIS_URL to exercise Redis preview limits")

    async def exercise():
        owner = uuid4()
        other_owner = uuid4()
        namespace = f"ff-iii-toolkit:{{test-alior-{uuid4()}}}"
        statement = parse_pdf(statement_pdf())
        async with redis_connection(SecretStr(url)) as redis:
            assert redis is not None
            store = RedisAliorPreviewStore(redis, namespace=namespace)
            try:
                entries = [
                    await store.create(owner, statement)
                    for _ in range(MAX_PREVIEWS_PER_USER)
                ]
                other_preview = await store.create(other_owner, statement)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=application(store)),
                    base_url="http://test",
                    headers={"x-test-user": str(owner)},
                ) as api:
                    assert (await upload(api)).status_code == 429
                    assert (await api.get(f"{ROOT}/{entries[0].id}")).status_code == 200
                    cleared = await api.delete(ROOT)
                    assert cleared.status_code == 200
                    assert cleared.headers["cache-control"] == "no-store"
                    assert cleared.json() == {"removed": MAX_PREVIEWS_PER_USER}
                    assert (await api.delete(ROOT)).json() == {"removed": 0}
                    assert (await api.get(f"{ROOT}/{entries[0].id}")).status_code == 404
                    assert (
                        await store.get(other_preview.id, other_owner)
                    ) == other_preview
                    assert await redis.zcard(store.index) == 1
                    assert (await upload(api)).status_code == 201
            finally:
                await store.remove_owned(owner)
                await store.remove_owned(other_owner)

    asyncio.run(exercise())
