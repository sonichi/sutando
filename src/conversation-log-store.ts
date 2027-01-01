/**
 * The voice session's conversation log (conversation.log + the sqlite mirror) as a bodhi
 * ConversationHistoryStore, written like bodhi's own Markdown store: bodhi's history writer calls
 * it asynchronously after each turn, it appends the spoken lines without blocking (fs/promises,
 * sqlite in a worker) on its own serial queue, and a failed write is logged, never thrown. It also
 * orders the session-end boundary marker against the items by time, so a goodbye said before the
 * marker never lands after it.
 */
import { afterEndRole, inMeetingRole } from './conversation-store-after-end.js';
import type { ConversationHistoryStore, ConversationItem, SessionRecord, SessionReport, SessionSummary } from 'bodhi-realtime-agent';

export interface ConversationLogStoreDeps {
	/** Appends one spoken line (conversation.log + sqlite) without blocking. */
	log(role: string, text: string, sessionId: string, at: Date): Promise<void>;
	/** Appends the session-end boundary marker without blocking. */
	boundary(reason: string): Promise<void>;
	/** True for an item said while a goodbye closed the session (decided at its turn's end): it is logged as after-end, after the mark. */
	suppress(item: ConversationItem): boolean;
	/** True for an item added while a meeting was being transcribed: it is logged as such, and not replayed. */
	duringMeeting?(item: ConversationItem): boolean;
	/** Resolves once the history writer has handed over every turn flushed so far (its own queue, ahead of this store's). */
	settled?(): Promise<void>;
}

/** How long a boundary waits for the items said before it, when no later item arrives. */
export const BOUNDARY_WAIT_MS = 1000;

export class ConversationLogStore implements ConversationHistoryStore {
	private tail: Promise<void> = Promise.resolve();
	/** End marks not yet written, oldest first: each keeps its own reason and time. */
	private pending: Array<{ reason: string; at: number; timer: ReturnType<typeof setTimeout> }> = [];

	constructor(private readonly deps: ConversationLogStoreDeps, private readonly boundaryWaitMs = BOUNDARY_WAIT_MS) {}

	async createSession(_session: SessionRecord): Promise<void> {}
	async updateSession(_sessionId: string, _update: Partial<SessionRecord>): Promise<void> {}
	async saveSessionReport(_report: SessionReport): Promise<void> {}

	addItems(sessionId: string, items: ConversationItem[]): Promise<void> {
		return this.chain(async () => {
			for (const item of items) {
				const closing = this.deps.suppress(item);
				while (this.pending[0] && (closing || item.timestamp > this.pending[0].at)) await this.writeBoundary();
				if (item.role !== 'user' && item.role !== 'assistant') continue;
				if (!item.content) continue;
				const role = closing ? afterEndRole(item.role) : this.deps.duringMeeting?.(item) ? inMeetingRole(item.role) : item.role;
				await this.deps.log(role, item.content, sessionId, new Date(item.timestamp));
			}
		});
	}

	/** The session ended at this moment: the marker goes after every item said before it. */
	markBoundary(reason: string): void {
		const at = Date.now();
		const timer = setTimeout(() => { void this.writeBoundaryWhenSettled(at); }, this.boundaryWaitMs);
		timer.unref?.();
		this.pending.push({ reason, at, timer });
	}

	/** Resolves once every write queued so far is done. */
	drain(): Promise<void> {
		return this.tail;
	}

	// Reads are not served from this log: bodhi uses them only to resume a session record.
	async getSession(_sessionId: string): Promise<SessionRecord | null> { return null; }
	async getSessionItems(_sessionId: string): Promise<ConversationItem[]> { return []; }
	async listUserSessions(_userId: string): Promise<SessionSummary[]> { return []; }

	/** The mark goes after the turns the writer still holds, which a slow write can leave behind its timer. */
	private async writeBoundaryWhenSettled(upTo: number): Promise<void> {
		try { await this.deps.settled?.(); } catch { /* the mark is written anyway */ }
		await this.chain(async () => { while (this.pending[0] && this.pending[0].at <= upTo) await this.writeBoundary(); });
	}

	private async writeBoundary(): Promise<void> {
		const mark = this.pending.shift();
		if (!mark) return;
		clearTimeout(mark.timer);
		await this.deps.boundary(mark.reason);
	}

	private chain(fn: () => Promise<void> | void): Promise<void> {
		this.tail = this.tail.then(fn).catch((e) => { console.error('[conversation-log-store] write failed:', e); });
		return this.tail;
	}
}
