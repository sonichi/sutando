/**
 * The words said while a goodbye closes the session. They are logged as after-end and swept from
 * the live context. Speech still untranscribed when the client closes can have its transcript
 * arrive only after the next client connected: that one transcript, if it comes before any new
 * speech and within LATE_TRANSCRIPT_MS of the connect, makes its turn belong to the closed session.
 */

/** How long a goodbye's close waits, at most, for words still being said. */
export const GOODBYE_SPEECH_WAIT_MS = 2_500;
/** How long after the next connect a transcript still counts as one of the closed session's. */
export const LATE_TRANSCRIPT_MS = 5_000;

/** How long after the first refusal in the window the close waits, at most, for the answer to it. */
export const REFUSAL_ANSWER_WAIT_MS = 6_000;
/** How long after that first refusal the close waits, at most, for speech the client is still playing: it arrives faster than it plays, and the close stops it. */
export const ANSWER_PLAY_WAIT_MS = 14_000;
/** Added to the speech's own length: it starts to play a little after it is sent. */
export const PLAY_MARGIN_MS = 500;

export interface GoodbyeWindow {
	/** A tool was refused in the window: the close waits for the answer to it (the next turn's end), within the cap. */
	refused(now: number, queued?: boolean): void;
	/** `queued`: a sentence about it waits behind the turn being spoken; the turn ends before `delivered` do not answer it. */
	delivered(): void;
	/** The check that held the close sent nothing: its hold ends; one of another request, or a sentence owed, stays. */
	released(): void;
	/** A request is being handed to the core in the window: the close waits for `refused` (what to say about it is known), within the same cap. */
	handingOver(now: number): void;
	/** `ms` of the assistant's speech went to the client, which plays it after what it already has. */
	speechSent(ms: number): void;
	/** The client dropped the speech it had not played. */
	speechDropped(): void;
	/** The close is waiting for the answer to a refusal or for its speech to be played, or for a request to be handed over. */
	holdClose(now: number): boolean;
	/** A goodbye was recognized (either path). */
	goodbye(): void;
	speechStarted(): void;
	speechEnded(): void;
	/** The speech was dropped (a short noise): it never ends, and leaves no words outstanding. */
	speechAborted(): void;
	/** A transcript of the user's words arrived (when it arrives, not when its turn ends). */
	transcriptArrived(): void;
	/** A turn finished; true when its items belong to the closed session. Advances the window. */
	turnEnded(): boolean;
	clientClosed(): void;
	clientConnected(): void;
	/** Gate/session reset: the window stays open only while a late transcript can still come. */
	reset(): void;
	/** True when a turn ending now belongs to the closed session. */
	ending(): boolean;
	/** User speech is in progress or finished without its turn having ended. */
	speechPending(): boolean;
}

export function createGoodbyeWindow(clock: () => number = Date.now): GoodbyeWindow {
	let open = false;
	let speaking = false;
	let pending = false;
	let pendingBefore = false;
	let freshBefore = false;
	let carry = false;
	let connectedAt: number | undefined;
	let freshSpeech = false;
	let late = false;
	let refusedAt: number | undefined;
	let answered = false;
	let handing = 0; // requests on their way to the core
	let owed = false;
	let undelivered = false;
	let playedAt = 0; // when the client has played all speech sent so far
	const clearHold = () => { refusedAt = undefined; answered = false; handing = 0; owed = false; undelivered = false; };
	const closeAll = () => { open = false; carry = false; connectedAt = undefined; freshSpeech = false; late = false; clearHold(); };
	const waiting = () => carry && connectedAt !== undefined && !freshSpeech && clock() - connectedAt <= LATE_TRANSCRIPT_MS;
	const belongs = () => open && (!carry || connectedAt === undefined || late);
	return {
		refused(now, queued = false) { if (!open) return; refusedAt ??= now; answered = false; if (queued && handing > 0) handing--; owed = true; undelivered = queued; },
		delivered() { undelivered = false; },
		released() { if (handing > 0) handing--; },
		handingOver(now) { if (!open) return; refusedAt ??= now; handing++; },
		speechSent(ms) { playedAt = Math.max(playedAt, clock()) + ms; },
		speechDropped() { playedAt = 0; },
		holdClose(now) {
			if (refusedAt === undefined) return false;
			const waiting = (handing > 0 || (owed && !answered)) && now < refusedAt + REFUSAL_ANSWER_WAIT_MS;
			return waiting || (owed && now < Math.min(playedAt + PLAY_MARGIN_MS, refusedAt + ANSWER_PLAY_WAIT_MS));
		},
		goodbye() {
			const held = open ? { refusedAt, answered, handing, owed, undelivered } : undefined;
			closeAll(); open = true; pending = speaking;
			if (held) ({ refusedAt, answered, handing, owed, undelivered } = held);
		},
		speechStarted() {
			if (!speaking) { pendingBefore = pending; freshBefore = freshSpeech; }
			speaking = true; pending = true;
			if (carry && connectedAt !== undefined) freshSpeech = true;
		},
		speechEnded() { speaking = false; },
		speechAborted() { if (speaking) { speaking = false; pending = pendingBefore; freshSpeech = freshBefore; } },
		transcriptArrived() { if (waiting()) late = true; },
		turnEnded() {
			const mine = belongs();
			if (!undelivered) answered = true;
			if (!speaking) pending = false;
			if (open && carry && connectedAt !== undefined && (late || !waiting())) closeAll();
			return mine;
		},
		clientClosed() { if (open) carry = pending || speaking; },
		clientConnected() { if (carry && connectedAt === undefined) connectedAt = clock(); },
		reset() { if (open && !(carry && (connectedAt === undefined || waiting()))) closeAll(); },
		ending: belongs,
		speechPending: () => speaking || pending,
	};
}

/**
 * A turn ended: the items it added (from `from`) are marked in `closing` when they belong to the closed
 * session. The history writer queues its write after this runs, so the store looks the mark up per item.
 */
export function claimTurnItems(win: Pick<GoodbyeWindow, 'turnEnded'>, items: readonly object[], from: number, closing: WeakSet<object>): boolean {
	const mine = win.turnEnded();
	if (mine) for (const item of items.slice(from)) closing.add(item);
	return mine;
}

export interface GoodbyeCloseDeps {
	win: Pick<GoodbyeWindow, 'speechPending' | 'holdClose'>;
	/** The client attached now (none: null). A close started for one client must not hit another. */
	client(): unknown;
	now(): number;
	after(ms: number, fn: () => void): void;
	/** Closes the client the goodbye was said to. */
	close(): void;
}

/** The close of a goodbye's client: after `delayMs`, later while words are pending (bounded), never for another client. */
export function scheduleGoodbyeClose(d: GoodbyeCloseDeps, delayMs = 3_000, pollMs = 250): void {
	const forClient = d.client();
	const closeAt = d.now() + delayMs;
	const run = () => {
		const attached = d.client();
		if (attached && attached !== forClient) return;
		if (!mayCloseNow(d.win, d.now(), closeAt)) { d.after(pollMs, run); return; }
		d.close();
	};
	d.after(delayMs, run);
}

/** The close may go ahead: no words outstanding, or the wait is over however long the person keeps talking. */
export function mayCloseNow(win: Pick<GoodbyeWindow, 'speechPending' | 'holdClose'>, now: number, closeAt: number): boolean {
	return (!win.speechPending() || now >= closeAt + GOODBYE_SPEECH_WAIT_MS) && !win.holdClose(now);
}
