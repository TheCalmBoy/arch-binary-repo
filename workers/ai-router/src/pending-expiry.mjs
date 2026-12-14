// A request that may have been billed parks its account until the next usage
// snapshot shows the spend. When the provider never reports it (a deadline, a
// connection that died before the call), nothing advances the counter and the
// account stays parked until the UTC day rolls over. Expire the doubt instead.
export const PENDING_EXPIRY_MS = 45 * 60 * 1000;

export function isPendingExpired(account, now, expiry = PENDING_EXPIRY_MS) {
  if (!account || account.pending_baseline == null || account.pending_since == null) {
    return false;
  }
  return now - account.pending_since > expiry;
}
