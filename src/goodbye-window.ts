/**
 * The words said while a goodbye closes the session. They are logged as after-end and swept from
 * the live context. Speech still untranscribed when the client closes can have its transcript
 * arrive only after the next client connected: that one transcript, if it comes before any new
 * speech and within LATE_TRANSCRIPT_MS of the connect, makes its turn belong to the closed session.
 */

/** How long a goodbye's close waits, at most, for words still being said. */
export const GOODBYE_SPEECH_WAIT_MS = 2_500;
/** How long after the next connect a transcript still counts as one of the closed session's. */
export const LATE_TRANSCRIPT_MS = 30_000;

export interface GoodbyeWindow {
	/** A goodbye was recognized (either path). */
	goodbye(): void;
	speechStarted(): void;
	speechEnded(): void;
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
	let carry = false;
	let connectedAt: number | undefined;
	let freshSpeech = false;
	let late = false;
	const closeAll = () => { open = false; carry = false; connectedAt = undefined; freshSpeech = false; late = false; };
	const waiting = () => carry && connectedAt !== undefined && !freshSpeech && clock() - connectedAt <= LATE_TRANSCRIPT_MS;
	const belongs = () => open && (!carry || connectedAt === undefined || late);
	return {
		goodbye() { closeAll(); open = true; pending = speaking; },
		speechStarted() {
			speaking = true; pending = true;
			if (carry && connectedAt !== undefined) freshSpeech = true;
		},
		speechEnded() { speaking = false; },
		transcriptArrived() { if (waiting()) late = true; },
		turnEnded() {
			const mine = belongs();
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

/** The close may go ahead: no words outstanding, or the wait is over however long the person keeps talking. */
export function mayCloseNow(win: Pick<GoodbyeWindow, 'speechPending'>, now: number, closeAt: number): boolean {
	return !win.speechPending() || now >= closeAt + GOODBYE_SPEECH_WAIT_MS;
}
