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
  // A non-finite timestamp can never prove the window is still running;
  // treating it as live would park the account until the day rolls over.
  if (!Number.isFinite(account.pending_since) || !Number.isFinite(now)) return true;
  // >= so the advertised parked_until instant is the instant it unparks.
  return now - account.pending_since >= expiry;
}

/**
 * Decide the pending state after an observation.
 *
 * Kept pure because the caller runs inside a Durable Object: this is the part
 * that can be wrong in a way nobody notices until every account is parked.
 *
 * A stale flight whose spend never showed up keeps the window it already had.
 * Stamping `now` here is what made the expiry unreachable, because a status
 * poll performs a snapshot too. But a window that already cleared (expired,
 * new usage day, or the counter advanced past it) must not be resurrected by
 * the stale-flight branch: that combination is the normal poll-after-a-dead-
 * request sequence, and restoring the old baseline/timestamp re-parks an
 * account whose doubt was already settled.
 */
export function resolvePending({
  previous,
  now,
  staleFlight = false,
  flightObserved = false,
  flightBaseline = 0,
  totalNeurons = 0,
  newUsageDay = false,
} = {}) {
  // state.js first() returns null for a brand-new account; the old
  // `previous = {}` default only covered undefined and crashed first contact.
  const prev = previous && typeof previous === "object" ? previous : {};
  const pendingExpired = isPendingExpired(prev, now);
  const prevBaseline = Number.isFinite(prev.pending_baseline) ? prev.pending_baseline : null;
  let prevSince = Number.isFinite(prev.pending_since) ? prev.pending_since : null;
  if (prevBaseline == null) prevSince = null;
  // Clock skew: a future start would park until future+expiry. Clamp to now
  // so the window is at most one expiry long from this observation.
  if (prevSince != null && Number.isFinite(now) && prevSince > now) prevSince = now;

  let cleared = newUsageDay || pendingExpired || prevBaseline == null;
  let pendingBaseline = cleared ? null : prevBaseline;
  let pendingSince = cleared ? null : prevSince;
  if (pendingBaseline != null && totalNeurons > pendingBaseline) {
    pendingBaseline = null;
    pendingSince = null;
    cleared = true;
  }
  if (staleFlight) {
    if (flightObserved) {
      pendingBaseline = null;
      pendingSince = null;
    } else if (cleared) {
      // The old doubt is settled; this stale flight is a new doubt starting
      // from the flight's own baseline, not the resurrected old window.
      pendingBaseline = Number.isFinite(flightBaseline) ? flightBaseline : 0;
      pendingSince = now;
    } else {
      pendingBaseline = prevBaseline;
      pendingSince = prevSince ?? now;
    }
  }
  return { pendingBaseline, pendingSince, pendingExpired };
}
