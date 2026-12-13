import { apiRequest } from './auth';
import { normalizeApiError } from './errors';
import type { components } from './schema';

export type StatementPreview = components['schemas']['StatementPreview'];
export type AliorReview = components['schemas']['AliorReview'];
export type OperationResult = components['schemas']['AliorOperationResult'];
export type BalanceValue = components['schemas']['BalanceValue'];
export type BalanceIssue = components['schemas']['BalanceComparison']['issues'][number];
export type MonthlyBalances = components['schemas']['MonthlyBalances'];
export type OwnTransfer = components['schemas']['AliorOwnTransfer'];
export type OwnTransferAction = components['schemas']['OwnTransferAction'];
export type CorrectionSelection = components['schemas']['CorrectionSelection'];
export type CorrectionOutcome = components['schemas']['CorrectionOutcome'];
export type ManualPair = components['schemas']['AliorManualPair'];

export async function uploadStatement(file: File): Promise<StatementPreview> {
  const form = new FormData();
  form.set('file', file);
  const { data, error, response } = await apiRequest((api, headers) =>
    api.POST('/api/reconciliation/alior/previews', {
      body: form as unknown as never,
      bodySerializer: () => form,
      headers
    })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Cannot read this statement', response.status);
  return data;
}

export async function clearStatementPreviews(): Promise<number> {
  const { data, error, response } = await apiRequest((api, headers) =>
    api.DELETE('/api/reconciliation/alior/previews', { headers })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Cannot clear statement previews', response.status);
  return data.removed;
}

export async function getStatement(previewId: string): Promise<StatementPreview> {
  const { data, error, response } = await apiRequest((api, headers) =>
    api.GET('/api/reconciliation/alior/previews/{preview_id}', {
      params: { path: { preview_id: previewId } },
      headers
    })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Statement preview unavailable', response.status);
  return data;
}

export async function getComparison(
  previewId: string,
  accountId?: number,
  manualPairs: ManualPair[] = []
): Promise<AliorReview> {
  const { data, error, response } = await apiRequest((api, headers) =>
    accountId !== undefined && manualPairs.length
      ? api.POST('/api/reconciliation/alior/previews/{preview_id}/comparison', {
          params: { path: { preview_id: previewId } },
          body: { account_id: accountId, manual_pairs: manualPairs },
          headers
        })
      : api.GET('/api/reconciliation/alior/previews/{preview_id}/comparison', {
          params: { path: { preview_id: previewId }, query: { account_id: accountId } },
          headers
        })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Cannot compare with Firefly', response.status);
  return data;
}

export async function getDailyBalances(
  previewId: string,
  accountId: number,
  month: string,
  signal: AbortSignal
): Promise<MonthlyBalances> {
  const { data, error, response } = await apiRequest((api, headers) =>
    api.GET('/api/reconciliation/alior/previews/{preview_id}/daily-balances', {
      params: { path: { preview_id: previewId }, query: { account_id: accountId, month } },
      headers,
      signal
    })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Cannot load daily balances', response.status);
  return data;
}

export async function repairOwnTransfer(previewId: string, action: OwnTransferAction) {
  const { data, error, response } = await apiRequest((api, headers) =>
    api.POST('/api/reconciliation/alior/previews/{preview_id}/own-transfers', {
      params: { path: { preview_id: previewId } },
      body: action,
      headers
    })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Cannot verify the transfer repair', response.status);
  return data;
}

export async function applyCorrections(
  previewId: string,
  accountId: number,
  selections: CorrectionSelection[],
  progressId?: string,
  manualPairs: ManualPair[] = []
) {
  const { data, error, response } = await apiRequest((api, headers) =>
    api.POST('/api/reconciliation/alior/previews/{preview_id}/corrections', {
      params: { path: { preview_id: previewId } },
      body: {
        account_id: accountId,
        selections,
        ...(manualPairs.length ? { manual_pairs: manualPairs } : {})
      },
      headers: { ...headers, ...(progressId ? { 'X-Progress-ID': progressId } : {}) }
    })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Cannot verify the selected corrections', response.status);
  return data;
}

export async function getCorrectionProgress(previewId: string, progressId: string) {
  const { data, error, response } = await apiRequest((api, headers) =>
    api.GET('/api/reconciliation/alior/previews/{preview_id}/corrections/progress/{progress_id}', {
      params: { path: { preview_id: previewId, progress_id: progressId } },
      headers
    })
  );
  if (!response.ok || !data)
    throw normalizeApiError(error, 'Cannot load correction progress', response.status);
  return data;
}
