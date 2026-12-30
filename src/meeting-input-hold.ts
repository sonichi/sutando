/**
 * In meeting mode bodhi runs the session in transcription mode: the voice model must not
 * speak. bodhi's own injectText already refuses to send then, but text written straight to
 * the Gemini transport bypasses that check and the model answers it aloud. Every direct
 * transport write checks this first.
 */
export function meetingHoldsModel(session: unknown): boolean {
	const s = session as { getTranscriptionMode?: () => string } | null | undefined;
	return typeof s?.getTranscriptionMode === 'function' && s.getTranscriptionMode() === 'transcription';
}

interface WatchedSession {
	setTranscriptionMode(mode: 'agent' | 'transcription'): Promise<void>;
	eventBus: { subscribe(event: 'session.transcription_mode_changed', fn: (e: { mode: string }) => void): unknown };
	conversationContext: { items: readonly object[] };
	transcriptManager?: { flush(): void };
}

export interface MeetingWatch {
	/** A meeting is being transcribed: from the request to switch into the mode until the session is fully back in agent mode. */
	transcribing(): boolean;
	/** The item was added to the conversation while a meeting was being transcribed. */
	during(item: { timestamp: number }): boolean;
}

/** Follows the session's meetings. Words still waiting to become a line are committed at both ends, on the side they came. */
export function watchMeetings(session: WatchedSession, now: () => number = Date.now): MeetingWatch {
	const meetings: Array<{ from: number; to: number; before: WeakSet<object>; atEnd: WeakSet<object> }> = [];
	const running = () => meetings.at(-1)?.to === Infinity;
	/** The items present at an end settle a line added in that same millisecond. */
	const present = () => {
		try { session.transcriptManager?.flush(); } catch { /* the lines already committed still count */ }
		return new WeakSet<object>(session.conversationContext.items);
	};
	const begin = () => {
		const meeting = { before: present(), from: now(), to: Infinity, atEnd: new WeakSet<object>() };
		meetings.push(meeting);
		return meeting;
	};
	const change = session.setTranscriptionMode.bind(session);
	// The mode is on from the request; its event comes only once transcription has started.
	session.setTranscriptionMode = async (mode) => {
		const started = mode === 'transcription' && !running() ? begin() : undefined;
		try {
			await change(mode);
		} catch (err) {
			// No meeting took place: the session is back in agent mode, and the lines since count as usual.
			if (started) meetings.splice(meetings.indexOf(started), 1);
			throw err;
		}
	};
	session.eventBus.subscribe('session.transcription_mode_changed', ({ mode }) => {
		if ((mode === 'transcription') === running()) return;
		if (mode === 'transcription') begin();
		else Object.assign(meetings[meetings.length - 1], { atEnd: present(), to: now() });
	});
	return {
		// bodhi reports agent mode while it is still stopping; its event comes when that is done.
		transcribing: () => running() || meetingHoldsModel(session),
		during: (item) => meetings.some((m) => item.timestamp >= m.from && !m.before.has(item)
			&& (item.timestamp < m.to || (item.timestamp === m.to && m.atEnd.has(item)))),
	};
}

interface ReplayingSession {
	conversationContext: { items: readonly { timestamp: number }[]; toReplayContent(...a: unknown[]): unknown };
	injectRecentContext?(...a: unknown[]): unknown;
}

/** What the session gives a fresh connection of its conversation leaves out the lines from a meeting; the conversation keeps them. */
export function replayWithoutMeetings(session: ReplayingSession, watch: Pick<MeetingWatch, 'during'>): void {
	const ctx = session.conversationContext;
	const view = () => Object.create(ctx, { _items: { value: ctx.items.filter((i) => !watch.during(i)) } });
	const replay = ctx.toReplayContent;
	ctx.toReplayContent = (...a) => replay.apply(view(), a);
	const recent = session.injectRecentContext;
	if (recent) session.injectRecentContext = (...a) => recent.apply(Object.create(session, { conversationContext: { value: view() } }), a);
}

export interface SwitchBackHold {
	/** The model itself switched back to active mode: its next calls are held. */
	modelSwitched(): void;
	/** The person confirmed by a way of their own (typed words, the menu, the phrase the transcriber hears), or a new call began. */
	release(): void;
	/** Speech started, or a transcript arrived: it counts once a turn has ended after the switch. */
	heard(): void;
	turnEnded(): void;
	/** Every call is held. */
	holding(): boolean;
	/** Outward calls are held, and a task for the core carries the note. */
	unconfirmed(): boolean;
}

/** After the model's own switch back: every call waits for the next request, an outward one for the person's confirmation. */
export function createSwitchBackHold(transcribing: () => boolean): SwitchBackHold {
	let held = false;
	let turnOver = false;
	let unconfirmed = false;
	return {
		modelSwitched() { held = true; turnOver = false; unconfirmed = true; },
		release() { held = false; unconfirmed = false; },
		heard() { if (turnOver) held = false; },
		turnEnded() { if (held && !transcribing()) turnOver = true; },
		holding: () => held,
		unconfirmed: () => unconfirmed,
	};
}
