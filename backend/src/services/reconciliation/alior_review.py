"""Compare a validated Alior statement with a single Firefly asset account."""

import asyncio
import datetime
from calendar import monthrange
from collections import defaultdict
from decimal import Decimal
from typing import Literal
from uuid import UUID

from ff_iii_luciferin.api import FireflyAPIError, FireflyClient
from ff_iii_luciferin.domain.models import SimplifiedAccount
from ff_iii_luciferin.services.transactions import fetch_transactions_with_stats
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from services.domain.transaction import TxTag
from services.reconciliation.alior_matching import (
    AliorManualPair,
    AliorOperationsComparison,
    compare_alior_operations,
)
from services.reconciliation.alior_pairing import (
    ManualPairContext,
    apply_manual_pairs,
    current_confirmed_pairs,
)
from services.reconciliation.alior_pdf import AliorStatement
from services.reconciliation.alior_proposals import add_alior_proposals
from services.reconciliation.alior_transfers import add_own_transfers
from services.reconciliation.matching import account_movement, account_number


class ReviewAccount(BaseModel):
    id: int
    name: str


class BalanceValue(BaseModel):
    amount: Decimal | None = None
    date: datetime.date | None = None
    currency: str | None = None


BalanceIssue = Literal[
    "unavailable",
    "amount_missing",
    "invalid",
    "not_end_of_day",
    "date_mismatch",
    "currency_mismatch",
    "amount_mismatch",
]


class BalanceComparison(BaseModel):
    kind: Literal["opening", "closing"]
    bank: BalanceValue
    firefly: BalanceValue
    issues: list[BalanceIssue]
    difference: Decimal | None = None


class BalanceMovement(BaseModel):
    bank: Decimal
    firefly: Decimal
    currency: str
    difference: Decimal
    tagged_movement: Decimal | None = None
    difference_without_tagged: Decimal | None = None


class DailyBalance(BaseModel):
    day: datetime.date
    bank: Decimal
    firefly: Decimal | None
    difference: Decimal | None


class MonthlyBalances(BaseModel):
    currency: str
    days: list[DailyBalance]


class AliorReview(BaseModel):
    accounts: list[ReviewAccount]
    account: ReviewAccount | None = None
    balances: list[BalanceComparison] = Field(default_factory=list)
    balance_movement: BalanceMovement | None = None
    comparison: AliorOperationsComparison | None = None
    firefly_url: str | None = None
    dropped_manual_pairs: int = 0


class InvalidReviewAccount(ValueError):
    """The selected Firefly account no longer matches the statement."""


# Luciferin validates the returned account, date and time before exposing a balance.
_BALANCE_ERRORS: dict[str, BalanceIssue] = {
    "Missing account balance in Firefly III response": "amount_missing",
    "Invalid response schema for account balance": "invalid",
    "Balance is for a different date": "date_mismatch",
    "Balance is not for the end of the day": "not_end_of_day",
}
_DAILY_BALANCE_TIMEOUT = 15.0


async def _firefly_balance(
    client: FireflyClient, account_id: int, day: datetime.date, currency: str
) -> tuple[BalanceValue, list[BalanceIssue]]:
    try:
        balance = await client.get_account_balance(account_id, on_date=day)
    except FireflyAPIError as exc:
        return BalanceValue(), [_BALANCE_ERRORS.get(str(exc), "unavailable")]

    value = BalanceValue(
        amount=balance.amount, date=balance.as_of, currency=balance.currency_code
    )
    return value, [] if balance.currency_code == currency else ["currency_mismatch"]


async def compare_balance(
    client: FireflyClient,
    account_id: int,
    kind: Literal["opening", "closing"],
    day: datetime.date,
    amount: Decimal,
    currency: str,
) -> BalanceComparison:
    bank = BalanceValue(date=day, amount=amount, currency=currency)
    firefly, issues = await _firefly_balance(client, account_id, day, currency)
    if issues or firefly.amount is None:
        return BalanceComparison(kind=kind, bank=bank, firefly=firefly, issues=issues)

    difference = amount - firefly.amount
    return BalanceComparison(
        kind=kind,
        bank=bank,
        firefly=firefly,
        issues=["amount_mismatch"] if difference else [],
        difference=difference,
    )


def _matching_accounts(
    accounts: list[SimplifiedAccount], statement_account: str
) -> dict[int, ReviewAccount]:
    return {
        account.id: ReviewAccount(id=account.id, name=account.name)
        for account in accounts
        if account.type == "asset"
        and statement_account
        in {
            account_number(account.iban or ""),
            account_number(account.account_number or ""),
        }
    }


async def read_monthly_balances(
    client: FireflyClient,
    statement: AliorStatement,
    *,
    account_id: int,
    month: datetime.date,
) -> MonthlyBalances:
    deadline = asyncio.get_running_loop().time() + _DAILY_BALANCE_TIMEOUT
    async with asyncio.timeout_at(deadline):
        accounts = await client.fetch_accounts(account_type="all")
    if account_id not in _matching_accounts(accounts, statement.account):
        raise InvalidReviewAccount(
            "Choose a Firefly account with the statement account number."
        )

    start = max(month.replace(day=1), statement.date_from)
    end = min(
        month.replace(day=monthrange(month.year, month.month)[1]), statement.date_to
    )
    movements: dict[datetime.date, Decimal] = defaultdict(Decimal)
    bank = statement.opening_balance
    for operation in statement.operations:
        if operation.booking_date < start:
            bank += operation.amount
        elif operation.booking_date <= end:
            movements[operation.booking_date] += operation.amount

    # Limit concurrent reads against Firefly while loading a month.
    slots = asyncio.Semaphore(5)

    async def read_day(point: DailyBalance) -> None:
        async with slots:
            value, issues = await _firefly_balance(
                client, account_id, point.day, statement.currency
            )
        if not issues and value.amount is not None:
            point.firefly = value.amount
            point.difference = point.bank - value.amount

    days = []
    for ordinal in range(start.toordinal(), end.toordinal() + 1):
        day = datetime.date.fromordinal(ordinal)
        bank += movements[day]
        days.append(DailyBalance(day=day, bank=bank, firefly=None, difference=None))

    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            await asyncio.gather(*(read_day(point) for point in days))
    except TimeoutError:
        if not timeout.expired():
            raise
    return MonthlyBalances(currency=statement.currency, days=days)


async def compare_alior_statement(
    client: FireflyClient,
    statement: AliorStatement,
    *,
    account_id: int | None,
    preview_id: UUID | None = None,
    manual_pairs: list[AliorManualPair] | None = None,
    require_current_pairs: bool = False,
) -> AliorReview:
    all_accounts = await client.fetch_accounts(account_type="all")
    accounts = _matching_accounts(all_accounts, statement.account)
    options = sorted(
        accounts.values(), key=lambda account: (account.name.casefold(), account.id)
    )
    if account_id is None:
        if len(options) != 1:
            return AliorReview(accounts=options)
        account_id = options[0].id
    if account_id not in accounts:
        raise InvalidReviewAccount(
            "Choose a Firefly account with the statement account number."
        )

    opening_day = statement.date_from - datetime.timedelta(days=1)
    window_end = datetime.date.fromordinal(
        min(statement.date_to.toordinal() + 1, datetime.date.max.toordinal())
    )
    operation_dates = [
        op.operation_date for op in statement.operations if op.operation_date
    ]
    live, stats = await fetch_transactions_with_stats(
        client,
        tx_type="all",
        start_date=min(opening_day, min(operation_dates, default=opening_day)),
        end_date=max(window_end, max(operation_dates, default=window_end)),
    )
    opening, closing = await asyncio.gather(
        compare_balance(
            client,
            account_id,
            "opening",
            opening_day,
            statement.opening_balance,
            statement.currency,
        ),
        compare_balance(
            client,
            account_id,
            "closing",
            statement.date_to,
            statement.closing_balance,
            statement.currency,
        ),
    )
    context = ManualPairContext(preview_id, account_id) if preview_id else None
    requested_pairs = manual_pairs or []
    comparison = await run_in_threadpool(
        compare_alior_operations,
        statement,
        live,
        account_id,
        {account.id: account for account in all_accounts},
        skipped_multipart=stats.multipart,
        skipped_invalid=stats.invalid,
        confirmed_pairs=current_confirmed_pairs(requested_pairs, live, context),
    )
    comparison.rows, dropped_manual_pairs = await run_in_threadpool(
        apply_manual_pairs,
        comparison.rows,
        live,
        requested_pairs,
        context=context,
        require_current=require_current_pairs,
    )
    await run_in_threadpool(add_alior_proposals, comparison.rows, live, all_accounts)
    await run_in_threadpool(
        add_own_transfers, comparison.rows, statement, live, all_accounts, account_id
    )
    ready = [
        row.own_transfer
        for row in comparison.rows
        if row.own_transfer is not None and row.own_transfer.manual_reason is None
    ]
    peers = {
        plan.destination.id if plan.source.id == account_id else plan.source.id
        for plan in ready
    }
    slots = asyncio.Semaphore(5)

    async def read_currency(peer_id: int) -> str | None:
        async with slots:
            balance, _ = await _firefly_balance(
                client, peer_id, statement.date_to, statement.currency
            )
            return balance.currency

    peer_currencies = dict(
        zip(
            peers,
            await asyncio.gather(*(read_currency(peer) for peer in peers)),
            strict=True,
        )
    )
    for plan in ready:
        peer = plan.destination.id if plan.source.id == account_id else plan.source.id
        if (
            closing.firefly.currency != statement.currency
            or peer_currencies[peer] != statement.currency
        ):
            plan.manual_reason = (
                "Could not verify that both asset accounts use the statement currency."
            )
    balance_movement = None
    if opening.difference is not None and closing.difference is not None:
        bank_movement = statement.closing_balance - statement.opening_balance
        change_in_difference = closing.difference - opening.difference
        tagged = [
            account_movement(tx, account_id)
            for tx in live
            if TxTag.duplicate_delete in tx.tags
            and statement.date_from <= tx.date <= statement.date_to
            and tx.currency.code == statement.currency
        ]
        tagged_movement = sum(
            (movement for movement in tagged if movement is not None), Decimal(0)
        )
        balance_movement = BalanceMovement(
            bank=bank_movement,
            firefly=bank_movement - change_in_difference,
            currency=statement.currency,
            difference=change_in_difference,
            tagged_movement=tagged_movement or None,
            difference_without_tagged=change_in_difference + tagged_movement
            if tagged_movement
            else None,
        )
    return AliorReview(
        accounts=options,
        account=accounts[account_id],
        balances=[opening, closing],
        balance_movement=balance_movement,
        comparison=comparison,
        dropped_manual_pairs=dropped_manual_pairs,
    )
