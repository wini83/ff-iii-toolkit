"""Rebuild user-confirmed pairs from the current comparison."""

from ff_iii_luciferin.domain.models import SimplifiedTx

from services.domain.transaction import TxTag
from services.reconciliation.alior_matching import (
    AliorManualPair,
    AliorOperationResult,
    AliorPairingOptions,
)
from services.reconciliation.alior_transfers import transfer_candidate_revision


class ManualPairsChanged(ValueError):
    """The selected pairs conflict or no longer match the comparison."""


def apply_manual_pairs(
    rows: list[AliorOperationResult],
    transactions: list[SimplifiedTx],
    pairs: list[AliorManualPair],
    *,
    require_current: bool = False,
) -> tuple[list[AliorOperationResult], int]:
    by_operation = {pair.operation_index: pair for pair in pairs}
    if len(by_operation) != len(pairs) or len({p.transaction_id for p in pairs}) != len(
        pairs
    ):
        raise ManualPairsChanged("An Alior or Firefly entry can only be paired once.")

    txs = {tx.id: tx for tx in transactions}
    result: list[AliorOperationResult] = []
    accepted = 0
    for row in rows:
        if row.pairing is None:
            result.append(row)
            continue

        candidates = {entry.id: entry for entry in row.firefly}
        revisions = {
            tx.id: transfer_candidate_revision(tx)
            for tx_id in candidates
            if (tx := txs[tx_id]).type.value != "transfer"
            and tx.transaction_journal_id is not None
            and TxTag.duplicate_delete not in tx.tags
        }
        remaining_bank = []
        remaining_indices = []
        for index, bank in zip(row.pairing.operation_indices, row.bank, strict=True):
            pair = by_operation.get(index)
            if pair is None or revisions.get(pair.transaction_id) != pair.revision:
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
                    manual_pair=pair,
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
