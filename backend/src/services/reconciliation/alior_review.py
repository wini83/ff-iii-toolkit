"""Compare a validated Alior statement with a single Firefly asset account."""

import asyncio
import datetime
from decimal import Decimal
from typing import Literal

from ff_iii_luciferin.api import FireflyAPIError, FireflyClient
from ff_iii_luciferin.services.transactions import fetch_transactions_with_stats
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from services.reconciliation.alior_matching import (
    AliorOperationsComparison,
    compare_alior_operations,
)
from services.reconciliation.alior_pdf import AliorStatement
from services.reconciliation.matching import account_number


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


class AliorReview(BaseModel):
    accounts: list[ReviewAccount]
    account: ReviewAccount | None = None
    balances: list[BalanceComparison] = Field(default_factory=list)
    balance_movement: BalanceMovement | None = None
    comparison: AliorOperationsComparison | None = None
    firefly_url: str | None = None


class InvalidReviewAccount(ValueError):
    """The selected Firefly account no longer matches the statement."""


# Luciferin validates the returned account, date and time before exposing a balance.
_BALANCE_ERRORS: dict[str, BalanceIssue] = {
    "Missing account balance in Firefly III response": "amount_missing",
    "Invalid response schema for account balance": "invalid",
    "Balance is for a different date": "date_mismatch",
    "Balance is not for the end of the day": "not_end_of_day",
}


async def compare_balance(
    client: FireflyClient,
    account_id: int,
    kind: Literal["opening", "closing"],
    day: datetime.date,
    amount: Decimal,
    currency: str,
) -> BalanceComparison:
    bank = BalanceValue(date=day, amount=amount, currency=currency)
    try:
        balance = await client.get_account_balance(account_id, on_date=day)
    except FireflyAPIError as exc:
        issue = _BALANCE_ERRORS.get(str(exc), "unavailable")
        return BalanceComparison(
            kind=kind, bank=bank, firefly=BalanceValue(), issues=[issue]
        )

    firefly = BalanceValue(
        amount=balance.amount, date=balance.as_of, currency=balance.currency_code
    )
    if balance.currency_code != currency:
        return BalanceComparison(
            kind=kind, bank=bank, firefly=firefly, issues=["currency_mismatch"]
        )

    difference = amount - balance.amount
    return BalanceComparison(
        kind=kind,
        bank=bank,
        firefly=firefly,
        issues=["amount_mismatch"] if difference else [],
        difference=difference,
    )


async def compare_alior_statement(
    client: FireflyClient,
    statement: AliorStatement,
    *,
    account_id: int | None,
) -> AliorReview:
    all_accounts = await client.fetch_accounts(account_type="all")
    accounts = {
        account.id: ReviewAccount(id=account.id, name=account.name)
        for account in all_accounts
        if account.type == "asset"
        and statement.account
        in {
            account_number(account.iban or ""),
            account_number(account.account_number or ""),
        }
    }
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
    comparison = await run_in_threadpool(
        compare_alior_operations,
        statement,
        live,
        account_id,
        {account.id: account for account in all_accounts},
        skipped_multipart=stats.multipart,
        skipped_invalid=stats.invalid,
    )
    balance_movement = None
    if opening.difference is not None and closing.difference is not None:
        bank_movement = statement.closing_balance - statement.opening_balance
        change_in_difference = closing.difference - opening.difference
        balance_movement = BalanceMovement(
            bank=bank_movement,
            firefly=bank_movement - change_in_difference,
            currency=statement.currency,
            difference=change_in_difference,
        )
    return AliorReview(
        accounts=options,
        account=accounts[account_id],
        balances=[opening, closing],
        balance_movement=balance_movement,
        comparison=comparison,
    )
