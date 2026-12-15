// A request that may have been billed parks its account until the next usage
// snapshot shows the spend. When the provider never reports it (a deadline, a
// connection that died before the call), nothing advances the counter and the
// account stays parked until the UTC day rolls over. Expire the doubt instead.
// Long enough to cover the provider's usage-counter lag, short enough that a
// request that died without billing does not park an account for the day.
export const PENDING_EXPIRY_MS = 3 * 60 * 1000;

export function isPendingExpired(account, now, expiry = PENDING_EXPIRY_MS) {
  if (!account || account.pending_baseline == null || account.pending_since == null) {
    return false;
  }
  return now - account.pending_since > expiry;
}

/**
 * Decide the pending state after an observation.
 *
 * Kept pure because the caller runs inside a Durable Object: this is the part
 * that can be wrong in a way nobody notices until every account is parked.
 *
 * A stale flight whose spend never showed up keeps the window it already had.
 * Stamping `now` here is what made the expiry unreachable, because a status
 * poll performs a snapshot too.
 */
export function resolvePending({
  previous = {},
  now,
  staleFlight = false,
  flightObserved = false,
  flightBaseline = 0,
  totalNeurons = 0,
  newUsageDay = false,
} = {}) {
  const pendingExpired = isPendingExpired(previous, now);
  let pendingBaseline = newUsageDay || pendingExpired ? null : previous.pending_baseline ?? null;
  let pendingSince = newUsageDay || pendingExpired ? null : previous.pending_since ?? null;
  if (pendingBaseline != null && totalNeurons > pendingBaseline) {
    pendingBaseline = null;
    pendingSince = null;
  }
  if (staleFlight) {
    if (flightObserved) {
      pendingBaseline = null;
      pendingSince = null;
    } else {
      pendingBaseline = previous.pending_baseline ?? flightBaseline;
      pendingSince = previous.pending_baseline != null ? previous.pending_since ?? now : now;
    }
  }
  return { pendingBaseline, pendingSince, pendingExpired };
}
