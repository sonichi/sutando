/**
 * The words said while a goodbye closes the session. They are logged as after-end and swept from
 * the live context. Speech still untranscribed when the client closes (the upstream hears no
 * more audio, so its transcript can arrive only after the next client connected) keeps the window
 * open until the first turn after that connect.
 */
export interface GoodbyeWindow {
	/** A goodbye was recognized (either path). */
	goodbye(): void;
	speechStarted(): void;
	speechEnded(): void;
	/** A turn finished; true while its items belong to the closing session. Call before reading `ending()`. */
	turnEnded(): boolean;
	clientClosed(): void;
	clientConnected(): void;
	/** Gate/session reset: the window stays open only for speech still outstanding at close. */
	reset(): void;
	ending(): boolean;
	/** User speech is in progress or finished without its turn having ended. */
	speechPending(): boolean;
}

export function createGoodbyeWindow(): GoodbyeWindow {
	let ending = false;
	let speaking = false;
	let pending = false;
	let carry = false;
	let connectedSince = false;
	return {
		goodbye() { ending = true; carry = false; connectedSince = false; pending = speaking; },
		speechStarted() { speaking = true; pending = true; },
		speechEnded() { speaking = false; },
		turnEnded() {
			const sweep = ending;
			if (!speaking) pending = false;
			if (carry && connectedSince) { ending = false; carry = false; }
			return sweep;
		},
		clientClosed() { if (ending) carry = pending || speaking; },
		clientConnected() { if (carry) connectedSince = true; },
		reset() { if (!carry) ending = false; },
		ending: () => ending,
		speechPending: () => speaking || pending,
	};
}
