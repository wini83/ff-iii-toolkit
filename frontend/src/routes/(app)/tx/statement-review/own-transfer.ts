import type { OwnTransfer } from '#lib/api/alior-review.js';

export function canKeepTransfer(candidate: OwnTransfer['candidates'][number]) {
  return (
    !candidate.marked_duplicate && (candidate.verified_transfer || candidate.reconciled === false)
  );
}

export function hasTransferAction(plan: OwnTransfer, confirmedKeep?: number) {
  if (plan.manual_reason || plan.candidates.some((candidate) => candidate.marked_duplicate)) {
    return false;
  }
  return plan.candidates.some(
    (candidate) =>
      canKeepTransfer(candidate) &&
      (!candidate.verified_transfer ||
        candidate.id !== confirmedKeep ||
        (plan.candidates.length === 2 &&
          plan.candidates.some((other) => other.id !== candidate.id && other.reconciled === false)))
  );
}
