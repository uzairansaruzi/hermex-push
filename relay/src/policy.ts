import type { Device, NotificationEvent, PushEvent, ProgressEvent } from './contract';

/** `hold` is how many seconds APNs may store the banner while the phone is offline. */
export type Delivery =
  | { type: 'none' }
  | { type: 'activity' }
  | { type: 'banner'; interruption: 'active' | 'time-sensitive'; collapseId: string; threadId: string; preview: boolean; hold: number };

// Approvals and questions use these only when the plugin does not say how long the host waits (older
// plugins, MCP elicitations); a reply or failure is still news an hour later.
const holds: Record<NotificationEvent['kind'], number> = { approval: 300, clarify: 3600, reply: 3600, turn_error: 3600 };

// The longest APNs stores a push.
const maxHold = 30 * 24 * 60 * 60;

/**
 * When the host stops waiting, from the notify URL's `expires_in` (seconds left, or `unlimited`), on the
 * relay's clock. Anything else counts as not said, so a plugin's alert is never refused over it.
 */
export function hostDeadline(expiresIn: string | null, now: number): number | undefined {
  if (expiresIn === 'unlimited') return now + maxHold;
  return expiresIn && /^\d+$/.test(expiresIn) ? now + Math.min(Number(expiresIn), maxHold) : undefined;
}

/** Only questions and approvals have a host waiting; any other event's `expires_in` is ignored. */
export function hostWaitsOn(event: PushEvent): boolean {
  return event.kind === 'approval' || event.kind === 'clarify';
}

/**
 * All per-device delivery etiquette lives here; no storage, clocks, or network calls.
 * A session's activity replaces its reply and error banners, but approvals and questions
 * still banner: the activity's silent `waiting` update alone would leave the agent blocked unseen.
 * `expires` holds one of those until the host stops waiting, and drops it after. Times are UNIX seconds.
 */
export function deliveryPolicy(event: PushEvent, device: Device, hasActivity: boolean, now: number, expires?: number): Delivery {
  if (event.kind === 'progress') return hasActivity ? { type: 'activity' } : { type: 'none' };
  if (hasActivity && event.kind !== 'approval' && event.kind !== 'clarify') return { type: 'none' };
  const prefs = device.prefs;
  if (event.is_subagent && prefs.mute_subagents) return { type: 'none' };
  if (event.kind === 'reply' && !repliesAllowed(event.session_id, prefs, now)) return { type: 'none' };
  const hold = hostWaitsOn(event) && expires !== undefined ? expires - now : holds[event.kind];
  if (hold <= 0) return { type: 'none' };
  return {
    type: 'banner', interruption: event.kind === 'reply' ? 'active' : 'time-sensitive',
    collapseId: event.collapse_id, threadId: event.thread_id, preview: prefs.previews, hold,
  };
}

/** Replies on, and the session not on screen under an opted-in presence lease (`now` in seconds). */
function repliesAllowed(session: string, prefs: Device['prefs'], now: number) {
  return prefs.replies && !(prefs.presence_suppression && prefs.active_session_id === session && prefs.active_until > now);
}

export type EndAlert = 'complete' | 'failed';

/**
 * Whether a run's end alerts once on its activity, standing in for the banner the activity replaces:
 * `done` follows the reply banner's rules, `failed` the turn-error banner's (only the subagent mute).
 */
export function endAlert(event: ProgressEvent, device: Device, now: number): EndAlert | null {
  if (event.status !== 'done' && event.status !== 'failed') return null;
  if (event.is_subagent && device.prefs.mute_subagents) return null;
  if (event.status === 'failed') return 'failed';
  return repliesAllowed(event.session_id, device.prefs, now) ? 'complete' : null;
}

export interface ActivityTiming { status: ProgressEvent['status']; lastSent: number }
export function activityTiming(event: ProgressEvent, previous: ActivityTiming | undefined, now: number) {
  const statusChanged = !previous || previous.status !== event.status;
  return { send: statusChanged || now - previous.lastSent >= 1000, priority: statusChanged ? '10' : '5' } as const;
}
