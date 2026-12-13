"""Plan and verify repairs of transfers between existing asset accounts."""

import hashlib
import json
from collections import Counter, defaultdict
from contextlib import suppress
from dataclasses import replace
from datetime import date
from decimal import Decimal

from ff_iii_luciferin.api import FireflyAPIError, FireflyClient, TransactionUpdate
from ff_iii_luciferin.domain.models import (
    AccountType,
    SimplifiedAccount,
    SimplifiedAccountRef,
    SimplifiedTx,
    TxType,
)
from ff_iii_luciferin.services.transactions import build_add_tag_payload

from services.domain.transaction import TxTag
from services.reconciliation.alior_descriptions import (
    AliorDescriptionEvidence,
    normalize_alior_description,
)
from services.reconciliation.alior_matching import (
    AliorOperationResult,
    AliorOwnTransfer,
    AliorTransferAccount,
    AliorTransferCandidate,
    has_matching_transfer_title,
)
from services.reconciliation.alior_pdf import AliorOperation, AliorStatement
from services.reconciliation.matching import (
    UNKNOWN_ACCOUNTS,
    account_movement,
    account_number,
    fingerprint,
    normalize_title,
)

_UNVERIFIED_LEG = (
    "Same amount on one of the accounts, with incomplete transfer evidence."
)


def _digest(*data: object) -> str:
    return hashlib.sha256(json.dumps(data, default=str).encode()).hexdigest()


def transfer_candidate_revision(tx: SimplifiedTx) -> str:
    return _digest(fingerprint(tx), tx.reconciled, tx.notes)


def _account_id(account: SimplifiedAccountRef | None) -> int | None:
    return account.id if account else None


def _is_transfer(tx: SimplifiedTx, source_id: int, destination_id: int) -> bool:
    return (
        tx.type == TxType.TRANSFER
        and tx.source_account is not None
        and tx.source_account.type == AccountType.ASSET
        and tx.source_account.id == source_id
        and tx.destination_account is not None
        and tx.destination_account.type == AccountType.ASSET
        and tx.destination_account.id == destination_id
    )


def _transfer_evidence(
    bank: AliorDescriptionEvidence,
    imported: AliorDescriptionEvidence,
    tx: SimplifiedTx,
    source_id: int,
    destination_id: int,
    source_number: str,
    destination_number: str,
) -> str | None:
    comparable_references = bool(
        bank.transfer_reference and imported.transfer_reference
    )
    if comparable_references and bank.transfer_reference != imported.transfer_reference:
        return None
    if _is_transfer(tx, source_id, destination_id):
        if imported.kind not in {"other", "domestic_transfer"}:
            return _UNVERIFIED_LEG
        if (
            not comparable_references
            and bank.operation_title
            and imported.kind == "other"
            and not has_matching_transfer_title(bank, imported, tx.description)
        ):
            return _UNVERIFIED_LEG
        return "Transfer between the two matching asset accounts."
    if tx.type == TxType.WITHDRAWAL and _account_id(tx.source_account) == source_id:
        other, number = tx.destination_account, destination_number
        expected = "expense"
    elif (
        tx.type == TxType.DEPOSIT
        and _account_id(tx.destination_account) == destination_id
    ):
        other, number = tx.source_account, source_number
        expected = "revenue"
    else:
        return None
    if other is None or other.type.value != expected:
        return None
    known_number = account_number(other.iban or "")
    if normalize_title(other.name) in UNKNOWN_ACCOUNTS:
        known_number = ""
    if known_number and known_number != number:
        return None
    if comparable_references:
        return "Same transfer reference."
    if has_matching_transfer_title(bank, imported, tx.description):
        return "Same transfer title."
    if known_number == number:
        return "Same counterparty account number."
    if normalize_title(tx.description).startswith(
        ("przelew ", "spłata ", "transfer ", "topup ")
    ):
        return _UNVERIFIED_LEG
    return None


def _candidate(
    tx: SimplifiedTx, evidence: str, source_id: int, destination_id: int
) -> AliorTransferCandidate:
    return AliorTransferCandidate(
        id=tx.id,
        revision=transfer_candidate_revision(tx),
        date=tx.date,
        description=tx.description,
        type=tx.type,
        source=tx.source_account.name if tx.source_account else None,
        destination=tx.destination_account.name if tx.destination_account else None,
        verified_transfer=_is_transfer(tx, source_id, destination_id),
        marked_duplicate=TxTag.duplicate_delete in tx.tags,
        reconciled=tx.reconciled,
        evidence=evidence,
    )


def _accounts_by_number(
    accounts: list[SimplifiedAccount],
) -> dict[str, list[SimplifiedAccount]]:
    by_number: dict[str, list[SimplifiedAccount]] = defaultdict(list)
    for account in accounts:
        if account.type == "asset":
            for number in {
                account_number(account.iban or ""),
                account_number(account.account_number or ""),
            } - {""}:
                by_number[number].append(account)
    return by_number


def _booking_key(bank: AliorOperation) -> tuple[date, Decimal, str]:
    return (
        bank.booking_date,
        bank.amount,
        account_number(bank.counterparty_account or ""),
    )


def add_own_transfers(
    rows: list[AliorOperationResult],
    statement: AliorStatement,
    transactions: list[SimplifiedTx],
    accounts: list[SimplifiedAccount],
    account_id: int,
) -> None:
    selected = next(account for account in accounts if account.id == account_id)
    own_number = account_number(statement.account)
    by_number = _accounts_by_number(accounts)
    bank_counts = Counter(_booking_key(bank) for bank in statement.operations)
    by_amount: dict[Decimal, list[SimplifiedTx]] = defaultdict(list)
    imported = {}
    for tx in transactions:
        by_amount[tx.amount.copy_abs()].append(tx)
        imported[tx.id] = normalize_alior_description(tx.description)
    plans: list[AliorOwnTransfer] = []
    for row in rows:
        if row.pairing is not None or row.manual_pair is not None:
            continue
        if len(row.bank) != 1 or not row.bank[0].amount:
            continue
        bank = row.bank[0]
        evidence = normalize_alior_description(bank.description)
        if evidence.kind != "domestic_transfer":
            continue
        peer_number = account_number(bank.counterparty_account or "")
        peers = by_number.get(peer_number, [])
        if not peers or peer_number == own_number:
            continue
        if len(peers) != 1 or peers[0].id == account_id:
            row.proposal_review = (
                "Review the accounts that share the statement counterparty number."
            )
            continue
        other = peers[0]
        source = AliorTransferAccount(
            id=selected.id, name=selected.name, number_suffix=own_number[-4:]
        )
        destination = AliorTransferAccount(
            id=other.id, name=other.name, number_suffix=peer_number[-4:]
        )
        source_number, destination_number = own_number, peer_number
        if bank.amount > 0:
            source, destination = destination, source
            source_number, destination_number = destination_number, source_number
        matching = {}
        for tx in by_amount.get(bank.amount.copy_abs(), []):
            if (
                abs((tx.date - bank.booking_date).days) > 1
                and tx.date != bank.operation_date
                and (
                    not evidence.transfer_reference
                    or imported[tx.id].transfer_reference != evidence.transfer_reference
                )
            ):
                continue
            reason = _transfer_evidence(
                evidence,
                imported[tx.id],
                tx,
                source.id,
                destination.id,
                source_number,
                destination_number,
            )
            if reason:
                matching[tx.id] = (tx, reason)
        description = normalize_title(bank.description)
        identifies_own_transfer = description.startswith("przelew własny ") or (
            description.startswith("zlecenie stałe ")
            and evidence.operation_title == "przelew własny"
        )
        if len(matching) == 1 and identifies_own_transfer:
            tx, reason = next(iter(matching.values()))
            counterparty = (
                tx.destination_account if bank.amount < 0 else tx.source_account
            )
            if (
                reason == _UNVERIFIED_LEG
                and normalize_title(tx.description) == "przelew własny"
                and counterparty is not None
                and normalize_title(counterparty.name) in UNKNOWN_ACCOUNTS
            ):
                matching[tx.id] = (
                    tx,
                    "The statement identifies both own accounts. Confirm the matching "
                    "Firefly entry by booking date, amount and direction.",
                )
        candidates = [
            _candidate(tx, reason, source.id, destination.id)
            for tx, reason in sorted(matching.values(), key=lambda item: item[0].id)
        ]
        manual_reason = None
        if selected.active is not True or other.active is not True:
            manual_reason = "Both asset accounts must be active."
        elif bank_counts[_booking_key(bank)] > 1 or len(candidates) > 2:
            manual_reason = "Several operations could represent this transfer."
        elif not candidates or not any(
            account_movement(tx, account_id) == bank.amount
            for tx, _ in matching.values()
        ):
            manual_reason = "Could not verify an entry on the statement account."
        elif any(tx.date != bank.booking_date for tx, _ in matching.values()):
            manual_reason = "The booking dates differ."
        elif any(
            tx.fx is not None or tx.currency.code != statement.currency
            for tx, _ in matching.values()
        ):
            manual_reason = "Review transfers involving a currency conversion manually."
        elif any(
            tx.transaction_journal_id is None or tx.reconciled is None
            for tx, _ in matching.values()
        ):
            manual_reason = (
                "Firefly did not provide the journal ID or reconciliation state."
            )
        elif any(
            candidate.reconciled and not candidate.verified_transfer
            for candidate in candidates
        ):
            manual_reason = "A candidate has already been reconciled."
        elif any(entry.id not in matching for entry in row.firefly):
            manual_reason = "Another entry may match this operation."
        elif any(reason == _UNVERIFIED_LEG for _, reason in matching.values()):
            manual_reason = "Another entry needs independent evidence before choosing this transfer."
        if (
            manual_reason is None
            and len(candidates) == 1
            and candidates[0].verified_transfer
            and not candidates[0].marked_duplicate
        ):
            continue
        operation_key = _digest(
            statement.account,
            bank.booking_date,
            bank.amount,
            bank.running_balance,
            bank.description,
        )
        revision = _digest(
            operation_key,
            source.id,
            destination.id,
            [candidate.revision for candidate in candidates],
        )
        plan = AliorOwnTransfer(
            operation_key=operation_key,
            revision=revision,
            source=source,
            destination=destination,
            candidates=candidates,
            manual_reason=manual_reason,
        )
        row.own_transfer = plan
        plans.append(plan)

    uses = Counter(candidate.id for plan in plans for candidate in plan.candidates)
    for plan in plans:
        if any(uses[candidate.id] > 1 for candidate in plan.candidates):
            plan.manual_reason = (
                "A Firefly transaction also matches another statement operation."
            )


class OwnTransferChanged(ValueError):
    """The proposed action no longer matches the current Firefly data."""


class OwnTransferUnverified(RuntimeError):
    """A Firefly write could not be verified."""


async def apply_own_transfer(
    client: FireflyClient,
    plan: AliorOwnTransfer,
    keep: SimplifiedTx,
    *,
    duplicate: SimplifiedTx | None = None,
) -> None:
    if TxTag.duplicate_delete in keep.tags:
        raise OwnTransferChanged("The selected entry is already marked for deletion.")
    source, destination = plan.source.id, plan.destination.id
    already_transfer = _is_transfer(keep, source, destination)
    if duplicate is None:
        if already_transfer:
            return
        if keep.reconciled is not False:
            raise OwnTransferChanged("The selected entry cannot be converted.")
        changed = keep
        update = TransactionUpdate(
            type=TxType.TRANSFER, source_id=source, destination_id=destination
        )
    else:
        if not already_transfer:
            raise OwnTransferChanged(
                "Verify the transfer before marking the other entry."
            )
        if duplicate.id == keep.id or duplicate.reconciled is not False:
            raise OwnTransferChanged("The other entry cannot be marked.")
        if TxTag.duplicate_delete in duplicate.tags:
            return
        changed = duplicate
        update = TransactionUpdate(
            tags=build_add_tag_payload(duplicate, TxTag.duplicate_delete)
        )
    with suppress(FireflyAPIError):
        await client.update_transaction(
            changed.id, update, apply_rules=False, fire_webhooks=False
        )
    try:
        current = await client.get_transaction(changed.id)
    except FireflyAPIError as exc:
        raise OwnTransferUnverified(
            "The Firefly result is unknown. Refresh the comparison before trying again."
        ) from exc
    if duplicate is None:
        restored = replace(
            current,
            type=keep.type,
            source_account=keep.source_account,
            destination_account=keep.destination_account,
        )
        verified = _is_transfer(
            current, source, destination
        ) and transfer_candidate_revision(restored) == transfer_candidate_revision(keep)
    else:
        restored = replace(current, tags=duplicate.tags)
        verified = (
            TxTag.duplicate_delete in current.tags
            and set(duplicate.tags) <= set(current.tags)
            and transfer_candidate_revision(restored)
            == transfer_candidate_revision(duplicate)
        )
    if not verified:
        raise OwnTransferUnverified(
            "The Firefly result is unknown. Refresh the comparison before trying again."
        )
