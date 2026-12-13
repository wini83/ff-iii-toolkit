<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { SvelteMap, SvelteSet } from 'svelte/reactivity';
  import { goto } from '$app/navigation';
  import { resolve } from '$app/paths';
  import * as api from '#lib/api/alior-review.js';
  import { ApiError } from '#lib/api/errors.js';
  import WorkflowHeader from '#lib/components/WorkflowHeader.svelte';
  import { fireflyTransactionLink as transactionLink } from '#lib/firefly.js';
  import DailyBalanceChart from './DailyBalanceChart.svelte';
  import OwnTransferCard from './OwnTransferCard.svelte';
  import { hasTransferAction } from './own-transfer.js';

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
  const transactionTypes: Record<api.OperationResult['firefly'][number]['type'], string> = {
    withdrawal: 'Withdrawal',
    deposit: 'Deposit',
    transfer: 'Transfer'
  };
  const reasons: Record<api.OperationResult['reason'], string> = {
    manual_pair: 'You matched these entries manually.',
    card_merchant: 'Same card merchant',
    blik_reference: 'Same BLIK reference type and value',
    municipal_reference: 'Same ticket or parking reference',
    generic_blik: 'Same BLIK type, booking date and amount',
    counterparty_account: 'Same counterparty account number',
    counterparty_name: 'Same counterparty name',
    transfer_reference: 'Same transfer reference',
    unknown_counterparty: 'Firefly has a placeholder account for this counterparty',
    exact_description: 'Same description',
    insufficient_evidence:
      'Same booking date and amount. Check the descriptions and account details.',
    multiple_candidates: 'Several possible pairings',
    date_difference: 'Payment evidence matches across different dates',
    no_candidate: 'No compatible operation found',
    zero_amount: 'Excluded from comparison'
  };
  const reviewFilters = [
    { id: 'missing', label: 'Missing' },
    { id: 'extra', label: 'Extra' },
    { id: 'date_difference', label: 'Different date' },
    { id: 'count_mismatch', label: 'Different count' },
    { id: 'unknown_counterparty', label: 'Uncertain counterparty' },
    { id: 'review', label: 'Other items to review' }
  ] as const;
  type ReviewFilter = (typeof reviewFilters)[number]['id'];
  type Filter = 'attention' | 'proposals' | ReviewFilter | 'matched' | 'zero' | 'all';

  function category(row: api.OperationResult): Exclude<Filter, 'attention' | 'all' | 'proposals'> {
    if (row.status === 'confirmed' || row.status === 'balanced_group') return 'matched';
    if (row.status !== 'review') return row.status;
    if (row.reason === 'date_difference' || row.reason === 'unknown_counterparty') {
      return row.reason;
    }
    return 'review';
  }

  const items = (count: number, singular: string, plural = `${singular}s`) =>
    `${count} ${count === 1 ? singular : plural}`;

  function displayAmount(amount: string) {
    return amount.replace(/(\.\d{2,}?)0+$/, '$1');
  }

  let fileInput: HTMLInputElement;
  let clearDialog: HTMLDialogElement;
  let progressDialog: HTMLDialogElement;
  let correctionTotal = $state(0);
  let refreshingCorrections = $state(false);
  let files = $state<FileList>();
  let statement = $state<api.StatementPreview | null>(null);
  let review = $state<api.AliorReview | null>(null);
  let account = $state<number | undefined>();
  let busy = $state(true);
  let clearing = $state(false);
  let error = $state('');
  let notice = $state('');
  let applyingCorrections = $state(false);
  let correctionOutcomes = $state<api.CorrectionOutcome[]>([]);
  const correctionStatus: Record<api.CorrectionOutcome['status'], string> = {
    applied: 'Applied',
    rejected: 'Skipped',
    pending_verification: 'Pending verification',
    not_processed: 'Not processed'
  };
  let balanceRevision = $state(0);
  const confirmedTransfers = new SvelteMap<string, number>();
  const editingGroups = new SvelteSet<number>();
  const pairingDrafts = new SvelteMap<number, number>();
  let unavailable = $state(false);
  let now = $state(Date.now());
  let filter = $state<Filter>('attention');
  let page = $state(1);
  let onlyActionable = $state(false);
  let showExistingAssignments = $state(false);
  const selections = new SvelteMap<string, true | number>();
  const confirmedBlikPairs = new SvelteSet<number>();

  const expired = $derived(unavailable || (statement && Date.parse(statement.expires_at) <= now));
  const comparison = $derived(review?.comparison);
  const rows = $derived(comparison?.rows ?? []);
  const manualPairs = $derived(rows.flatMap((row) => (row.manual_pair ? [row.manual_pair] : [])));
  const grouped = $derived.by(() => {
    const groups: Record<
      Exclude<Filter, 'all' | 'attention' | 'proposals'>,
      api.OperationResult[]
    > = {
      missing: [],
      extra: [],
      date_difference: [],
      count_mismatch: [],
      unknown_counterparty: [],
      review: [],
      matched: [],
      zero: []
    };
    for (const row of rows) groups[category(row)].push(row);
    return groups;
  });
  const hasExistingAssignments = $derived(
    rows.some((row) => row.proposals?.counterparty?.has_existing_assignment)
  );
  const proposalRows = $derived(rows.filter(hasVisibleProposal));
  const attention = $derived(
    rows.filter((row) => {
      const kind = category(row);
      return (
        (kind !== 'matched' && kind !== 'zero') ||
        hasVisibleProposal(row) ||
        row.manual_pair ||
        (row.pairing && Object.keys(row.pairing.revisions ?? {}).length)
      );
    })
  );
  const discrepancies = $derived(
    rows.length - grouped.matched.length - grouped.zero.length - grouped.unknown_counterparty.length
  );
  const creationGroups = $derived.by(() => {
    const sizes = new Map<string, number>();
    for (const row of proposalRows) {
      const group = row.proposals?.counterparty?.creation_group;
      if (group) sizes.set(group, (sizes.get(group) ?? 0) + 1);
    }
    return sizes;
  });
  const selectedNewAccounts = $derived.by(() => {
    const groups = new Set<string>();
    for (const row of visibleRows) {
      const proposal = row.proposals;
      const group = proposal?.counterparty?.creation_group;
      if (proposal && group && selections.has(`account:${proposal.transaction_id}`)) {
        groups.add(group);
      }
    }
    return groups.size;
  });
  const balances = $derived(review?.balances ?? []);
  const balanceSummary = $derived(
    balances.some((balance) => balance.issues.includes('amount_mismatch'))
      ? 'Balances differ'
      : balances.length === 2 && balances.every((balance) => !balance.issues.length)
        ? 'Balances match'
        : 'Balance comparison incomplete'
  );
  const categoryRows = $derived(
    filter === 'attention'
      ? attention
      : filter === 'proposals'
        ? proposalRows
        : filter === 'all'
          ? rows
          : grouped[filter]
  );
  const filtered = $derived(onlyActionable ? categoryRows.filter(hasAction) : categoryRows);
  const totalPages = $derived(Math.max(1, Math.ceil(filtered.length / pageSize)));

  const visibleRows = $derived(filtered.slice((page - 1) * pageSize, page * pageSize));
  const pageChoices = $derived.by(() => {
    const choices = new Map<string, true | number>();
    for (const row of visibleRows) {
      for (const [key, value] of correctionChoices(row)) choices.set(key, value);
    }
    return choices;
  });
  const selectedCount = $derived(selections.size);

  let previouslyVisible = new Map<number, NonNullable<api.OperationResult['proposals']>>();
  $effect(() => {
    const currentPage = visibleRows;
    untrack(() => {
      const currentProposals = new Map(
        currentPage.flatMap(({ proposals }) =>
          proposals ? [[proposals.transaction_id, proposals] as const] : []
        )
      );
      for (const id of confirmedBlikPairs) {
        if (!currentProposals.has(id)) confirmBlikPair(id, false);
      }
      for (const [id, proposal] of currentProposals) {
        const previous = previouslyVisible.get(id);
        if (
          previous &&
          previous !== proposal &&
          (!proposal.revision || previous.revision !== proposal.revision)
        ) {
          confirmBlikPair(id, false);
          selections.delete(`mcc:${id}`);
        }
      }
      for (const key of selections.keys()) {
        if (!pageChoices.has(key)) selections.delete(key);
      }
      for (const row of currentPage) {
        if (!row.proposals || previouslyVisible.has(row.proposals.transaction_id)) continue;
        for (const [key, value] of correctionChoices(row, true)) selections.set(key, value);
      }
      previouslyVisible = currentProposals;
    });
  });

  function visibleCounterparty(row: api.OperationResult) {
    const counterparty = row.proposals?.counterparty;
    return counterparty?.has_existing_assignment && !showExistingAssignments
      ? undefined
      : counterparty;
  }

  function hasVisibleProposal(row: api.OperationResult) {
    return Boolean(
      row.own_transfer ||
      row.proposal_review ||
      row.proposals?.blik ||
      row.proposals?.mcc ||
      visibleCounterparty(row)
    );
  }

  function hasAction(row: api.OperationResult): boolean {
    const { pairing, manual_pair: manualPair, own_transfer: transfer, proposals } = row;
    if (
      manualPair ||
      (pairing?.operation_indices.length && Object.keys(pairing.revisions ?? {}).length)
    ) {
      return true;
    }
    if (transfer && hasTransferAction(transfer, confirmedTransfers.get(transfer.operation_key))) {
      return true;
    }
    const { blik, mcc } = proposals ?? {};
    const counterparty = visibleCounterparty(row);
    return Boolean(
      (blik && !blik.manual_reason) ||
      (mcc && !mcc.conflicting_tags?.length) ||
      (counterparty && !counterparty.has_existing_assignment && counterpartyAction(counterparty))
    );
  }

  function counterpartyAction(counterparty: NonNullable<ReturnType<typeof visibleCounterparty>>) {
    if (
      counterparty.manual_reason &&
      counterparty.allows_candidate_choice &&
      counterparty.candidates?.length
    ) {
      return 'choose';
    }
    if (
      (counterparty.creation_group || counterparty.candidates?.length) &&
      (!counterparty.manual_reason ||
        (counterparty.requires_name_confirmation && counterparty.creation_group))
    ) {
      return 'select';
    }
  }

  function toggleExistingAssignments(checked: boolean) {
    showExistingAssignments = checked;
    selectFilter(filter === 'proposals' && !proposalRows.length ? 'attention' : filter);
  }

  function selectFilter(value: Filter) {
    filter = value;
    page = 1;
  }

  function selectProposal(key: string, checked: boolean) {
    if (checked) selections.set(key, true);
    else selections.delete(key);
  }

  function chooseAccount(key: string, accountId: string) {
    if (accountId) selections.set(key, Number(accountId));
    else selections.delete(key);
  }

  function confirmBlikPair(id: number, checked: boolean) {
    if (checked) {
      confirmedBlikPairs.add(id);
    } else {
      confirmedBlikPairs.delete(id);
      selections.delete(`blik:${id}`);
      selections.delete(`account:${id}`);
    }
  }

  function correctionChoices(row: api.OperationResult, defaults = false) {
    const choices = new Map<string, true | number>();
    if (!row.proposals) return choices;
    const { transaction_id: id, blik, mcc, requires_blik_pair_confirmation: pair } = row.proposals;
    const counterparty = visibleCounterparty(row);
    const confirmed = confirmedBlikPairs.has(id);
    if (mcc && !mcc.conflicting_tags?.length) choices.set(`mcc:${id}`, true);
    if (blik && !blik.manual_reason && (!pair || (!defaults && confirmed))) {
      choices.set(`blik:${id}`, true);
    }
    if (!counterparty || counterparty.has_existing_assignment) return choices;
    if ((pair || counterparty.requires_pair_confirmation) && (defaults || !confirmed))
      return choices;
    const key = `account:${id}`;
    if (counterparty.requires_name_confirmation && (defaults || !selections.has(key))) {
      return choices;
    }
    const candidates = counterparty.candidates ?? [];
    if (counterparty.allows_candidate_choice && candidates.length) {
      const preferred = candidates.find(({ id }) => id === counterparty.preferred_account_id);
      const selectedId = selections.get(key) ?? preferred?.id;
      if (typeof selectedId === 'number' && candidates.some(({ id }) => id === selectedId)) {
        choices.set(key, selectedId);
      }
    } else if (
      (!counterparty.manual_reason || counterparty.requires_name_confirmation) &&
      (counterparty.creation_group || candidates.length)
    ) {
      choices.set(key, true);
    }
    return choices;
  }

  function selectPage(checked: boolean) {
    if (!checked) selections.clear();
    else {
      for (const [key, value] of pageChoices) {
        if (!selections.has(key)) selections.set(key, value);
      }
    }
  }

  function chooseManualPartner(operationIndex: number, value: string) {
    if (value) pairingDrafts.set(operationIndex, Number(value));
    else pairingDrafts.delete(operationIndex);
  }

  function partnerTaken(operationIndex: number, transactionId: number) {
    return [...pairingDrafts].some(
      ([index, id]) => index !== operationIndex && id === transactionId
    );
  }

  function confirmManualGroup(row: api.OperationResult) {
    if (!row.pairing) return;
    const { operation_indices, revisions } = row.pairing;
    const confirmed: api.ManualPair[] = [];
    for (const index of operation_indices) {
      const id = pairingDrafts.get(index);
      const revision = id === undefined ? undefined : revisions?.[id];
      if (id !== undefined && revision) {
        confirmed.push({ operation_index: index, transaction_id: id, revision });
      }
    }
    if (confirmed.length) void updateManualPairs([...manualPairs, ...confirmed]);
  }

  async function updateManualPairs(pairs: api.ManualPair[]) {
    if (!statement || !account || busy || expired) return;
    busy = true;
    error = '';
    notice = '';
    try {
      await loadComparison(statement.id, account, pairs, true);
    } finally {
      busy = false;
    }
  }

  async function applyPage() {
    if (!statement || !account || busy || expired) return;
    const selected: api.CorrectionSelection[] = [];
    for (const { proposals } of visibleRows) {
      if (!proposals?.revision) continue;
      const id = proposals.transaction_id;
      const accountChoice = selections.get(`account:${id}`);
      const enrichBlik = selections.has(`blik:${id}`);
      const addMcc = selections.has(`mcc:${id}`);
      if (!accountChoice && !enrichBlik && !addMcc) continue;
      selected.push({
        transaction_id: id,
        revision: proposals.revision,
        enrich_blik: enrichBlik,
        add_mcc: addMcc,
        account_id:
          typeof accountChoice === 'number'
            ? accountChoice
            : accountChoice
              ? proposals.counterparty?.candidates?.[0]?.id
              : undefined,
        create_expense_account:
          accountChoice === true && Boolean(proposals.counterparty?.creation_group),
        confirm_pair: confirmedBlikPairs.has(id),
        confirm_name: Boolean(accountChoice && proposals.counterparty?.requires_name_confirmation)
      });
    }
    if (!selected.length) return;
    busy = true;
    applyingCorrections = true;
    correctionOutcomes = [];
    error = '';
    notice = '';
    const previewId = statement.id;
    const accountId = account;
    correctionTotal = selected.length;
    refreshingCorrections = false;
    let polling = true;
    const poll = async (progressId: string) => {
      while (polling) {
        try {
          const progress = await api.getCorrectionProgress(previewId, progressId);
          if (polling) correctionOutcomes = progress.outcomes;
        } catch {
          // The apply response remains authoritative when progress is unavailable.
        }
        if (polling) await new Promise((resolve) => setTimeout(resolve, 700));
      }
    };
    try {
      const progressId = globalThis.crypto?.randomUUID?.();
      progressDialog.showModal();
      if (progressId) void poll(progressId);
      const result = await api.applyCorrections(
        previewId,
        accountId,
        selected,
        progressId,
        manualPairs
      );
      polling = false;
      correctionOutcomes = result.outcomes;
      refreshingCorrections = true;
      const updatedPairs = new Map(
        result.outcomes
          .filter((outcome) => outcome.status === 'applied' && outcome.updated_manual_pair)
          .map((outcome) => [outcome.transaction_id, outcome.updated_manual_pair])
      );
      await loadComparison(
        previewId,
        accountId,
        manualPairs.map((pair) => updatedPairs.get(pair.transaction_id) ?? pair),
        true
      );
    } catch (cause) {
      polling = false;
      refreshingCorrections = true;
      await loadComparison(previewId, accountId, manualPairs, true);
      if (!(cause instanceof ApiError) || (cause.status ?? 500) >= 500) {
        correctionOutcomes = selected.map(({ transaction_id }) => ({
          transaction_id,
          status: 'pending_verification'
        }));
      }
      report(cause);
    } finally {
      polling = false;
      refreshingCorrections = false;
      progressDialog.close();
      balanceRevision += 1;
      applyingCorrections = false;
      busy = false;
    }
  }

  function setUrl(previewId?: string, accountId?: number) {
    const params = new URLSearchParams();
    if (previewId !== undefined) params.set('preview_id', previewId);
    if (accountId !== undefined) params.set('account_id', String(accountId));
    const url = params.size
      ? resolve(`tx/statement-review?${params}`)
      : resolve('tx/statement-review');
    return goto(url, { shallow: true, replace: true });
  }

  function report(cause: unknown) {
    unavailable = cause instanceof ApiError && cause.status === 404;
    error = unavailable ? '' : cause instanceof Error ? cause.message : 'The request failed.';
  }

  function resetResults() {
    selections.clear();
    confirmedBlikPairs.clear();
    confirmedTransfers.clear();
    editingGroups.clear();
    pairingDrafts.clear();
    correctionOutcomes = [];
    previouslyVisible.clear();
    review = null;
    filter = 'attention';
    page = 1;
  }

  async function loadComparison(
    previewId: string,
    selectedAccount?: number,
    pairs = selectedAccount === account ? manualPairs : [],
    preserveChoices = false
  ) {
    try {
      review = await api.getComparison(previewId, selectedAccount, pairs);
      if (!preserveChoices) {
        selections.clear();
        confirmedBlikPairs.clear();
        previouslyVisible.clear();
      }
      editingGroups.clear();
      pairingDrafts.clear();
      page = Math.min(page, totalPages);
      account = review.account?.id;
      if (review.dropped_manual_pairs) {
        notice = 'Some manual pairs are no longer available. Review the refreshed comparison.';
      }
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

  async function repairTransfer(plan: api.OwnTransfer, keep: number, duplicate?: number) {
    if (!statement || !account || busy) return;
    const previewId = statement.id;
    const accountId = account;
    busy = true;
    error = '';
    notice = '';
    try {
      const result = await api.repairOwnTransfer(previewId, {
        account_id: accountId,
        operation_key: plan.operation_key,
        revision: plan.revision,
        keep_id: keep,
        duplicate_id: duplicate
      });
      confirmedTransfers.set(plan.operation_key, result.kept_id);
      notice = result.marked_id
        ? `Marked #${result.marked_id} as a duplicate. It still affects the balance.`
        : `Verified transfer #${result.kept_id}.`;
      await loadComparison(previewId, accountId);
    } catch (cause) {
      confirmedTransfers.delete(plan.operation_key);
      await loadComparison(previewId, accountId);
      report(cause);
    } finally {
      balanceRevision += 1;
      busy = false;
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
    notice = '';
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

  async function clearPreviews() {
    if (busy) return;
    clearDialog.close();
    busy = true;
    clearing = true;
    error = '';
    notice = '';
    try {
      const removed = await api.clearStatementPreviews();
      statement = null;
      account = undefined;
      unavailable = false;
      resetResults();
      await setUrl();
      notice = removed
        ? `Cleared ${items(removed, 'statement preview')}.`
        : 'No active statement previews to clear.';
    } catch (cause) {
      error = cause instanceof Error ? cause.message : 'Cannot clear statement previews';
    } finally {
      clearing = false;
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
    <button
      type="button"
      class="btn btn-ghost"
      disabled={busy}
      onclick={() => clearDialog.showModal()}
    >
      Clear my previews
    </button>
    {#if busy && !applyingCorrections}
      <span class="self-center text-sm" role="status">
        {clearing ? 'Clearing statement previews…' : 'Loading statement review…'}
      </span>
    {/if}
  </form>

  <dialog class="modal" bind:this={clearDialog} aria-labelledby="clear-previews-title">
    <div class="modal-box">
      <h3 id="clear-previews-title" class="text-lg font-semibold">
        Clear your statement previews?
      </h3>
      <p class="mt-2 text-sm">
        This clears all your saved Alior previews. Upload the PDF again to reopen a cleared report.
      </p>
      <form method="dialog" class="modal-action">
        <button class="btn btn-ghost">Cancel</button>
        <button class="btn btn-error" type="button" onclick={clearPreviews}>Clear previews</button>
      </form>
    </div>
  </dialog>

  <dialog
    class="modal"
    bind:this={progressDialog}
    aria-labelledby="correction-progress-title"
    oncancel={(event) => event.preventDefault()}
  >
    <div class="modal-box space-y-4">
      <h3 id="correction-progress-title" class="text-lg font-semibold">Applying corrections</h3>
      <p role="status">
        {refreshingCorrections
          ? 'Refreshing transactions and balances…'
          : `${correctionOutcomes.length} of ${correctionTotal} transactions processed`}
      </p>
      <progress
        class="progress progress-primary w-full"
        aria-label="Correction progress"
        value={correctionOutcomes.length}
        max={correctionTotal}
      ></progress>
      {#if !correctionOutcomes.length}
        <p class="text-sm">Checking the selected corrections against Firefly…</p>
      {:else}
        {@const latest = correctionOutcomes[correctionOutcomes.length - 1]}
        <p class="text-sm">Firefly #{latest.transaction_id} · {correctionStatus[latest.status]}</p>
      {/if}
    </div>
  </dialog>

  {#if notice}<p class="text-sm" role="status">{notice}</p>{/if}
  {#if error}<p class="alert alert-error" role="alert">{error}</p>{/if}
  {#if expired}<p class="alert alert-warning" role="alert">
      Preview expired or unavailable. Upload the PDF again.
    </p>{/if}

  {#if correctionOutcomes.length}
    <section aria-label="Correction results" class="border-base-300 rounded-box border p-3 text-sm">
      <h4 class="font-semibold">Correction results</h4>
      <ul class="mt-1 space-y-1">
        {#each correctionOutcomes as result (result.transaction_id)}
          <li>
            Firefly #{result.transaction_id} · {correctionStatus[result.status]}
            {#if result.detail}
              · {result.detail}{/if}
          </li>
        {/each}
      </ul>
    </section>
  {/if}

  {#if statement && !expired}
    <section class="space-y-3" aria-labelledby="statement-details">
      <div>
        <h3 id="statement-details" class="text-lg font-semibold">
          {review?.account?.name ?? 'Alior statement'}
        </h3>
        <p class="text-base-content/70 text-sm">
          <span class="font-mono" aria-label="Account ending in {statement.account.slice(-4)}">
            •••• {statement.account.slice(-4)}
          </span>
          · {statement.date_from} to {statement.date_to}
          ·
          {statement.currency} · {statement.operations.length} operations
        </p>
      </div>

      {#if review?.account}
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

      {#if comparison}
        <div class="rounded-box border-base-300 bg-base-200 space-y-3 border p-4">
          <h4 class="text-base font-semibold" aria-live="polite">
            {balanceSummary} · {items(discrepancies, 'transaction exception')}
            {#if grouped.unknown_counterparty.length}
              · {items(
                grouped.unknown_counterparty.length,
                'uncertain counterparty',
                'uncertain counterparties'
              )}
            {/if}
          </h4>
          <dl class="space-y-1 text-sm">
            {#each balances as balance (balance.kind)}
              <div class="flex flex-wrap justify-between gap-x-3">
                <dt>
                  {balance.kind === 'opening'
                    ? 'Opening balance difference'
                    : 'Closing balance difference'}
                </dt>
                <dd class="font-medium tabular-nums">
                  {#if balance.difference != null}
                    {Number(balance.difference) > 0 ? '+' : ''}{balance.difference}
                    {balance.bank.currency}
                  {:else}
                    {balance.issues.map((issue) => balanceIssues[issue]).join(', ') ||
                      'Unavailable'}
                  {/if}
                </dd>
              </div>
            {/each}
          </dl>
          {#if review?.account}
            {#key `${statement.id}:${review.account.id}:${balanceRevision}`}
              <DailyBalanceChart
                previewId={statement.id}
                accountId={review.account.id}
                dateFrom={statement.date_from}
                dateTo={statement.date_to}
              />
            {/key}
          {/if}
        </div>
      {/if}
      <details class="space-y-2" open={!comparison}>
        <summary class="cursor-pointer text-sm font-medium">Balance details</summary>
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
                  {#if movement.tagged_movement && movement.difference_without_tagged != null}
                    <tr class="tabular-nums">
                      <th scope="row">Excluding entries tagged do-usuniecia</th>
                      <td>—</td>
                      <td title="Net movement of tagged entries">
                        {movement.tagged_movement}
                        {movement.currency} tagged
                      </td>
                      <td>
                        {@render balanceDifference(
                          movement.difference_without_tagged,
                          movement.currency
                        )}
                      </td>
                    </tr>
                  {/if}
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
      </details>
    </section>

    {#if comparison}
      <section class="space-y-3" aria-labelledby="operations-heading">
        <h3 id="operations-heading" class="text-lg font-semibold">Operations</h3>
        <div role="group" aria-label="Filter operations" class="flex flex-wrap gap-2">
          <button
            type="button"
            class="btn btn-sm"
            class:btn-active={filter === 'attention'}
            aria-pressed={filter === 'attention'}
            onclick={() => selectFilter('attention')}
          >
            Needs attention ({attention.length})
          </button>
          {#if proposalRows.length}
            <button
              type="button"
              class="btn btn-sm"
              class:btn-active={filter === 'proposals'}
              aria-pressed={filter === 'proposals'}
              onclick={() => selectFilter('proposals')}
            >
              Corrections ({proposalRows.length})
            </button>
          {/if}
          {#each reviewFilters as option (option.id)}
            {#if grouped[option.id].length}
              <button
                type="button"
                class="btn btn-sm"
                class:btn-active={filter === option.id}
                aria-pressed={filter === option.id}
                onclick={() => selectFilter(option.id)}
              >
                {option.label} ({grouped[option.id].length})
              </button>
            {/if}
          {/each}
          <button
            type="button"
            class="btn btn-sm"
            class:btn-active={filter === 'matched'}
            aria-pressed={filter === 'matched'}
            onclick={() => selectFilter('matched')}
          >
            Matched ({grouped.matched.length})
          </button>
          <button
            type="button"
            class="btn btn-sm"
            class:btn-active={filter === 'all'}
            aria-pressed={filter === 'all'}
            onclick={() => selectFilter('all')}
          >
            All ({rows.length})
          </button>
        </div>
        <label class="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            class="checkbox checkbox-sm"
            checked={onlyActionable}
            onchange={(event) => {
              onlyActionable = event.currentTarget.checked;
              page = 1;
            }}
          />
          Show only actionable operations
        </label>
        {#if hasExistingAssignments}
          <label class="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              class="checkbox checkbox-sm"
              checked={showExistingAssignments}
              onchange={(event) => toggleExistingAssignments(event.currentTarget.checked)}
            />
            Show suggested changes to assigned counterparties
          </label>
        {/if}
        {#if pageChoices.size || selectedCount}
          <div class="flex flex-wrap items-center gap-3">
            <label class="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                class="checkbox checkbox-sm"
                checked={pageChoices.size > 0 && selectedCount === pageChoices.size}
                indeterminate={selectedCount > 0 && selectedCount < pageChoices.size}
                disabled={busy || expired}
                onchange={(event) => selectPage(event.currentTarget.checked)}
              />
              Select all corrections on this page
            </label>
            <button
              type="button"
              class="btn btn-primary btn-sm"
              disabled={busy || expired || !selectedCount}
              onclick={applyPage}
            >
              {applyingCorrections ? 'Applying corrections…' : 'Apply selected corrections'}
            </button>
          </div>
          <p class="text-base-content/75 text-sm" role="status">
            {items(selectedCount, 'correction')} selected.
            {#if selectedNewAccounts}
              {items(selectedNewAccounts, 'new expense account')} for the selected transactions.
            {/if}
          </p>
        {/if}
        {#if comparison.skipped_multipart || comparison.skipped_invalid || comparison.excluded_foreign_transfers}
          <p class="alert alert-warning" role="status">
            Firefly operations excluded from comparison. Multipart: {comparison.skipped_multipart},
            unreadable: {comparison.skipped_invalid}, incoming foreign-currency transfers: {comparison.excluded_foreign_transfers}.
          </p>
        {/if}

        <div class="space-y-3">
          {#each visibleRows as row (row)}
            {@const kind = category(row)}
            {@const counterparty = visibleCounterparty(row)}
            {@const bankHasAccount = row.bank.some((operation) => operation.counterparty_account)}
            {@const pairing = row.pairing}
            {@const groupId = pairing?.operation_indices[0]}
            {@const editing = groupId !== undefined && editingGroups.has(groupId)}
            {@const possibleDuplicate =
              row.status === 'count_mismatch' &&
              row.reason === 'transfer_reference' &&
              row.firefly.length > row.bank.length}
            <article class="rounded-box border-base-300 bg-base-100 min-w-0 space-y-3 border p-4">
              <header class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <span class="font-semibold tabular-nums">
                  {displayAmount(row.amount)}
                  {row.currency}
                </span>
                <h4 class="font-medium">
                  {#if row.manual_pair}Manually matched pair
                  {:else if possibleDuplicate}Possible duplicate in Firefly
                  {:else if kind === 'unknown_counterparty'}Check counterparty account
                  {:else if kind === 'date_difference'}Different booking date
                  {:else}{labels[row.status]}{/if}
                </h4>
              </header>

              {#if groupId !== undefined && Object.keys(pairing?.revisions ?? {}).length}
                <button
                  type="button"
                  class="btn btn-outline btn-sm"
                  aria-expanded={editing}
                  disabled={busy || expired}
                  onclick={() => {
                    if (editing) {
                      editingGroups.delete(groupId);
                      for (const index of pairing?.operation_indices ?? []) {
                        pairingDrafts.delete(index);
                      }
                    } else editingGroups.add(groupId);
                  }}
                >
                  {editing ? 'Cancel matching' : 'Match manually'}
                </button>
                {#if editing}
                  <p class="text-base-content/75 text-sm">
                    Choose the matching Firefly entry for each Alior entry you can verify. Leave the
                    others unpaired.
                  </p>
                {/if}
              {/if}

              <div class="grid gap-3 md:grid-cols-2">
                <div class="rounded-box bg-base-200 min-w-0 space-y-2 p-3">
                  <h5 class="text-sm font-semibold">Alior</h5>
                  {#each row.bank as operation, i}
                    {@const operationIndex = pairing?.operation_indices[i]}
                    <div class="space-y-0.5">
                      <p class="wrap-anywhere">{operation.description}</p>
                      <p class="text-base-content/70 text-xs">
                        {operation.booking_date} · PDF page {operation.page}
                      </p>
                      {#if operation.operation_date && operation.operation_date !== operation.booking_date}
                        <p class="text-base-content/70 text-xs">
                          Operation date {operation.operation_date}
                        </p>
                      {/if}
                      {#if operation.counterparty_account}
                        <p class="text-base-content/70 text-xs">
                          Counterparty account •••• {operation.counterparty_account.slice(-4)}
                        </p>
                      {/if}
                      {#if editing && operationIndex !== undefined}
                        <label class="flex flex-col items-start gap-1 pt-1 text-xs">
                          Firefly match for Alior entry {i + 1}
                          <select
                            class="select select-sm w-full min-w-0"
                            value={pairingDrafts.get(operationIndex) ?? ''}
                            disabled={busy || expired}
                            onchange={(event) =>
                              chooseManualPartner(operationIndex, event.currentTarget.value)}
                          >
                            <option value="">Leave unpaired</option>
                            {#each row.firefly as candidate (candidate.id)}
                              {#if pairing?.revisions?.[candidate.id]}
                                <option
                                  value={candidate.id}
                                  disabled={partnerTaken(operationIndex, candidate.id)}
                                >
                                  #{candidate.id} · {candidate.description}
                                </option>
                              {/if}
                            {/each}
                          </select>
                        </label>
                      {/if}
                    </div>
                  {:else}
                    <p class="text-base-content/70 text-sm">No statement entry</p>
                  {/each}
                </div>

                <div class="rounded-box bg-base-200 min-w-0 space-y-2 p-3">
                  <h5 class="text-sm font-semibold">Firefly</h5>
                  {#each row.firefly as operation (operation.id)}
                    {@const link = transactionLink(review?.firefly_url, operation.id)}
                    {@const accountSuffixes = operation.counterparty_account_suffixes ?? []}
                    <div class="space-y-0.5">
                      <p class="wrap-anywhere">{operation.description}</p>
                      <p class="text-base-content/70 text-xs">
                        {operation.date} ·
                        {#if link}
                          <a
                            class="link"
                            href={link}
                            target="_blank"
                            rel="external noopener noreferrer"
                            aria-label="Open transaction #{operation.id} in Firefly"
                          >
                            #{operation.id} ↗
                          </a>
                        {:else}#{operation.id}{/if}
                        {#if operation.type}
                          · {transactionTypes[operation.type]}
                        {/if}
                      </p>
                      {#if operation.counterparty_name}
                        <p class="text-base-content/70 text-xs wrap-anywhere">
                          Counterparty {operation.counterparty_name}
                        </p>
                      {/if}
                      {#if accountSuffixes.length || bankHasAccount}
                        <p class="text-base-content/70 text-xs">
                          {accountSuffixes.length
                            ? `Counterparty account ${accountSuffixes.map((suffix) => `•••• ${suffix}`).join(', ')}`
                            : 'Counterparty account unavailable'}
                        </p>
                      {/if}
                      {#if operation.tags?.length}
                        <ul class="mt-1 flex flex-wrap gap-1" aria-label="Transaction tags">
                          {#each operation.tags as tag}
                            <li
                              class="badge badge-sm badge-outline h-auto max-w-full py-1 wrap-anywhere whitespace-normal"
                            >
                              {tag}
                            </li>
                          {/each}
                        </ul>
                      {/if}
                      {#if operation.notes}
                        <p class="text-base-content/70 text-xs wrap-anywhere whitespace-pre-wrap">
                          Notes {operation.notes}
                        </p>
                      {/if}
                    </div>
                  {:else}
                    <p class="text-base-content/70 text-sm">No Firefly entry</p>
                  {/each}
                </div>
              </div>

              {#if editing && pairing}
                <button
                  type="button"
                  class="btn btn-primary btn-sm"
                  disabled={busy ||
                    expired ||
                    !pairing.operation_indices.some((id) => pairingDrafts.has(id))}
                  onclick={() => confirmManualGroup(row)}
                >
                  Confirm selected pairs
                </button>
              {/if}
              {#if row.manual_pair}
                {@const operationIndex = row.manual_pair.operation_index}
                <button
                  type="button"
                  class="btn btn-outline btn-sm"
                  disabled={busy || expired}
                  onclick={() =>
                    updateManualPairs(
                      manualPairs.filter((pair) => pair.operation_index !== operationIndex)
                    )}
                >
                  Unpair entries
                </button>
              {/if}

              <div class="text-base-content/75 space-y-1 text-sm">
                {#if kind === 'unknown_counterparty'}
                  <p>Booking date and amount match. {reasons[row.reason]}.</p>
                {:else}
                  <p>{reasons[row.reason]}</p>
                {/if}
                {#if row.bank.length > 1 || row.firefly.length > 1}
                  <p>
                    {row.bank.length} Alior · {row.firefly.length} Firefly · {displayAmount(
                      row.amount
                    )}
                    {row.currency} each
                  </p>
                {/if}
                {#if row.status === 'count_mismatch' && !possibleDuplicate}
                  <p class="font-medium">
                    {#if row.firefly.length > row.bank.length}
                      Possible extra in Firefly ({row.firefly.length - row.bank.length})
                    {:else}
                      Possibly missing in Firefly ({row.bank.length - row.firefly.length})
                    {/if}
                  </p>
                {/if}
                {#each row.date_differences ?? [] as difference}
                  <p>
                    Alior booking {difference.bank} → Firefly {difference.firefly}
                    ({difference.days > 0 ? '+' : ''}{difference.days} d)
                    {#if difference.firefly < statement.date_from || difference.firefly > statement.date_to}
                      · Firefly date outside statement period
                    {/if}
                  </p>
                {/each}
              </div>
              {#if row.proposal_review}
                <p class="text-sm">{row.proposal_review}</p>
              {/if}
              {#if row.own_transfer}
                {@const plan = row.own_transfer}
                <OwnTransferCard
                  {plan}
                  amount={displayAmount(row.amount.replace(/^-/, ''))}
                  currency={row.currency}
                  page={row.bank[0].page}
                  {busy}
                  confirmedKeep={confirmedTransfers.get(plan.operation_key)}
                  transactionHref={(id) => transactionLink(review?.firefly_url, id)}
                  repair={(keep, duplicate) => void repairTransfer(plan, keep, duplicate)}
                />
              {/if}
              {#if row.proposals && (row.proposals.blik || row.proposals.mcc || counterparty)}
                {@const proposal = row.proposals}
                {@const requiresPair =
                  proposal.requires_blik_pair_confirmation ||
                  counterparty?.requires_pair_confirmation}
                {@const awaitingBlikConfirmation =
                  requiresPair && !confirmedBlikPairs.has(proposal.transaction_id)}
                <section
                  class="border-base-300 space-y-3 border-t pt-3"
                  aria-label="Proposed corrections"
                >
                  <h5 class="text-sm font-semibold">
                    Proposed corrections for Firefly #{proposal.transaction_id}
                  </h5>
                  {#if requiresPair}
                    <label class="flex items-center gap-2 text-sm font-medium">
                      <input
                        type="checkbox"
                        class="checkbox checkbox-sm"
                        disabled={busy}
                        checked={confirmedBlikPairs.has(proposal.transaction_id)}
                        onchange={(event) =>
                          confirmBlikPair(proposal.transaction_id, event.currentTarget.checked)}
                      />
                      Confirm these entries are the same BLIK payment
                    </label>
                  {/if}
                  {#if proposal.blik}
                    {@const blik = proposal.blik}
                    {@const key = `blik:${proposal.transaction_id}`}
                    <div class="space-y-1 text-sm">
                      {#if blik.manual_reason}
                        <p class="font-medium">Review BLIK enrichment</p>
                        <p>{blik.manual_reason}</p>
                      {:else}
                        <label class="flex items-center gap-2 font-medium">
                          <input
                            type="checkbox"
                            class="checkbox checkbox-sm"
                            disabled={busy || awaitingBlikConfirmation}
                            checked={selections.has(key)}
                            onchange={(event) => selectProposal(key, event.currentTarget.checked)}
                          />
                          Enrich BLIK transaction
                        </label>
                        {#if blik.description}<p class="wrap-anywhere">
                            Description → {blik.description}
                          </p>{/if}
                        {#if blik.notes_to_append}
                          <details>
                            <summary class="cursor-pointer">Notes to append</summary>
                            <p class="wrap-anywhere whitespace-pre-wrap">{blik.notes_to_append}</p>
                          </details>
                        {/if}
                        {#if blik.tag}<p>Add tag <code>{blik.tag}</code></p>{/if}
                      {/if}
                      <p class="text-base-content/75 wrap-anywhere">
                        PDF page {proposal.page} · {blik.evidence}
                      </p>
                    </div>
                  {/if}
                  {#if proposal.mcc}
                    {@const mcc = proposal.mcc}
                    {@const key = `mcc:${proposal.transaction_id}`}
                    <div class="space-y-1 text-sm">
                      {#if mcc.conflicting_tags?.length}
                        <p class="font-medium">Review MCC tag</p>
                        <p>Firefly already has {mcc.conflicting_tags.join(', ')}.</p>
                      {:else}
                        <label class="flex items-center gap-2 font-medium">
                          <input
                            type="checkbox"
                            class="checkbox checkbox-sm"
                            disabled={busy}
                            checked={selections.has(key)}
                            onchange={(event) => selectProposal(key, event.currentTarget.checked)}
                          />
                          Add tag <code>{mcc.tag}</code>
                        </label>
                      {/if}
                      <p class="text-base-content/75">
                        PDF page {proposal.page} · MCC {mcc.tag.slice(4)}
                      </p>
                    </div>
                  {/if}
                  {#if counterparty}
                    {@const key = `account:${proposal.transaction_id}`}
                    {@const group = counterparty.creation_group}
                    {@const target = counterparty.candidates?.[0]}
                    {@const action = counterpartyAction(counterparty)}
                    <div class="space-y-1 text-sm">
                      {#if counterparty.manual_reason}
                        <p class="font-medium">Review counterparty assignment</p>
                        <p>{counterparty.manual_reason}</p>
                        {#if action === 'choose'}
                          <label class="flex flex-col items-start gap-1">
                            Choose the destination account
                            <select
                              class="select select-sm max-w-full"
                              disabled={busy || awaitingBlikConfirmation}
                              value={selections.get(key) ?? ''}
                              onchange={(event) => chooseAccount(key, event.currentTarget.value)}
                            >
                              <option value="">Select an account</option>
                              {#each counterparty.candidates ?? [] as candidate (candidate.id)}
                                <option value={candidate.id}>
                                  {candidate.name} (#{candidate.id})
                                </option>
                              {/each}
                            </select>
                          </label>
                        {:else if counterparty.candidates?.length}
                          <p>
                            Candidates · {counterparty.candidates
                              .map((candidate) => candidate.name)
                              .join(', ')}
                          </p>
                        {/if}
                      {/if}
                      {#if action === 'select'}
                        <label class="flex items-center gap-2 font-medium">
                          <input
                            type="checkbox"
                            class="checkbox checkbox-sm"
                            disabled={busy || awaitingBlikConfirmation}
                            checked={selections.has(key)}
                            onchange={(event) => selectProposal(key, event.currentTarget.checked)}
                          />
                          {group
                            ? `Create expense account “${counterparty.new_account_name}”`
                            : `Assign counterparty “${target?.name}”`}
                        </label>
                        {#if group && (creationGroups.get(group) ?? 0) > 1}
                          <p>
                            One account for the selected transactions in this group ({creationGroups.get(
                              group
                            )} eligible).
                          </p>
                        {/if}
                      {/if}
                      <p class="text-base-content/75 wrap-anywhere">
                        PDF page {proposal.page} · {counterparty.evidence}
                      </p>
                    </div>
                  {/if}
                </section>
              {/if}
            </article>
          {:else}
            <p class="text-base-content/70 text-sm" role="status">
              {onlyActionable
                ? 'No actionable operations in this view.'
                : filter === 'attention'
                  ? 'No discrepancies or items to review.'
                  : 'No operations in this view.'}
            </p>
          {/each}
        </div>
        {#if totalPages > 1}
          <nav class="flex items-center gap-3 text-sm" aria-label="Operation pages">
            <button
              type="button"
              class="btn btn-sm"
              disabled={busy || page === 1}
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
              disabled={busy || page === totalPages}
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
