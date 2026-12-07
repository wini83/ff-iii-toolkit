<script lang="ts">
  import type { OwnTransfer } from '#lib/api/alior-review.js';

  let {
    plan,
    amount,
    currency,
    page,
    busy,
    confirmedKeep,
    transactionHref,
    repair
  }: {
    plan: OwnTransfer;
    amount: string;
    currency: string;
    page: number;
    busy: boolean;
    confirmedKeep?: number;
    transactionHref: (id: number) => string | undefined;
    repair: (keepId: number, duplicateId?: number) => void;
  } = $props();

  let choice = $state<number | null | undefined>();
  const keepable = $derived(
    plan.candidates.filter(
      (candidate) =>
        !candidate.marked_duplicate &&
        (candidate.verified_transfer || candidate.reconciled === false)
    )
  );
  const keepId = $derived(
    choice === undefined
      ? (confirmedKeep ?? (keepable.length === 1 ? keepable[0].id : undefined))
      : choice
  );
  const kept = $derived(keepable.find((candidate) => candidate.id === keepId));
  const other = $derived(
    plan.candidates.length === 2
      ? plan.candidates.find((candidate) => candidate.id !== keepId)
      : undefined
  );
  const marked = $derived(plan.candidates.some((candidate) => candidate.marked_duplicate));
</script>

<section class="border-base-300 space-y-3 border-t pt-3" aria-label="Own-account transfer">
  <h5 class="font-semibold">Own-account transfer</h5>
  <p class="text-sm wrap-anywhere">
    {plan.source.name} (•••• {plan.source.number_suffix}) →
    {plan.destination.name} (•••• {plan.destination.number_suffix}) · {amount}
    {currency} · PDF page {page}
  </p>
  {#each plan.candidates as candidate (candidate.id)}
    {@const href = transactionHref(candidate.id)}
    <div class="bg-base-200 rounded-box space-y-1 p-3 text-sm">
      <p class="wrap-anywhere">
        {#if href}<a class="link" {href} target="_blank" rel="external noopener noreferrer">
            #{candidate.id}
          </a>
        {:else}#{candidate.id}{/if}
        · {candidate.type} · {candidate.date} · {candidate.description}
      </p>
      <p class="wrap-anywhere">
        {candidate.source ?? 'Unknown'} → {candidate.destination ?? 'Unknown'}
      </p>
      <p>{candidate.evidence}</p>
      {#if candidate.marked_duplicate}
        <p>Tagged <code>do-usuniecia</code>. This entry still affects the balance.</p>
      {/if}
    </div>
  {/each}
  {#if plan.manual_reason}
    <p class="text-sm">{plan.manual_reason}</p>
  {:else if !marked}
    {#if plan.candidates.length === 2}
      <label class="flex flex-col items-start gap-1 text-sm">
        Firefly entry to keep
        <select
          class="select select-sm max-w-full"
          value={keepId ?? ''}
          disabled={busy}
          onchange={(event) => {
            choice = Number(event.currentTarget.value) || null;
          }}
        >
          <option value="">Select an entry</option>
          {#each keepable as candidate (candidate.id)}
            <option value={candidate.id}>#{candidate.id} {candidate.description}</option>
          {/each}
        </select>
      </label>
    {/if}
    {#if kept && !(kept.verified_transfer && confirmedKeep === kept.id)}
      <button
        class="btn btn-primary btn-sm"
        type="button"
        disabled={busy}
        onclick={() => repair(kept.id)}
      >
        {kept.verified_transfer ? 'Confirm existing transfer' : 'Convert to transfer'}
      </button>
    {:else if kept && other}
      {#if other.reconciled === false}
        <p class="text-sm">
          Transfer #{kept.id} verified. Entry #{other.id} will still affect the balance after tagging.
        </p>
        <button
          class="btn btn-warning btn-sm"
          type="button"
          disabled={busy}
          onclick={() => repair(kept.id, other.id)}
        >
          Mark #{other.id} as duplicate
        </button>
      {:else}
        <p class="text-sm">The other entry is reconciled. Review it in Firefly.</p>
      {/if}
    {/if}
  {/if}
</section>
