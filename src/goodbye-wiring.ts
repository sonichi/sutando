/**
 * A goodbye window (goodbye-window.ts) wired to a voice session's own events, in the order the session
 * needs: call it right after the session is built (so bodhi's history writer, subscribed in the
 * constructor, sees each turn.end first) and before the handler that logs the turn's items.
 */
import { claimTurnItems, type GoodbyeWindow } from './goodbye-window.js';
import { fromClient, type SpeechEvent } from './relay-agent.js';

export interface GoodbyeWiringDeps {
	win: GoodbyeWindow;
	/** Items said while a goodbye closed the session; the log store reads it when it writes. */
	closingItems: WeakSet<object>;
	itemsClear: { cursor: { index: number }; clear(reason: string): number };
}

interface WirableSession {
	eventBus: { subscribe(event: string, fn: (e?: SpeechEvent) => void): unknown };
	conversationContext: { items: readonly object[] };
	transport?: { onInputTranscription?: (text: string) => void };
}

export function wireGoodbye(session: WirableSession, d: GoodbyeWiringDeps): void {
	// Only the client's own microphone detection counts: the Gemini transport sends a provider start with every transcription chunk and never an end.
	session.eventBus.subscribe('speech.user_started', (e) => { if (fromClient(e)) d.win.speechStarted(); });
	session.eventBus.subscribe('speech.user_ended', (e) => { if (fromClient(e)) d.win.speechEnded(); });
	session.eventBus.subscribe('speech.user_aborted', (e) => { if (fromClient(e)) d.win.speechAborted(); });
	// The transcript is noticed when it arrives, not when its turn ends.
	const heard = session.transport?.onInputTranscription;
	if (session.transport && typeof heard === 'function') session.transport.onInputTranscription = (text) => { d.win.transcriptArrived(); heard(text); };
	session.eventBus.subscribe('turn.end', () => {
		const items = session.conversationContext.items;
		if (claimTurnItems(d.win, items, d.itemsClear.cursor.index, d.closingItems) && Array.isArray(items) && items.length > 0) {
			// Keep clearing so bodhi's reconnect replay has nothing of the closed session to inject.
			d.itemsClear.clear('session-ending-turn-end');
		}
	});
}

/** A client connects: one that comes while a goodbye still closes starts from an empty context. */
export function goodbyeClientConnecting(d: Pick<GoodbyeWiringDeps, 'win' | 'itemsClear'>): void {
	if (d.win.ending()) d.itemsClear.clear('goodbye-before-connect');
	d.win.clientConnected();
}
