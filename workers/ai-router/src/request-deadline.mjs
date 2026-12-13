export const REQUEST_DEADLINE_MS = 105_000;
export const MODEL_ATTEMPT_MAX_MS = 45_000;
export const ANALYTICS_SCAN_MAX_MS = 25_000;
export const ANALYTICS_BATCH_MAX_MS = 12_000;
export const RESPONSE_RESERVE_MS = 10_000;

export function modelAttemptTimeoutMs(deadlineAt, now = Date.now) {
  const availableMs = Math.floor(deadlineAt - now() - RESPONSE_RESERVE_MS);
  if (availableMs <= 0) return 0;

  return Math.min(MODEL_ATTEMPT_MAX_MS, availableMs);
}

export function analyticsBatchBudgetMs(deadlineAt, remainingBatches, now = Date.now) {
  if (!Number.isInteger(remainingBatches) || remainingBatches <= 0) return 0;

  const availableMs = Math.floor(deadlineAt - now());
  if (availableMs <= 0) return 0;

  return Math.min(ANALYTICS_BATCH_MAX_MS, Math.floor(availableMs / remainingBatches));
}
