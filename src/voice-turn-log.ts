/**
 * What the voice session does with the turns a turn.end brings: each new spoken line, cleaned, goes to the
 * console, the session record, the live transcript and, for the user's own words, to the relay agent.
 */
import type { ConversationItem } from 'bodhi-realtime-agent';
import { cleanVaultTurns, turnCleaner, type Conversation, type TurnCleaner } from './vault-set-clean.js';

export interface VoiceTurnLogOptions {
	/** The live conversation. */
	items: () => readonly ConversationItem[];
	/** How many of its items were handled; a summary or a clear moves it. */
	cursor: { index: number };
	/** One spoken line, cleaned: `role` as in the conversation. */
	line: (role: 'user' | 'assistant', said: string) => void;
	/** The user's own words, cleaned; not the runtime's `[System:` prompts. */
	onUserTurn: (said: string) => void;
	clean?: TurnCleaner;
}

/** For the voice library's `log`: its lines without what was said, which it quotes as text="…" and live="…" shadow="…". */
export function sessionLog(line: string): void {
	console.log(line.replace(/\b(text|live)="[\s\S]*"/, '$1="…"'));
}

/** Two transcriptions of one user turn, for the console: neither is shown when either holds something to clean. */
export function heardOtherwise(items: Conversation['items'], live: string, shadow: string): string {
	const at = items.findLastIndex((i) => i?.role === 'user' && i.content?.trim() === live.trim());
	const before = at < 0 ? items : items.slice(0, at);
	const asSaid = (turn: Conversation['items'][number]) => cleanVaultTurns([...before, turn], undefined, items).texts.at(-1) === turn.content;
	return asSaid(items[at] ?? { role: 'user', content: live }) && asSaid({ role: 'user', content: shadow })
		? `live="${live}" shadow="${shadow}"` : '[words withheld]';
}

/** The turn.end handler: every item after the cursor once, in order. `callOver`: the user hung up for good. */
export function createVoiceTurnLog(opts: VoiceTurnLogOptions): { (): void; callOver(conversation: Conversation): void } {
	const clean = opts.clean ?? turnCleaner();
	return Object.assign(() => {
		const items = opts.items();
		const fresh = items.slice(opts.cursor.index);
		const cleaned = clean(fresh);
		for (const [n, item] of fresh.entries()) {
			if (item?.role !== 'user' && item?.role !== 'assistant') continue;
			opts.line(item.role, cleaned[n]);
			// Injected system prompts carry role='user' too; they are not speech and must not unlock end_session.
			if (item.role === 'user' && cleaned[n] && !cleaned[n].startsWith('[System:')) opts.onUserTurn(cleaned[n]);
		}
		opts.cursor.index = items.length;
	}, { callOver: clean.callOver });
}
