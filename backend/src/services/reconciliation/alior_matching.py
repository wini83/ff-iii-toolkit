"""Read-only operation comparisons for validated Alior PDFs."""

from collections import defaultdict, deque
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from itertools import accumulate
from typing import Literal

from ff_iii_luciferin.domain.models import (
    SimplifiedAccount,
    SimplifiedAccountRef,
    SimplifiedTx,
    TxType,
)
from pydantic import BaseModel, Field

from services.reconciliation.alior_descriptions import (
    AliorDescriptionEvidence,
    has_matching_card_merchant,
    normalize_alior_description,
)
from services.reconciliation.alior_pdf import AliorOperation, AliorStatement
from services.reconciliation.matching import (
    UNKNOWN_ACCOUNTS,
    account_movement,
    account_number,
    normalize_title,
)

Evidence = Literal[
    "card_merchant",
    "blik_reference",
    "municipal_reference",
    "generic_blik",
    "counterparty_account",
    "counterparty_name",
    "transfer_reference",
    "unknown_counterparty",
    "exact_description",
    "insufficient_evidence",
]
Status = Literal[
    "confirmed",
    "balanced_group",
    "count_mismatch",
    "review",
    "missing",
    "extra",
    "zero",
]
Reason = (
    Evidence
    | Literal[
        "multiple_candidates",
        "date_difference",
        "no_candidate",
        "zero_amount",
        "manual_pair",
    ]
)
_STRONG = {
    "card_merchant",
    "blik_reference",
    "municipal_reference",
    "counterparty_account",
    "transfer_reference",
    "exact_description",
}
_PURCHASE = {"blik_online", "blik_generic"}
_TRANSFERS = {"p2p", "domestic_transfer"}
_BLIK_REFERENCED = _PURCHASE | {"blik_refund", "blik_cashback"}
_KNOWN_KINDS = _BLIK_REFERENCED | _TRANSFERS | {"card"}


class AliorFireflyOperation(BaseModel):
    id: int
    date: date
    description: str
    type: TxType
    counterparty_name: str | None = None
    counterparty_account_suffixes: list[str] = Field(default_factory=list)
    notes: str | None = None
    tags: list[str] = Field(default_factory=list)


class BookingDateDifference(BaseModel):
    bank: date
    firefly: date
    days: int


class AliorBlikProposal(BaseModel):
    evidence: str
    description: str | None = None
    notes_to_append: str | None = None
    tag: str | None = None
    manual_reason: str | None = None


class AliorAccountCandidate(BaseModel):
    id: int
    name: str


class AliorMccProposal(BaseModel):
    tag: str
    conflicting_tags: list[str] = Field(default_factory=list)


class AliorCounterpartyProposal(BaseModel):
    evidence: str
    has_existing_assignment: bool = False
    requires_pair_confirmation: bool = False
    requires_name_confirmation: bool = False
    allows_candidate_choice: bool = False
    preferred_account_id: int | None = None
    candidates: list[AliorAccountCandidate] = Field(default_factory=list)
    new_account_name: str | None = None
    creation_group: str | None = None
    manual_reason: str | None = None


class AliorTransactionProposals(BaseModel):
    transaction_id: int
    page: int
    revision: str = ""
    requires_blik_pair_confirmation: bool = False
    blik: AliorBlikProposal | None = None
    mcc: AliorMccProposal | None = None
    counterparty: AliorCounterpartyProposal | None = None


class AliorTransferAccount(BaseModel):
    id: int
    name: str
    number_suffix: str


class AliorTransferCandidate(BaseModel):
    id: int
    revision: str
    date: date
    description: str
    type: TxType
    source: str | None
    destination: str | None
    verified_transfer: bool
    marked_duplicate: bool
    reconciled: bool | None
    evidence: str


class AliorOwnTransfer(BaseModel):
    operation_key: str
    revision: str
    source: AliorTransferAccount
    destination: AliorTransferAccount
    candidates: list[AliorTransferCandidate]
    manual_reason: str | None = None


MAX_MANUAL_PAIRS = 2000


class AliorManualPair(BaseModel):
    operation_index: int = Field(ge=0)
    transaction_id: int = Field(gt=0)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    proof: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class AliorPairingOptions(BaseModel):
    operation_indices: list[int]
    revisions: dict[int, str] = Field(default_factory=dict)


class AliorOperationResult(BaseModel):
    bank: list[AliorOperation]
    firefly: list[AliorFireflyOperation]
    amount: Decimal
    currency: str
    status: Status
    reason: Reason
    date_differences: list[BookingDateDifference] = Field(default_factory=list)
    proposals: AliorTransactionProposals | None = None
    proposal_review: str | None = None
    own_transfer: AliorOwnTransfer | None = None
    pairing: AliorPairingOptions | None = None
    manual_pair: AliorManualPair | None = None


class AliorOperationsComparison(BaseModel):
    rows: list[AliorOperationResult]
    skipped_multipart: int
    skipped_invalid: int
    excluded_foreign_transfers: int


def _polish_account(value: str | None) -> str | None:
    normalized = account_number(value or "")
    return (
        normalized
        if len(normalized) == 26 and normalized.isascii() and normalized.isdecimal()
        else None
    )


def _counterparty_accounts(
    tx: SimplifiedTx, amount: Decimal, accounts_by_id: dict[int, SimplifiedAccount]
) -> tuple[SimplifiedAccountRef | None, SimplifiedAccount | None]:
    reference = tx.destination_account if amount < 0 else tx.source_account
    return reference, accounts_by_id.get(reference.id) if reference else None


def _counterparty_numbers(
    reference: SimplifiedAccountRef | None, account: SimplifiedAccount | None
) -> set[str]:
    return {
        number
        for value in (
            reference.iban if reference else None,
            account.iban if account else None,
            account.account_number if account else None,
        )
        if (number := _polish_account(value))
    }


def _matches_statement_title(statement_title: str, firefly_title: str) -> bool:
    """Accept extra word breaks inserted by PDF extraction."""
    statement_words = statement_title.split()
    firefly_words = firefly_title.split()
    if "".join(statement_words) != "".join(firefly_words):
        return False
    statement_boundaries = set(accumulate(map(len, statement_words)))
    return statement_boundaries.issuperset(accumulate(map(len, firefly_words)))


def has_matching_transfer_title(
    bank: AliorDescriptionEvidence, imported: AliorDescriptionEvidence, description: str
) -> bool:
    return (
        imported.kind == "other"
        and bank.operation_title is not None
        and _matches_statement_title(bank.operation_title, normalize_title(description))
    )


def _transfer_evidence(
    operation: AliorOperation,
    bank: AliorDescriptionEvidence,
    imported: AliorDescriptionEvidence,
    tx: SimplifiedTx,
    accounts_by_id: dict[int, SimplifiedAccount],
) -> Evidence | None:
    title_match = has_matching_transfer_title(bank, imported, tx.description)
    # A phone-transfer title identifies the operation independently of the
    # counterparty account, which may be a placeholder or a processing account.
    if bank.kind == "p2p" and title_match:
        return "exact_description"
    counterparty, account = _counterparty_accounts(tx, operation.amount, accounts_by_id)
    if any(
        normalize_title(candidate.name) in UNKNOWN_ACCOUNTS
        for candidate in (counterparty, account)
        if candidate is not None
    ):
        return "unknown_counterparty"
    numbers = _counterparty_numbers(counterparty, account)
    bank_account = _polish_account(operation.counterparty_account)
    reference_match = False
    if bank.transfer_reference and imported.transfer_reference:
        if bank.transfer_reference != imported.transfer_reference:
            return None
        reference_match = True
    if (
        bank_account
        and numbers
        and bank_account not in numbers
        and not (bank.kind == imported.kind == "p2p")
    ):
        return "insufficient_evidence" if title_match or reference_match else None
    if reference_match:
        return "transfer_reference"
    if bank_account in numbers:
        return "counterparty_account"
    if title_match:
        return "exact_description"
    names = {
        imported.counterparty_name,
        normalize_title(counterparty.name) if counterparty else None,
        normalize_title(account.name) if account else None,
    }
    if bank.counterparty_name and bank.counterparty_name in names:
        return "counterparty_name"
    return "insufficient_evidence"


def _evidence(
    operation: AliorOperation,
    bank: AliorDescriptionEvidence,
    tx: SimplifiedTx,
    firefly: AliorDescriptionEvidence,
    accounts_by_id: dict[int, SimplifiedAccount],
) -> Evidence | None:
    if (
        bank.kind != firefly.kind
        and bank.kind in _KNOWN_KINDS
        and firefly.kind in _KNOWN_KINDS
        and not {bank.kind, firefly.kind} <= _PURCHASE
    ):
        return None
    if bank.kind == "card":
        if has_matching_card_merchant(bank, firefly):
            return "card_merchant"
        if bank.card_merchant and firefly.card_merchant:
            return None
        return "insufficient_evidence"
    if bank.kind in _BLIK_REFERENCED:
        if (
            bank.payment_reference_kind
            and bank.payment_reference_kind == firefly.payment_reference_kind
        ):
            return (
                "blik_reference"
                if bank.payment_reference == firefly.payment_reference
                else None
            )
        return "generic_blik" if firefly.kind != "other" else "insufficient_evidence"
    if bank.kind in _TRANSFERS:
        return _transfer_evidence(operation, bank, firefly, tx, accounts_by_id)
    if bank.municipal_reference and firefly.municipal_reference:
        return (
            "municipal_reference"
            if bank.municipal_reference == firefly.municipal_reference
            else None
        )
    if firefly.kind == "other" and normalize_title(
        bank.operation_title or operation.description
    ) == normalize_title(firefly.operation_title or tx.description):
        return "exact_description"
    return "insufficient_evidence"


def _components(
    edges: dict[int, dict[int, Evidence]],
) -> Iterator[tuple[list[int], list[int]]]:
    """Yield connected candidates together so none can be assigned twice."""
    reverse: dict[int, list[int]] = defaultdict(list)
    for bank_id, candidates in edges.items():
        for firefly_id in candidates:
            reverse[firefly_id].append(bank_id)

    seen: set[int] = set()
    for start in edges:
        if start in seen:
            continue
        queue = deque([start])
        seen.add(start)
        bank_ids = []
        firefly_ids: set[int] = set()
        while queue:
            bank_id = queue.popleft()
            bank_ids.append(bank_id)
            for firefly_id in edges[bank_id]:
                if firefly_id in firefly_ids:
                    continue
                firefly_ids.add(firefly_id)
                for other in reverse[firefly_id]:
                    if other not in seen:
                        seen.add(other)
                        queue.append(other)
        yield sorted(bank_ids), sorted(firefly_ids)


def _has_full_assignment(edges: dict[int, dict[int, Evidence]]) -> bool:
    """Check that the remaining entries can each use a distinct candidate."""
    assigned: dict[int, int] = {}
    owners: dict[int, int] = {}
    for start in sorted(edges, key=lambda bank_id: len(edges[bank_id])):
        queue = deque([start])
        reached_from: dict[int, int] = {}
        free = None
        while queue and free is None:
            bank_id = queue.popleft()
            for tx_id in edges[bank_id]:
                if tx_id in reached_from:
                    continue
                reached_from[tx_id] = bank_id
                if (owner := owners.get(tx_id)) is None:
                    free = tx_id
                    break
                queue.append(owner)
        if free is None:
            return False
        # Move existing assignments along the path to free a slot for start.
        while free is not None:
            bank_id = reached_from[free]
            previous = assigned.get(bank_id)
            assigned[bank_id] = free
            owners[free] = bank_id
            free = previous
    return True


def _booking_components(
    edges: dict[int, dict[int, Evidence]],
) -> Iterator[tuple[list[int], list[int], dict[int, dict[int, Evidence]]]]:
    for bank_ids, firefly_ids in _components(edges):
        strong = {
            bank_id: {
                tx_id: reason
                for tx_id, reason in edges[bank_id].items()
                if reason in _STRONG
            }
            for bank_id in bank_ids
        }
        strong_targets = {
            tx_id for candidates in strong.values() for tx_id in candidates
        }
        if len(bank_ids) == len(firefly_ids) == len(strong_targets) and all(
            len(candidates) == 1 for candidates in strong.values()
        ):
            for bank_id, candidates in strong.items():
                yield [bank_id], list(candidates), strong
            continue

        # A strong entry with just one compatible candidate must use that
        # candidate in any assignment that covers the entire group.
        forced = {
            bank_id: candidates
            for bank_id, candidates in strong.items()
            if candidates and len(edges[bank_id]) == 1
        }
        reserved = {tx_id for candidates in forced.values() for tx_id in candidates}
        if (
            not forced
            or len(bank_ids) != len(firefly_ids)
            or len(reserved) != len(forced)
        ):
            yield bank_ids, firefly_ids, edges
            continue
        remaining = {
            bank_id: {
                tx_id: reason
                for tx_id, reason in edges[bank_id].items()
                if tx_id not in reserved
            }
            for bank_id in bank_ids
            if bank_id not in forced
        }
        if not _has_full_assignment(remaining):
            yield bank_ids, firefly_ids, edges
            continue
        for bank_id, candidates in forced.items():
            yield [bank_id], list(candidates), forced
        for remaining_bank, remaining_firefly in _components(remaining):
            yield remaining_bank, remaining_firefly, remaining


def _classify(
    bank_ids: list[int], firefly_ids: list[int], edges: dict[int, dict[int, Evidence]]
) -> tuple[Status, Reason]:
    evidence = {reason for bank_id in bank_ids for reason in edges[bank_id].values()}
    if len(bank_ids) == len(firefly_ids) == 1:
        reason = next(iter(evidence))
        if reason == "generic_blik":
            return "balanced_group", reason
        return ("confirmed" if reason in _STRONG else "review"), reason
    if all(len(edges[i]) == len(firefly_ids) for i in bank_ids):
        if len(evidence) == 1 and (evidence <= _STRONG or evidence == {"generic_blik"}):
            return (
                "balanced_group"
                if len(bank_ids) == len(firefly_ids)
                else "count_mismatch"
            ), next(iter(evidence))
        if len(bank_ids) != len(firefly_ids) and evidence <= _STRONG:
            return "count_mismatch", "multiple_candidates"
    return "review", "multiple_candidates"


def compare_alior_operations(
    statement: AliorStatement,
    transactions: list[SimplifiedTx],
    account_id: int,
    accounts_by_id: dict[int, SimplifiedAccount],
    *,
    skipped_multipart: int,
    skipped_invalid: int,
    confirmed_pairs: list[AliorManualPair] | None = None,
) -> AliorOperationsComparison:
    indexed: dict[tuple[date, str, Decimal], list[SimplifiedTx]] = defaultdict(list)
    live: dict[int, tuple[SimplifiedTx, Decimal]] = {}
    excluded = 0
    for tx in transactions:
        movement = account_movement(tx, account_id)
        if movement is not None:
            indexed[tx.date, tx.currency.code, movement].append(tx)
            live[tx.id] = (tx, movement)
        elif (
            statement.date_from <= tx.date <= statement.date_to
            and tx.fx
            and tx.type.value == "transfer"
            and tx.destination_account
            and tx.destination_account.id == account_id
        ):
            excluded += 1

    operations = statement.operations
    bank_evidence = [normalize_alior_description(op.description) for op in operations]
    firefly_evidence = {
        tx_id: normalize_alior_description(tx.description)
        for tx_id, (tx, _) in live.items()
    }
    rows: list[AliorOperationResult] = []
    used_bank: set[int] = set()
    used_firefly: set[int] = set()
    remaining_of_paired_group: set[int] = set()

    # Prefer strong evidence on the booking day, then on alternate dates.
    # Weak same-day candidates must not hide a better candidate on another day.
    for phase in ("booking", "alternate", "remaining"):
        shifted = phase == "alternate"
        edges: dict[int, dict[int, Evidence]] = {}
        for index, operation in enumerate(operations):
            if index in used_bank or not operation.amount:
                continue
            candidates = {}
            booking_day = operation.booking_date
            days = {booking_day}
            if shifted:
                ordinal = booking_day.toordinal()
                days = {
                    date.fromordinal(day)
                    for day in (ordinal - 1, ordinal + 1)
                    if 1 <= day <= date.max.toordinal()
                }
                if operation.operation_date and operation.operation_date != booking_day:
                    days.add(operation.operation_date)
            for day in days:
                key = (day, statement.currency, operation.amount)
                for tx in indexed.get(key, ()):
                    if tx.id in used_firefly:
                        continue
                    reason = _evidence(
                        operation,
                        bank_evidence[index],
                        tx,
                        firefly_evidence[tx.id],
                        accounts_by_id,
                    )
                    if reason is not None and (not shifted or reason in _STRONG):
                        candidates[tx.id] = reason
            if candidates:
                edges[index] = candidates

        if phase == "booking" and confirmed_pairs:
            restored = [
                pair
                for pair in confirmed_pairs
                if pair.transaction_id in edges.get(pair.operation_index, {})
            ]
            restored_indices = {pair.operation_index for pair in restored}
            for bank_ids, _ in _components(edges):
                if restored_indices.intersection(bank_ids):
                    remaining_of_paired_group.update(bank_ids)
            for pair in restored:
                bank = operations[pair.operation_index]
                rows.append(
                    AliorOperationResult(
                        bank=[bank],
                        firefly=[
                            _firefly_operation(
                                *live[pair.transaction_id], accounts_by_id
                            )
                        ],
                        amount=bank.amount,
                        currency=statement.currency,
                        status="confirmed",
                        reason="manual_pair",
                        manual_pair=pair,
                    )
                )
                used_bank.add(pair.operation_index)
                used_firefly.add(pair.transaction_id)
            if restored:
                edges = {
                    idx: remaining
                    for idx, candidates in edges.items()
                    if idx not in used_bank
                    and (
                        remaining := {
                            tx_id: reason
                            for tx_id, reason in candidates.items()
                            if tx_id not in used_firefly
                        }
                    )
                }

        components = (
            _booking_components(edges)
            if phase == "booking"
            else (
                (bank_ids, firefly_ids, edges)
                for bank_ids, firefly_ids in _components(edges)
            )
        )
        for bank_ids, firefly_ids, component_edges in components:
            if phase == "booking" and not any(
                evidence in _STRONG
                for index in bank_ids
                for evidence in component_edges[index].values()
            ):
                continue
            bank = [operations[index] for index in bank_ids]
            date_pairs = (
                sorted(
                    {
                        (operations[index].booking_date, live[tx_id][0].date)
                        for index in bank_ids
                        for tx_id in component_edges[index]
                    }
                )
                if shifted
                else []
            )
            status, reason = (
                ("review", "date_difference")
                if shifted
                else _classify(bank_ids, firefly_ids, component_edges)
            )
            from_paired_group = bank_ids[0] in remaining_of_paired_group
            if from_paired_group and status == "confirmed":
                # Resolving one entry does not confirm the user's remaining choices.
                status = "balanced_group"
            rows.append(
                AliorOperationResult(
                    bank=bank,
                    firefly=[
                        _firefly_operation(*live[tx_id], accounts_by_id)
                        for tx_id in firefly_ids
                    ],
                    amount=bank[0].amount,
                    currency=statement.currency,
                    status=status,
                    reason=reason,
                    pairing=AliorPairingOptions(operation_indices=bank_ids)
                    if status == "balanced_group"
                    and (len(bank_ids) > 1 or from_paired_group)
                    else None,
                    date_differences=[
                        BookingDateDifference(
                            bank=day, firefly=other, days=(other - day).days
                        )
                        for day, other in date_pairs
                    ],
                )
            )
            used_bank.update(bank_ids)
            used_firefly.update(firefly_ids)

    for index, operation in enumerate(operations):
        if index not in used_bank:
            rows.append(
                AliorOperationResult(
                    bank=[operation],
                    firefly=[],
                    amount=operation.amount,
                    currency=statement.currency,
                    status="missing" if operation.amount else "zero",
                    reason="no_candidate" if operation.amount else "zero_amount",
                )
            )
    for tx_id, (tx, amount) in live.items():
        if (
            tx_id not in used_firefly
            and statement.date_from <= tx.date <= statement.date_to
        ):
            rows.append(
                AliorOperationResult(
                    bank=[],
                    firefly=[_firefly_operation(tx, amount, accounts_by_id)],
                    amount=amount,
                    currency=tx.currency.code,
                    status="extra",
                    reason="no_candidate",
                )
            )
    rows.sort(
        key=lambda row: row.bank[0].booking_date if row.bank else row.firefly[0].date
    )
    return AliorOperationsComparison(
        rows=rows,
        skipped_multipart=skipped_multipart,
        skipped_invalid=skipped_invalid,
        excluded_foreign_transfers=excluded,
    )


def _firefly_operation(
    tx: SimplifiedTx, amount: Decimal, accounts_by_id: dict[int, SimplifiedAccount]
) -> AliorFireflyOperation:
    reference, account = _counterparty_accounts(tx, amount, accounts_by_id)
    name = (reference.name.strip() if reference else "") or (
        account.name.strip() if account else ""
    )
    return AliorFireflyOperation(
        id=tx.id,
        date=tx.date,
        description=tx.description,
        type=tx.type,
        counterparty_name=name or None,
        counterparty_account_suffixes=sorted(
            {number[-4:] for number in _counterparty_numbers(reference, account)}
        ),
        notes=(tx.notes or "").strip() or None,
        tags=tx.tags,
    )
