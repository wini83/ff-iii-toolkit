<script lang="ts">
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { resolve } from '$app/paths';
  import * as api from '#lib/api/alior-review.js';
  import { ApiError } from '#lib/api/errors.js';
  import WorkflowHeader from '#lib/components/WorkflowHeader.svelte';

  const pageSize = 50;
  const balanceIssues: Record<api.BalanceIssue, string> = {
    unavailable: 'Firefly balance unavailable',
    amount_missing: 'Missing Firefly amount',
    invalid: 'Invalid or incomplete Firefly balance data',
    not_end_of_day: 'Firefly returned a balance outside end of day',
    date_mismatch: 'Balance date differs',
    currency_mismatch: 'Currency differs',
    amount_mismatch: 'Amount differs'
  };
  type Status = api.OperationResult['status'];
  const labels: Record<Status, string> = {
    confirmed: 'Confirmed pair',
    balanced_group: 'Group counts agree',
    count_mismatch: 'Group count differs',
    review: 'Review candidate',
    missing: 'Missing in Firefly',
    extra: 'Extra in Firefly',
    zero: 'Zero amount'
  };
  const reasons: Record<api.OperationResult['reason'], string> = {
    card_merchant: 'Same card merchant',
    blik_reference: 'Same BLIK reference type and value',
    generic_blik: 'Same BLIK type, booking date and amount',
    counterparty_account: 'Same counterparty account number',
    counterparty_name: 'Same counterparty name',
    unknown_counterparty: 'Firefly has a placeholder account for this counterparty',
    exact_description: 'Same description',
    insufficient_evidence:
      'Same booking date and amount. Check the descriptions and account details.',
    multiple_candidates: 'Several possible pairings',
    date_difference: 'Payment evidence matches across different dates',
    no_candidate: 'No compatible operation found',
    zero_amount: 'Excluded from comparison'
  };
  const needsAttention = (row: api.OperationResult) =>
    row.status !== 'confirmed' && row.status !== 'zero' && row.status !== 'balanced_group';

  let fileInput: HTMLInputElement;
  let files = $state<FileList>();
  let statement = $state<api.StatementPreview | null>(null);
  let review = $state<api.AliorReview | null>(null);
  let account = $state<number | undefined>();
  let busy = $state(true);
  let error = $state('');
  let unavailable = $state(false);
  let now = $state(Date.now());
  let filter = $state<Status | 'all' | 'attention'>('attention');
  let page = $state(1);

  const expired = $derived(unavailable || (statement && Date.parse(statement.expires_at) <= now));
  const comparison = $derived(review?.comparison);
  const rows = $derived(comparison?.rows ?? []);
  const attention = $derived(rows.filter(needsAttention));
  const counts = $derived(
    rows.reduce(
      (counts, row) => {
        counts[row.status] += 1;
        return counts;
      },
      {
        confirmed: 0,
        balanced_group: 0,
        count_mismatch: 0,
        review: 0,
        missing: 0,
        extra: 0,
        zero: 0
      }
    )
  );
  const filtered = $derived(
    filter === 'attention'
      ? attention
      : filter === 'all'
        ? rows
        : rows.filter((row) => row.status === filter)
  );
  const totalPages = $derived(Math.max(1, Math.ceil(filtered.length / pageSize)));

  function setUrl(previewId: string, accountId?: number) {
    const params = new URLSearchParams({ preview_id: previewId });
    if (accountId !== undefined) params.set('account_id', String(accountId));
    return goto(resolve(`tx/statement-review?${params}`), { shallow: true, replace: true });
  }

  function report(cause: unknown) {
    unavailable = cause instanceof ApiError && cause.status === 404;
    error = unavailable ? '' : cause instanceof Error ? cause.message : 'The request failed.';
  }

  function resetResults() {
    review = null;
    filter = 'attention';
    page = 1;
  }

  async function loadComparison(previewId: string, selectedAccount?: number) {
    try {
      review = await api.getComparison(previewId, selectedAccount);
      account = review.account?.id;
      await setUrl(previewId, selectedAccount === undefined ? undefined : account);
    } catch (cause) {
      if (selectedAccount !== undefined && cause instanceof ApiError && cause.status === 422) {
        account = undefined;
        await setUrl(previewId);
        await loadComparison(previewId);
      } else {
        report(cause);
      }
    }
  }

  onMount(() => {
    const timer = window.setInterval(() => {
      now = Date.now();
    }, 1000);
    const params = new URL(window.location.href).searchParams;
    const previewId = params.get('preview_id');
    const accountId = Number(params.get('account_id'));
    void (async () => {
      try {
        if (previewId) {
          statement = await api.getStatement(previewId);
          await loadComparison(
            previewId,
            Number.isSafeInteger(accountId) && accountId > 0 ? accountId : undefined
          );
        }
      } catch (cause) {
        report(cause);
      } finally {
        busy = false;
      }
    })();
    return () => window.clearInterval(timer);
  });

  async function upload(event: SubmitEvent) {
    event.preventDefault();
    const file = files?.[0];
    if (!file || busy) return;
    if (!file.name.toLowerCase().endsWith('.pdf') || file.size > 2 * 1024 * 1024) {
      error = 'Choose a PDF no larger than 2 MiB.';
      return;
    }
    busy = true;
    error = '';
    try {
      const preview = await api.uploadStatement(file);
      unavailable = false;
      statement = preview;
      account = undefined;
      resetResults();
      fileInput.value = '';
      files = undefined;
      await setUrl(preview.id);
      await loadComparison(preview.id);
    } catch (cause) {
      report(cause);
    } finally {
      busy = false;
    }
  }

  async function compare(selectedAccount?: number) {
    if (!statement || busy || expired) return;
    busy = true;
    error = '';
    try {
      await loadComparison(statement.id, selectedAccount);
      filter = 'attention';
      page = 1;
    } finally {
      busy = false;
    }
  }

  function openingDate(day: string) {
    const value = new Date(`${day}T00:00:00Z`);
    value.setUTCDate(value.getUTCDate() - 1);
    return value.toISOString().slice(0, 10);
  }
</script>

<svelte:head>
  <title>Statement review · Firefly III Toolkit</title>
</svelte:head>

{#snippet balanceValue(value: api.BalanceValue)}
  <span class="font-medium tabular-nums">{value.amount ?? '—'} {value.currency ?? ''}</span>
  <span class="text-base-content/65 block text-xs">{value.date ?? 'Date unavailable'}</span>
{/snippet}

{#snippet balanceDifference(value: string, currency: string | null | undefined)}
  <span
    class={[
      'inline-block rounded-md px-2 py-1 text-lg font-bold whitespace-nowrap tabular-nums',
      Number(value) !== 0 && 'bg-warning/20'
    ]}
  >
    {Number(value) > 0 ? '+' : ''}{value}
    {currency}
  </span>
{/snippet}

<div class="space-y-5">
  <WorkflowHeader title="Statement review">
    <svelte:fragment slot="description">
      Compare an Alior PDF with Firefly for one account and period.
    </svelte:fragment>
  </WorkflowHeader>

  <form class="flex flex-wrap items-end gap-3" onsubmit={upload}>
    <label class="form-control flex flex-col gap-1">
      <span class="text-sm font-medium">Alior statement PDF</span>
      <input
        bind:this={fileInput}
        bind:files
        type="file"
        accept=".pdf,application/pdf"
        class="file-input file-input-bordered w-full max-w-sm"
        disabled={busy}
      />
    </label>
    <button class="btn btn-primary" disabled={busy || !files?.length}>Review statement</button>
    {#if busy}<span class="self-center text-sm" role="status">Loading statement review…</span>{/if}
  </form>

  {#if error}<p class="alert alert-error" role="alert">{error}</p>{/if}
  {#if expired}<p class="alert alert-warning" role="alert">
      Preview expired or unavailable. Upload the PDF again.
    </p>{/if}

  {#if statement && !expired}
    <section class="space-y-3" aria-labelledby="statement-details">
      <div>
        <h3 id="statement-details" class="text-lg font-semibold">Alior statement</h3>
        <p class="text-base-content/70 text-sm">
          <span class="font-mono break-all">{statement.account}</span> · {statement.date_from} to {statement.date_to}
          ·
          {statement.currency} · {statement.operations.length} operations
        </p>
      </div>

      {#if review?.account}
        <p><strong>Firefly account</strong> {review.account.name}</p>
        {#if review.accounts.length > 1}
          <div class="flex flex-wrap items-center gap-2">
            <label for="review-account" class="text-sm font-medium">Change matching account</label>
            <select
              id="review-account"
              class="select select-bordered select-sm"
              bind:value={account}
              disabled={busy}
            >
              {#each review.accounts as option (option.id)}
                <option value={option.id}>{option.name} (#{option.id})</option>
              {/each}
            </select>
            <button
              type="button"
              class="btn btn-sm"
              disabled={busy || account === review.account.id}
              onclick={() => compare(account)}
            >
              Confirm account
            </button>
          </div>
        {/if}
      {:else if review && review.accounts.length > 1}
        <div class="space-y-2">
          <p>More than one Firefly account has this number. Confirm which one to compare.</p>
          <div class="flex flex-wrap items-center gap-2">
            <label for="matching-account" class="text-sm font-medium">Firefly account</label>
            <select
              id="matching-account"
              class="select select-bordered select-sm"
              bind:value={account}
              disabled={busy}
            >
              <option value={undefined}>Choose an account</option>
              {#each review.accounts as option (option.id)}
                <option value={option.id}>{option.name} (#{option.id})</option>
              {/each}
            </select>
            <button
              type="button"
              class="btn btn-sm btn-primary"
              disabled={busy || account === undefined}
              onclick={() => compare(account)}
            >
              Confirm account
            </button>
          </div>
        </div>
      {:else if review}
        <p class="alert alert-warning">
          No Firefly asset account has this number. Check its IBAN or account number in Firefly and
          retry.
        </p>
      {/if}
      {#if !review?.account && !review?.accounts.length && !busy}
        <button type="button" class="btn btn-sm" onclick={() => compare()}>
          Retry Firefly comparison
        </button>
      {/if}

      <div class="overflow-x-auto">
        <table class="table-sm table">
          <caption class="sr-only">Opening and closing balances</caption>
          <thead>
            <tr>
              <th>Balance</th><th>Alior</th><th>Firefly</th>
              <th>Difference (Alior − Firefly)</th>
            </tr>
          </thead>
          <tbody>
            {#if review?.balances?.length}
              {#each review.balances as balance (balance.kind)}
                <tr>
                  <th scope="row">{balance.kind === 'opening' ? 'Opening' : 'Closing'}</th>
                  <td>{@render balanceValue(balance.bank)}</td>
                  <td>{@render balanceValue(balance.firefly)}</td>
                  <td>
                    {#if balance.difference != null && balance.issues.includes('amount_mismatch')}
                      {@render balanceDifference(balance.difference, balance.bank.currency)}
                    {:else if balance.issues.length}
                      <span class="text-warning font-medium">
                        {balance.issues.map((issue) => balanceIssues[issue]).join(', ')}
                      </span>
                    {:else}<span class="text-success font-medium">Matches</span>{/if}
                  </td>
                </tr>
              {/each}
              {#if review.balance_movement}
                {@const movement = review.balance_movement}
                <tr class="border-base-300 border-t-2 tabular-nums">
                  <th scope="row">Change during period</th>
                  <td>{movement.bank} {movement.currency}</td>
                  <td>{movement.firefly} {movement.currency}</td>
                  <td>{@render balanceDifference(movement.difference, movement.currency)}</td>
                </tr>
              {/if}
            {:else}
              <tr>
                <th scope="row">Opening</th><td>
                  {@render balanceValue({
                    amount: statement.opening_balance,
                    currency: statement.currency,
                    date: openingDate(statement.date_from)
                  })}
                </td><td>—</td><td>Awaiting comparison</td>
              </tr>
              <tr>
                <th scope="row">Closing</th><td>
                  {@render balanceValue({
                    amount: statement.closing_balance,
                    currency: statement.currency,
                    date: statement.date_to
                  })}
                </td><td>—</td><td>Awaiting comparison</td>
              </tr>
            {/if}
          </tbody>
        </table>
      </div>
    </section>

    {#if comparison}
      <section class="space-y-3" aria-labelledby="operations-heading">
        <div class="flex flex-wrap items-end justify-between gap-2">
          <h3 id="operations-heading" class="text-lg font-semibold">Operations</h3>
          <div class="flex items-center gap-2 text-sm">
            <label for="statement-operation-status">Status</label>
            <select
              id="statement-operation-status"
              class="select select-bordered select-sm"
              bind:value={filter}
              onchange={() => {
                page = 1;
              }}
            >
              <option value="attention">Needs attention ({attention.length})</option>
              <option value="all">All ({rows.length})</option>
              {#each Object.entries(labels) as [status, label] (status)}
                <option value={status}>{label} ({counts[status as Status]})</option>
              {/each}
            </select>
          </div>
        </div>
        {#if comparison.skipped_multipart || comparison.skipped_invalid || comparison.excluded_foreign_transfers}
          <p class="alert alert-warning" role="status">
            Firefly operations excluded from comparison. Multipart: {comparison.skipped_multipart},
            unreadable: {comparison.skipped_invalid}, incoming foreign-currency transfers: {comparison.excluded_foreign_transfers}.
          </p>
        {/if}

        <div class="overflow-x-auto">
          <table class="table-sm table">
            <caption class="sr-only">Statement operations and Firefly matches</caption>
            <thead>
              <tr><th>Amount</th><th>Alior</th><th>Firefly</th><th>Result</th></tr>
            </thead>
            <tbody>
              {#each filtered.slice((page - 1) * pageSize, page * pageSize) as row (row)}
                <tr class="align-top">
                  <td class="whitespace-nowrap tabular-nums">{row.amount} {row.currency}</td>
                  <td class="min-w-48 break-words">
                    <ul class="space-y-2">
                      {#each row.bank as operation}
                        <li>
                          <p>{operation.description}</p>
                          <p class="text-base-content/65 text-xs">
                            {operation.booking_date} · PDF page {operation.page}
                          </p>
                          {#if operation.operation_date && operation.operation_date !== operation.booking_date}
                            <p class="text-base-content/65 text-xs">
                              Operation date {operation.operation_date}
                            </p>
                          {/if}
                        </li>
                      {:else}<li>—</li>{/each}
                    </ul>
                  </td>
                  <td class="min-w-44 break-words">
                    <ul class="space-y-2">
                      {#each row.firefly as operation (operation.id)}
                        <li>
                          <p>{operation.description}</p>
                          <p class="text-base-content/65 text-xs">
                            {operation.date} · #{operation.id}
                          </p>
                        </li>
                      {:else}<li>—</li>{/each}
                    </ul>
                  </td>
                  <td class="min-w-40">
                    <span class="font-medium">{labels[row.status]}</span>
                    <p class="text-base-content/70 text-xs">{reasons[row.reason]}</p>
                    {#if row.bank.length > 1 || row.firefly.length > 1}
                      <p class="mt-1 text-xs">
                        {row.bank.length} Alior · {row.firefly.length} Firefly
                      </p>
                    {/if}
                    {#if row.status === 'count_mismatch'}
                      <p class="mt-1 text-xs font-medium">
                        {#if row.firefly.length > row.bank.length}
                          Possible extra in Firefly ({row.firefly.length - row.bank.length})
                        {:else}
                          Possibly missing in Firefly ({row.bank.length - row.firefly.length})
                        {/if}
                      </p>
                    {/if}
                    {#each row.date_differences ?? [] as difference}
                      <p class="mt-1 text-xs">
                        Alior booking {difference.bank} → Firefly {difference.firefly}
                        ({difference.days > 0 ? '+' : ''}{difference.days} d)
                      </p>
                    {/each}
                  </td>
                </tr>
              {:else}
                <tr>
                  <td colspan="4">
                    {filter === 'attention'
                      ? 'No discrepancies or items to review.'
                      : 'No operations with this status.'}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
        {#if totalPages > 1}
          <nav class="flex items-center gap-3 text-sm" aria-label="Operation pages">
            <button
              type="button"
              class="btn btn-sm"
              disabled={page === 1}
              onclick={() => {
                page -= 1;
              }}
            >
              Previous
            </button>
            <span>Page {page} of {totalPages}</span>
            <button
              type="button"
              class="btn btn-sm"
              disabled={page === totalPages}
              onclick={() => {
                page += 1;
              }}
            >
              Next
            </button>
          </nav>
        {/if}
      </section>
    {/if}
  {/if}
</div>
