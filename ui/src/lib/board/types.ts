// Message envelope types for the 找你 list (CONTRACT.md; docs/plans/2026-12-20-live-board.md).

export type EnvelopeExpects = 'reply' | 'read';
export type EnvelopeWhen = 'blocked' | 'today' | 'whenever';

/** Display tiers of the 找你 list, in display order. */
export type AskTier = EnvelopeWhen | 'read' | 'answered';

export const ASK_TIERS: readonly AskTier[] = [
  'blocked',
  'today',
  'whenever',
  'read',
  'answered',
] as const;

/** One open envelope row returned by `GET /api/inbox/envelopes`. */
export interface EnvelopeRow {
  message_id: string;
  session_id: string;
  session_title: string | null;
  /** The Bot whose lane the Session is in (itself, else nearest ancestor Bot), or null when unknown. */
  lane_bot_handle: string | null;
  /** Set only when the Session IS a Bot's permanent Session. */
  bot_handle: string | null;
  dispatched_by_session_id: string | null;
  dispatched_by_title: string | null;
  subject: string;
  expects: EnvelopeExpects;
  when: EnvelopeWhen;
  created_at: string;
  /** Latest tap or bound reply to that message (display only; row stays open until author closes or owner clears). */
  answered_at: string | null;
  /** Quick-reply button labels carried by the message (at most 8). */
  buttons: string[];
  /** Label already tapped, display only. */
  chosen: string | null;
  /** Server-computed revision for bound answers (E2 contract; optional in fixtures). */
  revision?: string | null;
}

export type AskActionKind = 'answer' | 'dismiss' | 'undo';

export interface AskActionError {
  messageId: string;
  action: AskActionKind;
}

export interface EnvelopesResponse {
  enabled: boolean;
  rows: EnvelopeRow[];
  truncated: boolean;
}

export interface AskGroup {
  tier: AskTier;
  rows: EnvelopeRow[];
}

export interface AskCounts {
  /** Open asks that still want a reply (`expects === 'reply'` and not answered). Drives 「N 件找你」 / 「还有 N 件」. */
  reply: number;
  blocked: number;
  today: number;
  whenever: number;
  /** Open asks only worth a look (`expects === 'read'` and not answered). */
  read: number;
  /** Rows answered by the owner, still open until closed by author or cleared by owner. */
  answered: number;
  /** Total listed rows across all tiers. */
  total: number;
  /** True when the envelope read was truncated, so displayed counts are lower bounds (`N+`). */
  truncated: boolean;
}

export type AskTail =
  | { kind: 'reply'; count: number; truncated: boolean }
  | { kind: 'read'; count: number; truncated: boolean }
  | { kind: 'answered'; count: number; truncated: boolean }
  | null;
