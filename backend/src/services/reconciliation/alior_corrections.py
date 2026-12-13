"""Apply one page of revalidated Alior corrections and verify Firefly's writes."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Literal

from ff_iii_luciferin.api import FireflyAPIError, FireflyClient, TransactionUpdate
from ff_iii_luciferin.domain.models import SimplifiedTx
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

from services.reconciliation.alior_matching import (
    MAX_MANUAL_PAIRS,
    AliorManualPair,
    AliorOperationResult,
    AliorTransactionProposals,
)
from services.reconciliation.alior_pairing import ManualPairContext
from services.reconciliation.alior_proposals import proposal_revision
from services.reconciliation.alior_transfers import transfer_candidate_revision
from services.statement_counterparties import assignment_restriction

CORRECTIONS_PAGE_SIZE = 50
CORRECTIONS_TIMEOUT_SECONDS = 180
ALIOR_WRITE_LOCK = "ff-iii-toolkit:alior-transfer-write"


class CorrectionSelection(BaseModel):
    transaction_id: int = Field(gt=0)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    enrich_blik: bool = False
    add_mcc: bool = False
    account_id: int | None = Field(default=None, gt=0)
    create_expense_account: bool = False
    confirm_pair: bool = False
    confirm_name: bool = False


class CorrectionBatch(BaseModel):
    account_id: int = Field(gt=0)
    selections: list[CorrectionSelection] = Field(
        min_length=1, max_length=CORRECTIONS_PAGE_SIZE
    )
    manual_pairs: list[AliorManualPair] = Field(
        default_factory=list, max_length=MAX_MANUAL_PAIRS
    )


class CorrectionOutcome(BaseModel):
    transaction_id: int
    status: Literal["applied", "rejected", "pending_verification", "not_processed"]
    detail: str | None = None
    updated_manual_pair: AliorManualPair | None = None


class CorrectionResult(BaseModel):
    outcomes: list[CorrectionOutcome]


class CorrectionsChanged(ValueError):
    """The displayed batch no longer matches eligible proposals."""


class WriteUnverified(RuntimeError):
    """A write may have succeeded but its result could not be verified."""


def validate_selection(
    selection: CorrectionSelection, proposal: AliorTransactionProposals
) -> None:
    if not any(
        (
            selection.enrich_blik,
            selection.add_mcc,
            selection.account_id,
            selection.create_expense_account,
        )
    ):
        raise CorrectionsChanged("No correction selected for the transaction.")
    if selection.enrich_blik and (not proposal.blik or proposal.blik.manual_reason):
        raise CorrectionsChanged("BLIK enrichment is no longer available.")
    if selection.add_mcc and (not proposal.mcc or proposal.mcc.conflicting_tags):
        raise CorrectionsChanged("The MCC tag proposal changed.")

    has_assignment = (
        selection.account_id is not None or selection.create_expense_account
    )
    account = proposal.counterparty
    if (
        (selection.enrich_blik or has_assignment)
        and proposal.requires_blik_pair_confirmation
        or has_assignment
        and account
        and account.requires_pair_confirmation
    ) and not selection.confirm_pair:
        raise CorrectionsChanged(
            "Confirm the BLIK pair before applying the correction."
        )
    if not has_assignment:
        return
    if not account or account.has_existing_assignment:
        raise CorrectionsChanged("The counterparty can no longer be assigned.")
    if account.requires_name_confirmation and not selection.confirm_name:
        raise CorrectionsChanged("Confirm the proposed account name.")
    if selection.create_expense_account:
        if (
            selection.account_id
            or not account.creation_group
            or not account.new_account_name
            or (account.manual_reason and not account.requires_name_confirmation)
        ):
            raise CorrectionsChanged("The expense account proposal changed.")
    elif (
        account.manual_reason
        and not account.allows_candidate_choice
        or selection.account_id
        not in {candidate.id for candidate in account.candidates}
    ):
        raise CorrectionsChanged("The selected account is no longer a valid candidate.")


async def expense_account(client: FireflyClient, redis: Redis, name: str) -> int:
    marker = f"ff-iii-toolkit:alior:expense:{hashlib.sha256(name.encode()).hexdigest()}"

    async def find() -> int | None:
        matches = [
            account
            for account in await client.fetch_accounts(account_type="expense")
            if account.type == "expense" and account.name == name
        ]
        if not matches:
            return None
        if len(matches) != 1 or matches[0].active is not True:
            raise CorrectionsChanged(
                "The expense account name is no longer unique and active."
            )
        return matches[0].id

    if existing := await find():
        await redis.delete(marker)
        return existing
    # Keep the marker across lost responses and process restarts. A retry can
    # reuse the account once Firefly lists it, but cannot submit another create.
    if not await redis.set(marker, "pending", nx=True):
        raise WriteUnverified(
            "The previous account creation is still unverified in Firefly."
        )
    try:
        created = await client.create_account(name=name, account_type="expense")
    except FireflyAPIError as exc:
        if exc.status_code in {400, 401, 403, 422}:
            await redis.delete(marker)
            if existing := await find():
                return existing
            raise CorrectionsChanged(
                "Firefly rejected the new expense account."
            ) from exc
    else:
        if (
            created.type == "expense"
            and created.active is True
            and created.name == name
        ):
            return created.id
    if existing := await find():
        await redis.delete(marker)
        return existing
    raise WriteUnverified("Could not verify the new expense account in Firefly.")


def transaction_update(
    tx: SimplifiedTx,
    selection: CorrectionSelection,
    proposal: AliorTransactionProposals,
    target_id: int | None,
) -> TransactionUpdate:
    update = TransactionUpdate()
    tags = list(tx.tags)
    if selection.enrich_blik and (blik := proposal.blik):
        update.description = blik.description
        if blik.notes_to_append:
            update.notes = (
                f"{tx.notes}\n{blik.notes_to_append}"
                if tx.notes
                else blik.notes_to_append
            )
        if blik.tag and blik.tag not in tags:
            tags.append(blik.tag)
    if selection.add_mcc and proposal.mcc and proposal.mcc.tag not in tags:
        tags.append(proposal.mcc.tag)
    if tags != tx.tags:
        update.tags = tags
    if target_id is not None:
        if tx.type.value == "withdrawal":
            update.destination_id = target_id
        else:
            update.source_id = target_id
    return update


def verified(
    before: SimplifiedTx, after: SimplifiedTx, update: TransactionUpdate
) -> bool:
    if (
        (update.description is not None and after.description != update.description)
        or (update.notes is not None and after.notes != update.notes)
        or (update.tags is not None and set(after.tags) != set(update.tags))
        or (
            update.destination_id is not None
            and (
                after.destination_account is None
                or after.destination_account.id != update.destination_id
                or after.destination_account.type.value != "expense"
            )
        )
        or (
            update.source_id is not None
            and (
                after.source_account is None
                or after.source_account.id != update.source_id
                or after.source_account.type.value != "revenue"
            )
        )
    ):
        return False
    restored = replace(
        after,
        description=before.description
        if update.description is not None
        else after.description,
        notes=before.notes if update.notes is not None else after.notes,
        tags=before.tags if update.tags is not None else after.tags,
        destination_account=before.destination_account
        if update.destination_id is not None
        else after.destination_account,
        source_account=before.source_account
        if update.source_id is not None
        else after.source_account,
    )
    return transfer_candidate_revision(restored) == transfer_candidate_revision(before)


async def apply_corrections(
    client: FireflyClient,
    redis: Redis,
    rows: list[AliorOperationResult],
    selections: list[CorrectionSelection],
    progress: Callable[[CorrectionResult], Awaitable[None]] | None = None,
    pairing_context: ManualPairContext | None = None,
) -> CorrectionResult:
    proposals = {row.proposals.transaction_id: row for row in rows if row.proposals}
    work: list[
        tuple[CorrectionSelection, AliorOperationResult, AliorTransactionProposals]
    ] = []
    if len({selection.transaction_id for selection in selections}) != len(selections):
        raise CorrectionsChanged("Select each transaction only once.")
    for selection in selections:
        row = proposals.get(selection.transaction_id)
        if (
            row is None
            or row.proposals is None
            or row.proposals.revision != selection.revision
        ):
            raise CorrectionsChanged(
                "The correction changed. Review the refreshed comparison."
            )
        validate_selection(selection, row.proposals)
        work.append((selection, row, row.proposals))

    outcomes = []
    resolved_accounts: dict[str, int] = {}
    deadline = asyncio.get_running_loop().time() + CORRECTIONS_TIMEOUT_SECONDS
    stopped = False
    for selection, row, proposal in work:
        tx_id = selection.transaction_id
        operation_index = row.manual_pair.operation_index if row.manual_pair else None
        if stopped or asyncio.get_running_loop().time() >= deadline:
            outcomes.append(
                CorrectionOutcome(transaction_id=tx_id, status="not_processed")
            )
            continue
        write_started = False
        try:
            async with asyncio.timeout_at(deadline):
                current = await client.get_transaction(tx_id)
                if (
                    proposal_revision(row.bank[0], proposal, current, operation_index)
                    != selection.revision
                ):
                    raise CorrectionsChanged("The Firefly transaction changed.")
                target = selection.account_id
                if target or selection.create_expense_account:
                    restriction = assignment_restriction(
                        current, row.bank[0].amount < 0
                    )
                    if restriction:
                        raise CorrectionsChanged(restriction)
                if selection.create_expense_account and proposal.counterparty:
                    group = proposal.counterparty.creation_group
                    name = proposal.counterparty.new_account_name
                    assert group and name
                    write_started = True
                    target = resolved_accounts.get(group)
                    if target is None:
                        target = await expense_account(client, redis, name)
                        resolved_accounts[group] = target
                    current = await client.get_transaction(tx_id)
                    if (
                        proposal_revision(
                            row.bank[0], proposal, current, operation_index
                        )
                        != selection.revision
                    ):
                        raise CorrectionsChanged("The Firefly transaction changed.")
                update = transaction_update(current, selection, proposal, target)
                write_started = True
                try:
                    await client.update_transaction(
                        tx_id, update, apply_rules=False, fire_webhooks=False
                    )
                except FireflyAPIError as exc:
                    if exc.status_code in {400, 422}:
                        raise CorrectionsChanged(
                            "Firefly rejected the transaction correction."
                        ) from exc
                    # Firefly may have committed the update before the response failed.
                after = await client.get_transaction(tx_id)
                if not verified(current, after, update):
                    raise WriteUnverified("Could not verify the correction in Firefly.")
            updated_pair = None
            if row.manual_pair and pairing_context:
                updated_pair = pairing_context.confirm(
                    row.manual_pair.model_copy(
                        update={"revision": transfer_candidate_revision(after)}
                    )
                )
            outcome = CorrectionOutcome(
                transaction_id=tx_id, status="applied", updated_manual_pair=updated_pair
            )
        except CorrectionsChanged as exc:
            outcome = CorrectionOutcome(
                transaction_id=tx_id, status="rejected", detail=str(exc)
            )
        except (FireflyAPIError, RedisError, TimeoutError, WriteUnverified) as exc:
            stopped = write_started
            outcome = CorrectionOutcome(
                transaction_id=tx_id,
                status="pending_verification" if write_started else "not_processed",
                detail=str(exc) if isinstance(exc, WriteUnverified) else None,
            )
        outcomes.append(outcome)
        if progress is not None:
            await progress(CorrectionResult(outcomes=outcomes))
    return CorrectionResult(outcomes=outcomes)
