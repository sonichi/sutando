/**
 * What the voice session does with the turns a turn.end brings: each new spoken line, cleaned, goes to the
 * console, the session record, the live transcript and, for the user's own words, to the relay agent.
 */
import type { ConversationItem } from 'bodhi-realtime-agent';
import { turnCleaner } from './vault-set-clean.js';

export interface VoiceTurnLogOptions {
	/** The live conversation. */
	items: () => readonly ConversationItem[];
	/** How many of its items were handled; a summary or a clear moves it. */
	cursor: { index: number };
	/** One spoken line, cleaned: `role` as in the conversation. */
	line: (role: 'user' | 'assistant', said: string) => void;
	/** The user's own words, cleaned; not the runtime's `[System:` prompts. */
	onUserTurn: (said: string) => void;
	clean?: ReturnType<typeof turnCleaner>;
}

/** The turn.end handler: every item after the cursor once, in order. */
export function createVoiceTurnLog(opts: VoiceTurnLogOptions): () => void {
	const clean = opts.clean ?? turnCleaner();
	return () => {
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
	};
}
