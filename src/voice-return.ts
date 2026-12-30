/**
 * What the voice agent does when a person comes back to a conversation that goes on. After a real break it
 * gives one short sign that it is there; after a blip nothing is sent to the model at all. This module owns the limit, the
 * sentence and the moment: bodhi greets a client only when it attaches to a live upstream, so an upstream
 * that is dialed again for the client (parked, lost, reconnecting) is greeted here once it is live.
 */
import { fromClient, type SpeechEvent } from './relay-agent.js';

/** Away for less than this is a blip: nothing is said. */
export const RETURN_SIGN_AFTER_S = 10;
export const RETURN_SIGN = "I'm here, go on.";
export const RETURN_SIGN_PROMPT =
	`[Now say only this, in the language the user spoke last: "${RETURN_SIGN}" — nothing else, nothing about the history above — and then stop and wait for input.]`;
/** Speech is only detected on a live upstream: the person gets this long to start talking before the sign. */
export const LISTEN_FIRST_MS = 700;

/** Whether a person who was away this long gets the sign. Unknown (null) counts as away. */
export const signsReturn = (awaySeconds: number | null): boolean => awaySeconds === null || awaySeconds >= RETURN_SIGN_AFTER_S;

/** The parts of bodhi's VoiceSession used here; all but the bus, the state and the context are private there. */
export interface ReturnSession {
	eventBus: { subscribe(event: string, fn: (e?: never) => void): () => void };
	sessionManager: { state: string };
	conversationContext: { items: ReadonlyArray<{ role?: string }> };
	/** The user's words that arrived but are not an item yet. */
	transcriptManager?: { inputBuffer?: string };
	/** The latest turn: marked when the model starts its answer, finalized when that ends or is lost. */
	turns?: { current?: { _startPublished?: boolean; isFinalized?: boolean } | null };
	clientConnectionGeneration: number;
	maybeSendGreetingForClient(generation: number): void;
}

export interface VoiceReturnDeps {
	/** An earlier conversation goes on (it was not ended with a goodbye). */
	conversationGoesOn(): boolean;
	/** Nothing may be spoken now: a meeting or a presentation. */
	mustStayQuiet(): boolean;
	/** The model has something else to say already, such as a finished task's result. */
	modelIsBusy(): boolean;
	/** Used when no client left this process, such as after a restart. */
	secondsSinceLastTurn(): number | null;
	now?(): number;
	listenFirstMs?: number;
	log?(message: string): void;
}

export interface VoiceReturn {
	/** For bodhi's `suppressClientAutoActions`: true only while a returning client attaches. */
	holdsAutoGreeting(): boolean;
	/** How long the attached client was away; null when unknown. */
	secondsAway(): number | null;
	clientDisconnected(): void;
	/** Runs bodhi's own attach, then gives the greeting it leaves out. */
	clientConnecting(session: ReturnSession, attach: () => void): void;
}

export function createVoiceReturn(d: VoiceReturnDeps): VoiceReturn {
	const now = d.now ?? Date.now;
	let attachedBefore = false;
	let leftAt: number | null = null;
	let away: number | null = null;
	let holding = false;
	let stop = () => {};

	/** Greets the client once, when the upstream is live and nobody has begun to speak or type. */
	function greetWhenLive(session: ReturnSession, generation: number, listenMs: number): void {
		const lastItem = () => session.conversationContext.items.filter((i) => i.role === 'user').at(-1);
		const buffered = () => session.transcriptManager?.inputBuffer ?? '';
		const itemBefore = lastItem(), bufferedBefore = buffered();
		let timer: ReturnType<typeof setTimeout> | undefined;
		let speaking = false;
		const offs: Array<() => void> = [];
		stop = () => { clearTimeout(timer); for (const off of offs.splice(0)) off(); };
		const skip = (why: string) => { stop(); d.log?.(`[VoiceReturn] no greeting: ${why}`); };
		const listen = () => {
			clearTimeout(timer);
			if (speaking) return;
			timer = setTimeout(() => {
				if (session.sessionManager.state !== 'ACTIVE') return;
				if (d.modelIsBusy()) return skip('a result is being said');
				const turn = session.turns?.current;
				if (turn?._startPublished && !turn.isFinalized) return skip('an answer is still being said');
				if (lastItem() !== itemBefore || buffered() !== bufferedBefore) return skip('the user already wrote or spoke');
				stop();
				// Does nothing when this client was greeted already or has left.
				session.maybeSendGreetingForClient(generation);
			}, listenMs);
			timer.unref?.();
		};
		offs.push(
			session.eventBus.subscribe('speech.user_started', (e?: SpeechEvent) => { if (fromClient(e)) { speaking = true; clearTimeout(timer); } }),
			session.eventBus.subscribe('speech.user_ended', (e?: SpeechEvent) => { if (fromClient(e)) skip('the user spoke first'); }),
			// A noise, not speech: listen again.
			session.eventBus.subscribe('speech.user_aborted', (e?: SpeechEvent) => { if (fromClient(e)) { speaking = false; listen(); } }),
			session.eventBus.subscribe('response.first_audio', () => skip('the model is already speaking')),
			session.eventBus.subscribe('session.stateChange', (e?: { toState?: string }) => {
				if (e?.toState === 'ACTIVE') listen();
			}),
		);
		if (session.sessionManager.state === 'ACTIVE') listen();
	}

	return {
		holdsAutoGreeting: () => holding,
		secondsAway: () => away,
		clientDisconnected() { stop(); leftAt = now(); },
		clientConnecting(session, attach) {
			stop();
			away = leftAt !== null ? (now() - leftAt) / 1000 : attachedBefore ? 0 : d.secondsSinceLastTurn();
			attachedBefore = true;
			leftAt = null;
			const goesOn = d.conversationGoesOn();
			const live = session.sessionManager.state === 'ACTIVE';
			// After a restart the greeting is what tells the model the earlier conversation: it cannot be left out,
			// so nothing is waited for.
			const remembered = session.conversationContext.items.length > 0;
			const greets = !d.mustStayQuiet() && (goesOn ? signsReturn(away) : !live);
			// The model answers a note that asks for silence, so a return it remembers gets no greeting from bodhi:
			// a blip, a meeting or a presentation is sent nothing, and the sign listens first.
			holding = live && remembered && goesOn;
			try { attach(); } finally { holding = false; }
			if (greets) greetWhenLive(session, session.clientConnectionGeneration, remembered ? d.listenFirstMs ?? LISTEN_FIRST_MS : 0);
		},
	};
}
