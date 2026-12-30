// The lines of src/voice-agent.ts that connect the goodbye window to the tools, the relay agent and the end-of-call task.
// Run: npx tsx --test --test-force-exit tests/goodbye-voice-wiring.test.ts
import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const source = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf8');
const has = (line: string) => assert.ok(source.includes(line), `voice-agent.ts lost: ${line}`);

describe('the goodbye window is wired into the voice agent', () => {
	it('a work request knows the conversation is closing', () => {
		has('setConversationClosingProbe(() => goodbyeWindow.ending());');
	});

	it('the relay agent joins origins, holds the close for a call and for its turn check, and asks the window', () => {
		has('joinOrigin: joinWorkOrigins,');
		has('onCall: () => { if (goodbyeWindow.ending()) goodbyeWindow.handingOver(Date.now()); },');
		has('onCheckEnd: () => goodbyeWindow.released(),');
		has('closing: () => goodbyeWindow.ending(),');
	});

	it('a sentence said in the window is a refusal the close waits for, and is worded when it is said', () => {
		has('goodbyeWindow.refused(Date.now(), true);');
		has('relayAsk.ask(text, () => goodbyeWindow.delivered());');
	});

	it('the end-of-call task marks what the window claimed', () => {
		has('afterGoodbye: (i) => closingItems.has(i),');
	});

	it('a waiting sentence goes out after the window has seen the turn end, and nowhere else', () => {
		has('afterTurnEnd: () => relayAsk.onTurnEnd()');
		assert.equal(source.split('relayAsk.onTurnEnd()').length - 1, 1);
	});
});
