"""Rebuild user-confirmed pairs from the current comparison."""

import hmac
from dataclasses import dataclass
from uuid import UUID

from ff_iii_luciferin.domain.models import SimplifiedTx

from services.domain.transaction import TxTag
from services.reconciliation.alior_matching import (
    AliorManualPair,
    AliorOperationResult,
    AliorPairingOptions,
)
from services.reconciliation.alior_transfers import transfer_candidate_revision
from settings import settings


class ManualPairsChanged(ValueError):
    """The selected pairs conflict or no longer match the comparison."""


@dataclass(frozen=True)
class ManualPairContext:
    preview_id: UUID
    account_id: int

    def _proof(self, pair: AliorManualPair) -> str:
        message = (
            f"alior-manual-pair:{self.preview_id}:{self.account_id}:"
            f"{pair.operation_index}:{pair.transaction_id}:{pair.revision}"
        )
        return hmac.digest(
            settings.SECRET_KEY.encode(), message.encode(), "sha256"
        ).hex()

    def confirm(self, pair: AliorManualPair) -> AliorManualPair:
        return pair.model_copy(update={"proof": self._proof(pair)})

    def verifies(self, pair: AliorManualPair) -> bool:
        return pair.proof is not None and hmac.compare_digest(
            pair.proof, self._proof(pair)
        )


def _eligible(tx: SimplifiedTx) -> bool:
    return (
        tx.type.value != "transfer"
        and tx.transaction_journal_id is not None
        and TxTag.duplicate_delete not in tx.tags
    )


def current_confirmed_pairs(
    pairs: list[AliorManualPair],
    transactions: list[SimplifiedTx],
    context: ManualPairContext | None,
) -> list[AliorManualPair]:
    if len({p.operation_index for p in pairs}) != len(pairs) or len(
        {p.transaction_id for p in pairs}
    ) != len(pairs):
        raise ManualPairsChanged("An Alior or Firefly entry can only be paired once.")
    if not pairs or context is None:
        return []
    txs = {tx.id: tx for tx in transactions}
    return [
        pair
        for pair in pairs
        if context.verifies(pair)
        and (tx := txs.get(pair.transaction_id)) is not None
        and _eligible(tx)
        and transfer_candidate_revision(tx) == pair.revision
    ]


def apply_manual_pairs(
    rows: list[AliorOperationResult],
    transactions: list[SimplifiedTx],
    pairs: list[AliorManualPair],
    *,
    context: ManualPairContext | None = None,
    require_current: bool = False,
) -> tuple[list[AliorOperationResult], int]:
    by_operation = {pair.operation_index: pair for pair in pairs if pair.proof is None}

    txs = {tx.id: tx for tx in transactions}
    result: list[AliorOperationResult] = []
    accepted = sum(row.manual_pair is not None for row in rows)
    for row in rows:
        if row.pairing is None:
            result.append(row)
            continue

        candidates = {entry.id: entry for entry in row.firefly}
        revisions = {
            tx.id: transfer_candidate_revision(tx)
            for tx_id in candidates
            if _eligible(tx := txs[tx_id])
        }
        remaining_bank = []
        remaining_indices = []
        for index, bank in zip(row.pairing.operation_indices, row.bank, strict=True):
            pair = by_operation.get(index)
            if (
                pair is None
                or context is None
                or revisions.get(pair.transaction_id) != pair.revision
            ):
                remaining_bank.append(bank)
                remaining_indices.append(index)
                continue
            firefly = candidates.pop(pair.transaction_id)
            del revisions[pair.transaction_id]
            result.append(
                AliorOperationResult(
                    bank=[bank],
                    firefly=[firefly],
                    amount=row.amount,
                    currency=row.currency,
                    status="confirmed",
                    reason="manual_pair",
                    manual_pair=context.confirm(pair),
                )
            )
            accepted += 1
        if remaining_bank:
            result.append(
                row.model_copy(
                    update={
                        "bank": remaining_bank,
                        "firefly": list(candidates.values()),
                        "pairing": AliorPairingOptions(
                            operation_indices=remaining_indices, revisions=revisions
                        ),
                    }
                )
            )

    dropped = len(pairs) - accepted
    if dropped and require_current:
        raise ManualPairsChanged(
            "A manual pair changed. Review the refreshed comparison."
        )
    return result, dropped
