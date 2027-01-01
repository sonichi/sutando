/**
 * A goodbye window (goodbye-window.ts) wired to a voice session. Words reach bodhi's history writer on four
 * paths: a turn's end, a clear (`resetConversationContext` flushes first), a transfer and the session's
 * close. The writer queues its write after the event that triggered it, so items marked while that event is
 * being dispatched are marked in time. Every path goes through `handOver`: flush the waiting transcript, then
 * mark, in this order; the clear (or the writer's own flush) comes after. Call `wireGoodbye` right after the
 * session is built (the writer subscribes in its constructor) and before the handler that logs the turn.
 */
import { claimTurnItems, type GoodbyeWindow } from './goodbye-window.js';
import { fromClient, type SpeechEvent } from './relay-agent.js';

export interface GoodbyeWiringDeps {
	win: GoodbyeWindow;
	/** Items said while a goodbye closed the session; the log store reads it when it writes. */
	closingItems: WeakSet<object>;
	itemsClear: { cursor: { index: number }; clear(reason: string): number };
	/** Runs at each turn's end after the window has seen it: a sentence sent here is answered by the next turn, not this one. */
	afterTurnEnd?: () => void;
}

interface WirableSession {
	eventBus: { subscribe(event: string, fn: (e?: SpeechEvent) => void): unknown };
	conversationContext: { items: readonly object[] };
	transport?: { onInputTranscription?: (text: string) => void };
	transcriptManager?: { flush(): void };
	handleAudioOutput?: (data: string) => void;
}

export interface GoodbyeWiring {
	/** Before words are handed over by a clear or a close: flush the waiting transcript, mark what belongs to a closed session. */
	handOver(): void;
}

export function wireGoodbye(session: WirableSession, d: GoodbyeWiringDeps): GoodbyeWiring {
	const markFromCursor = () => { for (const item of session.conversationContext.items.slice(d.itemsClear.cursor.index)) d.closingItems.add(item); };
	const handOver = () => {
		try { session.transcriptManager?.flush(); } catch { /* the words already committed are still marked */ }
		if (d.win.ending()) markFromCursor();
	};
	// Only the client's own microphone detection counts: the Gemini transport sends a provider start with every transcription chunk and never an end.
	session.eventBus.subscribe('speech.user_started', (e) => { if (fromClient(e)) d.win.speechStarted(); });
	session.eventBus.subscribe('speech.user_ended', (e) => { if (fromClient(e)) d.win.speechEnded(); });
	session.eventBus.subscribe('speech.user_aborted', (e) => { if (fromClient(e)) d.win.speechAborted(); });
	// The transcript is noticed when it arrives, not when its turn ends.
	const heard = session.transport?.onInputTranscription;
	if (session.transport && typeof heard === 'function') session.transport.onInputTranscription = (text) => { d.win.transcriptArrived(); heard(text); };
	// Speech on its way to the client: base64 of 24 kHz, 16-bit mono, so 48 bytes play for a millisecond.
	const speak = session.handleAudioOutput;
	if (typeof speak === 'function') session.handleAudioOutput = (data) => { speak.call(session, data); d.win.speechSent(Buffer.byteLength(data, 'base64') / 48); };
	session.eventBus.subscribe('turn.interrupted', () => d.win.speechDropped());
	// A turn's end: the window advances and the turn's items are marked; a turn of the closed session is swept.
	session.eventBus.subscribe('turn.end', () => {
		const items = session.conversationContext.items;
		try {
			if (claimTurnItems(d.win, items, d.itemsClear.cursor.index, d.closingItems) && Array.isArray(items) && items.length > 0) {
				// Keep clearing so bodhi's reconnect replay has nothing of the closed session to inject.
				d.itemsClear.clear('session-ending-turn-end');
			}
		} finally { d.afterTurnEnd?.(); }
	});
	// The other two paths bodhi hands items over on, without a clear of ours: a transfer and the close.
	session.eventBus.subscribe('agent.transfer', handOver);
	session.eventBus.subscribe('session.close', handOver);
	return { handOver };
}

/** A client connects: one that comes while a goodbye still closes starts from an empty context. */
export function goodbyeClientConnecting(d: Pick<GoodbyeWiringDeps, 'win' | 'itemsClear'>): void {
	if (d.win.ending()) d.itemsClear.clear('goodbye-before-connect');
	d.win.clientConnected();
}
