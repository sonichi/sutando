// Run: npx tsx --test --test-force-exit tests/goodbye-refusal-hold.test.ts
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { createGoodbyeWindow, mayCloseNow, scheduleGoodbyeClose, ANSWER_PLAY_WAIT_MS, REFUSAL_ANSWER_WAIT_MS } from '../src/goodbye-window.js';
import { wireGoodbye } from '../src/goodbye-wiring.js';
import { createAskDelivery } from '../src/relay-agent.js';

/** A close started at t=0 for a goodbye said at t=0; the clock only moves when the test says so. */
function closing() {
	let t = 0;
	const timers: Array<{ at: number; fn: () => void }> = [];
	let closedAt: number | undefined;
	const win = createGoodbyeWindow(() => t);
	win.goodbye();
	scheduleGoodbyeClose({
		win, client: () => 'c', now: () => t,
		after: (ms, fn) => { timers.push({ at: t + ms, fn }); },
		close: () => { closedAt = t; },
	});
	/** Moves time to `to`, running due timers in order. */
	const advance = (to: number) => {
		for (;;) {
			timers.sort((a, b) => a.at - b.at);
			const next = timers[0];
			if (!next || next.at > to) break;
			timers.shift(); t = next.at; next.fn();
		}
		t = to;
	};
	return { win, advance, closedAt: () => closedAt, now: () => t };
}

describe('the close of a goodbye after a refused tool', () => {
	it('without a refusal the close comes at the usual time', () => {
		const c = closing();
		c.advance(2_999);
		assert.equal(c.closedAt(), undefined);
		c.advance(3_000);
		assert.equal(c.closedAt(), 3_000);
	});

	it('waits for the answer to the refusal, then closes', () => {
		const c = closing();
		c.advance(2_000);
		c.win.refused(c.now());
		c.advance(3_500);
		assert.equal(c.closedAt(), undefined, 'the answer is still being said');
		c.advance(4_000);
		c.win.turnEnded();
		c.advance(4_250);
		assert.equal(c.closedAt(), 4_250);
	});

	it('closes at the cap when no answer comes', () => {
		const c = closing();
		c.advance(2_000);
		c.win.refused(c.now());
		c.advance(2_000 + REFUSAL_ANSWER_WAIT_MS - 1);
		assert.equal(c.closedAt(), undefined);
		c.advance(2_000 + REFUSAL_ANSWER_WAIT_MS + 250);
		assert.notEqual(c.closedAt(), undefined);
		assert.ok(c.closedAt()! <= 2_000 + REFUSAL_ANSWER_WAIT_MS + 250);
	});

	it('waits until the client has played the answer, which arrives faster than it plays', () => {
		const c = closing();
		c.advance(2_000);
		c.win.refused(c.now());
		c.advance(3_000);
		c.win.speechSent(5_000);
		c.advance(3_500);
		c.win.turnEnded();
		c.advance(8_499); // sent at 3 s, 5 s long, and half a second more
		assert.equal(c.closedAt(), undefined, 'the client is still playing it');
		c.advance(8_750);
		assert.notEqual(c.closedAt(), undefined);
	});

	it('pieces of speech sent at once play one after the other', () => {
		const c = closing();
		c.advance(2_000);
		c.win.refused(c.now());
		for (let i = 0; i < 3; i++) c.win.speechSent(1_000);
		c.win.turnEnded();
		c.advance(5_499); // three seconds of speech and half a second more
		assert.equal(c.closedAt(), undefined, 'the last piece is still to come');
		c.advance(5_750);
		assert.notEqual(c.closedAt(), undefined);
	});

	it('speech still playing holds the close past the cap for an answer, up to its own cap', () => {
		const c = closing();
		c.advance(2_000);
		c.win.refused(c.now());
		c.advance(7_000);
		c.win.speechSent(60_000);
		c.advance(2_000 + ANSWER_PLAY_WAIT_MS - 1);
		assert.equal(c.closedAt(), undefined);
		c.advance(2_000 + ANSWER_PLAY_WAIT_MS + 250);
		assert.notEqual(c.closedAt(), undefined);
	});

	it('speech the client dropped is not waited for, and an ordinary goodbye is not held by speech', () => {
		const dropped = closing();
		dropped.advance(2_000);
		dropped.win.refused(dropped.now());
		dropped.win.speechSent(9_000);
		dropped.advance(3_000);
		dropped.win.speechDropped();
		dropped.win.turnEnded();
		dropped.advance(3_250);
		assert.notEqual(dropped.closedAt(), undefined);
		const plain = closing();
		plain.win.speechSent(9_000);
		plain.advance(3_000);
		assert.equal(plain.closedAt(), 3_000);
	});

	it('the session tells the window how long the speech it sends will play', () => {
		const sent: number[] = [], handlers: Record<string, () => void> = {};
		let dropped = 0, passed = 0;
		const win = { ...createGoodbyeWindow(() => 0), speechSent: (ms: number) => { sent.push(ms); }, speechDropped: () => { dropped++; } };
		const session = {
			eventBus: { subscribe: (e: string, fn: () => void) => { handlers[e] = fn; } }, conversationContext: { items: [] },
			handleAudioOutput(this: unknown, _data: string) { assert.equal(this, session); passed++; },
		};
		wireGoodbye(session, { win, closingItems: new WeakSet(), itemsClear: { cursor: { index: 0 }, clear: () => 0 } });
		session.handleAudioOutput(Buffer.alloc(48_000).toString('base64'));
		handlers['turn.interrupted']();
		assert.deepEqual([sent, dropped, passed], [[1_000], 1, 1]);
	});

	it('a second refusal does not extend the cap', () => {
		const c = closing();
		c.advance(2_000);
		c.win.refused(c.now());
		c.advance(5_000);
		c.win.turnEnded();
		c.win.refused(c.now());
		assert.equal(mayCloseNow(c.win, 2_000 + REFUSAL_ANSWER_WAIT_MS - 1, 3_000), false);
		assert.equal(mayCloseNow(c.win, 2_000 + REFUSAL_ANSWER_WAIT_MS, 3_000), true);
	});

	it('a request being handed over holds the close past the end of its own turn, until it is said', () => {
		const c = closing();
		c.advance(1_000);
		c.win.handingOver(c.now());
		c.win.turnEnded(); // the turn that made the call ends at once
		c.advance(3_300);
		assert.equal(c.closedAt(), undefined, 'the core has not got it yet');
		c.win.refused(c.now(), true);
		c.win.delivered();
		c.advance(4_600);
		assert.equal(c.closedAt(), undefined, 'the sentence is still being said');
		c.win.turnEnded();
		c.advance(5_000);
		assert.ok(c.closedAt()! <= 5_000);
	});

	it('a request that is never handed over closes at the cap', () => {
		const c = closing();
		c.advance(1_000);
		c.win.handingOver(c.now());
		c.advance(1_000 + REFUSAL_ANSWER_WAIT_MS - 1);
		assert.equal(c.closedAt(), undefined);
		c.advance(1_000 + REFUSAL_ANSWER_WAIT_MS + 250);
		assert.notEqual(c.closedAt(), undefined);
	});

	it('one turn end through the wiring sends the waiting sentence and does not count as its answer', () => {
		for (const ends of [2_500, 3_400]) {
			const c = closing();
			const subs: Array<() => void> = [];
			const said: number[] = [];
			const ask = createAskDelivery({ inject: () => { said.push(c.now()); } });
			wireGoodbye({ eventBus: { subscribe: (event, fn) => { if (event === 'turn.end') subs.push(fn as () => void); } }, conversationContext: { items: [] } },
				{ win: c.win, closingItems: new WeakSet(), itemsClear: { cursor: { index: 0 }, clear: () => 0 }, afterTurnEnd: () => ask.onTurnEnd() });
			const turnEnd = () => { for (const fn of subs) fn(); };
			ask.onModelAudio();
			c.advance(1_000);
			c.win.handingOver(c.now());
			c.win.refused(c.now(), true);
			ask.ask('handed over', () => c.win.delivered());
			c.advance(ends);
			turnEnd();
			assert.deepEqual(said, [ends], 'said once the model is quiet');
			c.advance(ends + 2_000);
			assert.equal(c.closedAt(), undefined, 'the sentence is still being said');
			turnEnd();
			c.advance(ends + 2_500);
			assert.notEqual(c.closedAt(), undefined);
		}
	});

	it('a turn check that sends nothing leaves the hold of a request on its way', () => {
		const c = closing();
		c.advance(1_000);
		c.win.handingOver(c.now()); // the work call
		c.win.handingOver(c.now()); // the check of a "thanks"
		c.win.released();
		c.win.turnEnded();
		c.advance(3_500);
		assert.equal(c.closedAt(), undefined);
		c.win.refused(c.now(), true);
		c.win.delivered();
		c.win.turnEnded();
		c.advance(3_750);
		assert.equal(c.closedAt(), 3_750);
	});

	it('the wait counts from the first request, however many checks end in between', () => {
		const c = closing();
		c.advance(1_000);
		c.win.handingOver(c.now()); c.win.released();
		c.advance(2_900);
		c.win.handingOver(c.now());
		c.advance(1_000 + REFUSAL_ANSWER_WAIT_MS + 250);
		assert.notEqual(c.closedAt(), undefined);
	});

	it('a refusal outside a goodbye holds nothing', () => {
		const win = createGoodbyeWindow(() => 0);
		win.refused(0);
		assert.equal(win.holdClose(1), false);
	});

	it('a request handed over outside a goodbye holds nothing', () => {
		const win = createGoodbyeWindow(() => 0);
		win.handingOver(0);
		assert.equal(win.holdClose(1), false);
	});

	it('a reset ends the hold', () => {
		const win = createGoodbyeWindow(() => 0);
		win.goodbye();
		win.handingOver(0);
		assert.equal(win.holdClose(1), true);
		win.reset();
		assert.equal(win.holdClose(1), false);
	});

	it('the cap counts from the first request, not the latest', () => {
		const win = createGoodbyeWindow(() => 0);
		win.goodbye();
		win.handingOver(0);
		win.handingOver(5_000);
		assert.equal(win.holdClose(REFUSAL_ANSWER_WAIT_MS - 1), true);
		assert.equal(win.holdClose(REFUSAL_ANSWER_WAIT_MS), false);
	});

	it('the turn that was speaking when the sentence was queued does not answer it', () => {
		const c = closing();
		c.advance(1_000);
		c.win.handingOver(c.now());
		c.win.refused(1_500, true); // queued behind the turn being spoken
		c.advance(3_300);
		c.win.turnEnded(); // that turn ends; the sentence is not said yet
		c.advance(3_600);
		assert.equal(c.closedAt(), undefined);
		c.win.delivered();
		c.advance(4_200);
		c.win.turnEnded(); // the sentence is said
		c.advance(4_500);
		assert.notEqual(c.closedAt(), undefined);
		assert.ok(c.closedAt()! <= 4_500);
	});

	it('a sentence that is never said closes at the cap', () => {
		const c = closing();
		c.advance(1_000);
		c.win.handingOver(c.now());
		c.win.refused(1_500, true);
		c.win.turnEnded();
		c.advance(1_000 + REFUSAL_ANSWER_WAIT_MS - 1);
		assert.equal(c.closedAt(), undefined);
		c.advance(1_000 + REFUSAL_ANSWER_WAIT_MS + 250);
		assert.notEqual(c.closedAt(), undefined);
	});

	it('a second goodbye does not end the hold early', () => {
		const c = closing();
		c.advance(1_000);
		c.win.handingOver(c.now());
		c.win.goodbye();
		c.advance(3_500);
		assert.equal(c.closedAt(), undefined);
		c.advance(1_000 + REFUSAL_ANSWER_WAIT_MS + 250);
		assert.notEqual(c.closedAt(), undefined);
	});

	it('a check that sent nothing lets go of its hold, but not of a sentence that is owed', () => {
		const win = createGoodbyeWindow(() => 0);
		win.goodbye();
		win.handingOver(0);
		win.released();
		assert.equal(win.holdClose(1), false);
		win.handingOver(0);
		win.refused(0);
		win.released();
		assert.equal(win.holdClose(1), true);
	});
});
