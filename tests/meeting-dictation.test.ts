import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { MEETING_NOT_STARTED_SAY, MEETING_STOPPED_SAY, MEETING_STOPPED_UNSAVED_SAY } from '../src/meeting-dictation.js';
import { VoiceSession, type DictationTranscriptEvent } from 'bodhi-realtime-agent';
import { z } from 'zod';
import { attachMeetingDictation, createMeetingEntryGate, findExitCommand, isMeetingExitPhrase, noteAudioForEntry, MEETING_ENTRY_SAY, MEETING_EXIT_PHRASE, MEETING_OVER_CONTEXT, meetingStamp, restoreAfterFreshConnection } from '../src/meeting-dictation.js';

const tick = (ms = 0) => new Promise((r) => setTimeout(r, ms));

describe('meeting dictation', () => {
	it('recognises exit phrases only', () => {
		for (const t of ['Sutando, come back', 'okay the meeting is over', 'end meeting', 'stop dictation', 'active mode please', 'done dictating',
			'Switch back to active mode.', 'Hi, Sutando come back.', 'Sutando, end the meeting.'])
			assert.ok(isMeetingExitPhrase(t), t);
		for (const t of ['we should end the quarter strong', 'the meeting starts at noon', 'come back to this later'])
			assert.ok(!isMeetingExitPhrase(t), t);
	});

	it('the entry confirmation tells the user an exit phrase that really exits', () => {
		assert.match(MEETING_ENTRY_SAY, /meeting mode/i);
		assert.ok(MEETING_ENTRY_SAY.includes(`"${MEETING_EXIT_PHRASE}"`));
		assert.ok(isMeetingExitPhrase(MEETING_EXIT_PHRASE));
		assert.ok(isMeetingExitPhrase(`${MEETING_EXIT_PHRASE}.`));
	});

	it('ignores a command phrase that is only mentioned in meeting speech', () => {
		for (const t of [
			'Do not stop dictation until we finish the budget review.',
			'How should we end the meeting?',
			'I think the meeting is over budget.',
			'Let me stop dictation for a second and explain.',
			'Next we discuss active mode in the app.',
		]) assert.ok(!isMeetingExitPhrase(t), t);
	});

	it('keeps meeting speech before an addressed command and drops fillers', () => {
		const none = { after: '', following: '' };
		assert.deepEqual(findExitCommand('We ship on Friday. Sutando, come back.'), { before: 'We ship on Friday.', ...none });
		assert.deepEqual(findExitCommand('Budget is approved. Sutando, end the meeting please.'), { before: 'Budget is approved.', ...none });
		assert.deepEqual(findExitCommand('Hi, Sutando come back.'), { before: '', ...none });
		assert.deepEqual(findExitCommand('Sutando, come back and summarize.'), { before: '', after: 'summarize.', following: '' });
		assert.deepEqual(findExitCommand('Sutando, come back, then send the notes to Chi.'), { before: '', after: 'send the notes to Chi.', following: '' });
		assert.deepEqual(findExitCommand('Sutando, come back. What did we decide?'), { before: '', after: '', following: 'What did we decide?' },
			'a further sentence stays meeting speech, not a request');
		assert.equal(findExitCommand('Stop dictation and summarize.'), null, 'an unaddressed command must stand alone');
		assert.deepEqual(findExitCommand('Okay, stop dictation.'), { before: '', ...none });
	});

	it('treats CJK text and numbers as meeting speech, never as filler', () => {
		assert.deepEqual(findExitCommand('预算已经批准。 Sutando, come back.'), { before: '预算已经批准。', after: '', following: '' });
		assert.equal(findExitCommand('我们接下来介绍 active mode.'), null);
		assert.equal(findExitCommand('500. Stop dictation.'), null);
		assert.equal(findExitCommand('好的 stop dictation'), null, 'only listed English fillers may stand next to an unaddressed command');
	});

	it('counts Sutando as addressed only at the start of a sentence', () => {
		for (const t of [
			'We said Sutando come back online and email the report to the client.',
			'Did you hear Sutando come back online yesterday?',
			'Sutando, the meeting is over budget.',
			'I asked Sutando, end the meeting notes feature is buggy.',
		]) assert.equal(findExitCommand(t), null, t);
	});

	it('stays in the meeting when a sentence merely mentions an exit phrase', async () => {
		const t = setup();
		await t.md.enter();
		t.provider.say('Do not stop dictation until we finish the budget review.');
		await tick();
		assert.equal(t.mode, 'transcription');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /\] Do not stop dictation until we finish the budget review\.\n$/);
	});

	function setup(opts: { switching?: () => Promise<void>; notePathFor?: (d: string) => string; inject?: boolean; log?: (m: string) => void; now?: () => Date } = {}) {
		const dir = mkdtempSync(join(tmpdir(), 'meet-'));
		let mode: 'agent' | 'transcription' = 'agent';
		const buffer: string[] = [];
		const injected: string[] = [];
		const injectModes: string[] = [];
		let exitedByVoice = 0;
		const listeners: Array<(e: DictationTranscriptEvent) => void> = [];
		// Like bodhi: outside agent mode a final is buffered first, then sent to subscribers.
		const emit = (text: string, partial: boolean) => {
			if (mode === 'agent') return;
			if (!partial) buffer.push(text);
			for (const l of listeners) l({ text, partial });
		};
		const provider = { say: (text: string) => emit(text, false), partial: (text: string) => emit(text, true) };
		const session = {
			// Like bodhi: the mode reads as the old one until the switch (provider start/stop) finishes.
			setTranscriptionMode: async (m: 'agent' | 'transcription') => { await opts.switching?.(); mode = m; },
			getTranscriptionMode: () => mode,
			clearDictationBuffer: () => { buffer.length = 0; },
			injectText: async (t: string, o?: { mode: string }) => { injected.push(t); injectModes.push(o?.mode ?? ''); return opts.inject ?? true; },
			onDictationTranscript: (l: (e: DictationTranscriptEvent) => void) => {
				listeners.push(l);
				return () => { listeners.splice(listeners.indexOf(l), 1); };
			},
		};
		const md = attachMeetingDictation({ lastWordsMs: 0, 
			session, notePathFor: opts.notePathFor ?? ((d) => join(dir, `notes/meeting-${d}.md`)),
			onExitByVoice: () => { exitedByVoice++; }, log: opts.log ?? (() => {}), now: opts.now,
		});
		return { md, provider, buffer, injected, injectModes, get mode() { return mode; }, get exitedByVoice() { return exitedByVoice; } };
	}

	it('each meeting gets its own note, named by its local start date and time', async () => {
		assert.equal(meetingStamp(new Date(2026, 9, 9, 20, 23, 5)), '2026-10-09-2023', 'local, not UTC');
		const stamps: string[] = [];
		const t = setup({ notePathFor: (s) => { stamps.push(s); return join(mkdtempSync(join(tmpdir(), 'meet-')), `meeting-${s}.md`); } });
		await t.md.enter();
		const first = t.md.notePath!;
		t.provider.say('weather in Cupertino');
		t.provider.say('Sutando, come back');
		await tick();
		await t.md.enter();
		assert.notEqual(t.md.notePath, first, 'a second meeting the same day does not append to the first');
		assert.match(stamps[0], /^\d{4}-\d\d-\d\d-\d{4}$/);
		assert.match(readFileSync(first, 'utf-8'), /^---\ntitle: Meeting notes — \d{4}-\d\d-\d\d \d\d:\d\d\n/);
	});

	it('the plain exit phrase ends the meeting as soon as the note is open', async () => {
		const t = setup();
		let opened: Promise<void> | undefined;
		const g = createMeetingEntryGate({ fallbackMs: 10_000, tailMs: 5, minMs: 20, onFire: () => { opened = t.md.enter(); } });
		g.schedule();
		g.noteModelAudio(20);
		g.noteTurnCompleted();
		for (let i = 0; i < 1000 && !opened; i++) await tick(5);
		await opened;
		assert.equal(t.mode, 'transcription');
		t.provider.say('Sutando, come back');
		for (let i = 0; i < 1000 && t.mode !== 'agent'; i++) await tick(5);
		assert.equal(t.mode, 'agent');
	});

	const ECHOES = ['Sutando, come back. Until then I\'ll stay silent and take notes.', 'Sutando comeback. Until then I’ll stay silent and take notes.', 'Sutando comeback', 'Sutando, come back. Until then I will stay silent and take notes.', 'Until then I\'ll stay silent and take notes.'];
	for (const echo of ECHOES) it(`an echo of the confirmation is neither noted nor a command: ${echo}`, async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say(echo);
		await tick();
		assert.equal(t.mode, 'transcription', 'the echo does not end the meeting');
		t.provider.say('We ship on Friday.');
		const note = readFileSync(t.md.notePath!, 'utf-8');
		assert.match(note, /We ship on Friday\./);
		assert.doesNotMatch(note, /come ?back|silent/i);
	});

	it('speech in the same line as the end of an echo is kept, and can end the meeting', async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say(`${ECHOES[0]} We ship on Friday.`);
		await tick();
		assert.equal(t.mode, 'transcription', 'the echo does not end the meeting');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /\] We ship on Friday\.\n$/);
		t.provider.say(`${ECHOES[0]} Sutando, come back.`);
		await tick();
		assert.equal(t.mode, 'agent');
	});

	for (const line of ['and take notes on the budget please', 'I will stay silent and take notes today']) it(`a sentence that goes on past the confirmation's words is kept whole: ${line}`, async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say(line);
		assert.ok(readFileSync(t.md.notePath!, 'utf-8').endsWith(`] ${line}\n`));
	});

	for (const [line, noted] of [
		['and take notes on the budget. Sutando, come back.', 'and take notes on the budget.'],
		['silent and take notes for Anna. Sutando come back', 'silent and take notes for Anna.'],
	]) it(`an exit phrase later in the line cuts nothing before it: ${line}`, async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		const note = t.md.notePath!;
		t.provider.say(line);
		await tick();
		assert.equal(t.mode, 'agent');
		assert.ok(readFileSync(note, 'utf-8').endsWith(`] ${noted}\n`));
	});

	it('a sentence with words from before the end of the confirmation is kept, also when more speech follows', async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say('Meeting mode on. Let us begin.');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /\] Meeting mode on\. Let us begin\.\n$/);
	});

	it('the end of an echo with a full stop is cut from the speech after it', async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say('and take notes. First item is the budget.');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /\] First item is the budget\.\n$/);
	});

	for (const join of [' We', ', we']) it(`an echoed exit phrase does not end the meeting when speech follows without a full stop: "${join}"`, async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say(`Sutando, come back. Until then I'll stay silent and take notes${join} ship on Friday.`);
		await tick();
		assert.equal(t.mode, 'transcription', 'the echo does not end the meeting');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /\] we ship on Friday\.\n$/i);
	});

	it('a person can end the meeting in the same line as an echo without a full stop', async () => {
		const t = setup();
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say('Until then I\'ll stay silent and take notes Sutando, come back.');
		await tick();
		assert.equal(t.mode, 'agent');
	});

	it('a person can end the meeting at once, also when the confirmation ends with the exit phrase', async () => {
		for (const said of [MEETING_ENTRY_SAY, `Meeting mode on. To bring me back, say ${MEETING_EXIT_PHRASE}.`]) {
			for (const line of ['Sutando, come back.', 'Okay, Sutando, come back please.', 'Sutando, come back and summarize.', 'We are done. Sutando, come back.', 'Sutando, come back. What did we decide?']) {
				const t = setup();
				await t.md.enter(said);
				t.provider.say(line);
				await tick();
				assert.equal(t.mode, 'agent', line);
			}
		}
	});

	it('the confirmation\'s words are ordinary speech after the first seconds, and few of them always are', async () => {
		let at = Date.now();
		const t = setup({ now: () => new Date(at) });
		await t.md.enter(MEETING_ENTRY_SAY);
		t.provider.say('Take notes.');
		t.provider.say('I\'ll stay silent until the demo.');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /\] I'll stay silent until the demo\.\n$/);
		at += 7_000;
		t.provider.say('I\'ll stay silent and take notes.');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /Take notes\.\n.*\n.*stay silent and take notes\.\n$/);
		t.provider.say(ECHOES[0]);
		await tick();
		assert.equal(t.mode, 'agent');
	});

	it('writes each sentence to the note and exits on the phrase', async () => {
		const t = setup();
		await t.md.enter();
		assert.equal(t.mode, 'transcription');
		const path = t.md.notePath!;
		t.provider.say('first point');
		t.provider.say('second point');
		t.provider.say('Sutando, come back');
		await tick();
		assert.equal(t.mode, 'agent');
		assert.equal(t.exitedByVoice, 1);
		const note = readFileSync(path, 'utf-8');
		assert.match(note, /^---\ntitle: Meeting notes/);
		assert.match(note, /## Transcript/);
		assert.match(note, /- \[\d\d:\d\d:\d\d\] first point\n- \[\d\d:\d\d:\d\d\] second point\n$/);
		assert.doesNotMatch(note, /come back/);
		assert.equal(t.injected.length, 1);
		assert.match(t.injected[0], /2 lines/);
		assert.match(t.injected[0], /<MEETING_TRANSCRIPT_START>\nfirst point\nsecond point\n<MEETING_TRANSCRIPT_END>$/, 'the agent gets what was said');
	});

	it('takes finals from the dictation subscription and ignores partials', async () => {
		const t = setup();
		await t.md.enter();
		t.provider.partial('first po');
		t.provider.say('first point');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /## Transcript[^\n]*\n- \[[\d:]+\] first point\n$/);
		assert.deepEqual(t.buffer, ['first point'], 'bodhi keeps its own buffer');
	});

	it('keeps the words spoken before the exit phrase in the same segment', async () => {
		const t = setup();
		await t.md.enter();
		const path = t.md.notePath!;
		t.provider.say("We ship on Friday. Sutando, come back.");
		await tick();
		assert.equal(t.mode, 'agent');
		assert.match(readFileSync(path, 'utf-8'), /\] We ship on Friday\.\n$/);
	});

	it('an exit requested while entry is still starting the transcriber runs after it', async () => {
		const t = setup({ switching: () => tick(20) });
		const entering = t.md.enter();
		const exiting = t.md.exit();
		await Promise.all([entering, exiting]);
		assert.equal(t.mode, 'agent', 'the session does not stay in transcription');
		assert.equal(t.md.notePath, null);
	});

	it('an entry requested while an exit is unfinished starts a new meeting after it', async () => {
		const t = setup({ switching: () => tick(20) });
		await t.md.enter();
		const exiting = t.md.exit();
		const entering = t.md.enter();
		await Promise.all([exiting, entering]);
		assert.equal(t.mode, 'transcription');
		assert.ok(t.md.notePath, 'the new meeting has its note');
		t.provider.say('second meeting point');
		assert.match(readFileSync(t.md.notePath!, 'utf-8'), /\] second meeting point\n$/);
	});

	it('a failed entry leaves no meeting behind and can be retried', async () => {
		let fail = true;
		const t = setup({ switching: async () => { if (fail) throw new Error('setup timed out'); } });
		await assert.rejects(t.md.enter(), /setup timed out/);
		assert.equal(t.mode, 'agent');
		assert.equal(t.md.notePath, null);
		fail = false;
		await t.md.enter();
		assert.equal(t.mode, 'transcription');
	});

	it('passes a request spoken with the exit command on to the agent', async () => {
		const t = setup();
		await t.md.enter();
		t.provider.say('We ship on Friday.');
		t.provider.say('Sutando, come back and summarize.');
		await tick();
		assert.equal(t.mode, 'agent');
		assert.match(t.injected[0], /the user also said: "summarize\."/);
	});

	it('keeps a sentence that only mentions Sutando coming back in the note and stays in the meeting', async () => {
		const t = setup();
		await t.md.enter();
		const line = 'We said Sutando come back online and email the report to the client.';
		t.provider.say(line);
		await tick();
		assert.equal(t.mode, 'transcription');
		assert.ok(readFileSync(t.md.notePath!, 'utf-8').endsWith(`] ${line}\n`));
		assert.deepEqual(t.injected, [], 'nothing reaches the agent as a request');
	});

	it('keeps mixed-language speech before an addressed exit in the note', async () => {
		const t = setup();
		await t.md.enter();
		const path = t.md.notePath!;
		t.provider.say('预算已经批准。 Sutando, come back.');
		await tick();
		assert.equal(t.mode, 'agent');
		assert.match(readFileSync(path, 'utf-8'), /\] 预算已经批准。\n$/);
		assert.match(t.injected[0], /预算已经批准。/);
	});

	it('a failed entry writes no transcript heading', async () => {
		const path = join(mkdtempSync(join(tmpdir(), 'meet-fail-')), 'note.md');
		const t = setup({ switching: async () => { throw new Error('setup timed out'); }, notePathFor: () => path });
		await assert.rejects(t.md.enter(), /setup timed out/);
		assert.equal(existsSync(path), false);
	});

	it('logs when the transcript cannot be delivered to the session', async () => {
		const logs: string[] = [];
		const t = setup({ inject: false, log: (m) => logs.push(m) });
		await t.md.enter();
		t.provider.say('a point');
		await t.md.exit();
		assert.ok(logs.some((m) => /transcript not delivered/.test(m)));
	});

	it('tells the agent the notes are incomplete when lines could not be written', async () => {
		const t = setup();
		await t.md.enter();
		rmSync(t.md.notePath!);
		mkdirSync(t.md.notePath!); // appending to a directory fails
		t.provider.say('lost point');
		t.provider.say('Sutando, come back');
		await tick();
		assert.match(t.injected[0], /1 of these lines could not be written to the note/);
		assert.doesNotMatch(t.injected[0], /notes are saved/);
		assert.match(t.injected[0], /lost point/, 'the agent still gets what was said');
	});

	it('the transcriber gave up: the agent still gets what was said, also lines the note could not take', async () => {
		let dir = '';
		const t = setup({ notePathFor: (d) => join(dir = mkdtempSync(join(tmpdir(), 'meet-full-')), `notes/${d}.md`) });
		await t.md.enter();
		t.provider.say('We ship on Friday.');
		rmSync(join(dir, 'notes'), { recursive: true });
		t.provider.say('Ann takes the release notes.');
		await t.md.transcriberGaveUp();
		assert.equal(t.injected.length, 1);
		assert.ok(t.injected[0].includes(`"${MEETING_STOPPED_UNSAVED_SAY}"`));
		assert.match(t.injected[0], /<MEETING_TRANSCRIPT_START>\nWe ship on Friday\.\nAnn takes the release notes\.\n<MEETING_TRANSCRIPT_END>$/);
	});

	it('exit() from the menu returns to agent mode without the voice callback', async () => {
		const t = setup();
		await t.md.enter();
		await t.md.exit();
		assert.equal(t.mode, 'agent');
		assert.equal(t.exitedByVoice, 0);
		await t.md.exit(); // idempotent
		assert.equal(t.injected.length, 1);
	});
});

describe('a provider connection replaced after a meeting', () => {
	function setupMeeting() {
		const dir = mkdtempSync(join(tmpdir(), 'meet-rc-'));
		let mode: 'agent' | 'transcription' = 'agent';
		const listeners: Array<(e: DictationTranscriptEvent) => void> = [];
		const injected: Array<{ text: string; mode: string }> = [];
		const session = {
			setTranscriptionMode: async (m: 'agent' | 'transcription') => { mode = m; },
			getTranscriptionMode: () => mode,
			clearDictationBuffer: () => {},
			injectText: async (text: string, o: { mode: string }) => { injected.push({ text, mode: o.mode }); return true; },
			onDictationTranscript: (l: (e: DictationTranscriptEvent) => void) => { listeners.push(l); return () => {}; },
		};
		const md = attachMeetingDictation({ session, notePathFor: (d) => join(dir, `notes/meeting-${d}.md`), onExitByVoice: () => {}, log: () => {} });
		const say = (text: string) => { if (mode !== 'agent') for (const l of listeners) l({ text, partial: false }); };
		return { md, say, injected, get mode() { return mode; } };
	}

	it('replaced before the model answered the meeting-ended context: the fresh connection gets it again, live', async () => {
		const t = setupMeeting();
		await t.md.enter();
		t.say('we ship on Friday');
		t.say('Sutando, come back');
		await tick();
		assert.equal(t.injected.length, 1);
		await t.md.afterConnectionReplaced();
		assert.equal(t.injected.length, 2);
		assert.equal(t.injected[1].text, t.injected[0].text, 'the same context, with the meeting transcript');
		assert.equal(t.injected[1].mode, 'live', 'so the model says the notes are saved');
		assert.match(t.injected[1].text, /we ship on Friday/);
	});

	it('replaced after the model answered it: only a quiet line that the meeting is over', async () => {
		const t = setupMeeting();
		await t.md.enter();
		t.say('Sutando, come back');
		await tick();
		t.md.noteModelTurnEnded();
		await t.md.afterConnectionReplaced();
		assert.deepEqual(t.injected.slice(1), [{ text: MEETING_OVER_CONTEXT, mode: 'quiet' }]);
	});

	it('no meeting in this session, or still in the meeting: nothing is sent', async () => {
		const none = setupMeeting();
		await none.md.afterConnectionReplaced();
		assert.deepEqual(none.injected, []);
		const during = setupMeeting();
		await during.md.enter();
		during.md.noteModelTurnEnded();
		await during.md.afterConnectionReplaced();
		assert.deepEqual(during.injected, [], 'a model quiesced for the meeting gets nothing');
	});

	it('a turn that ended before the meeting ended is not the answer to it', async () => {
		const t = setupMeeting();
		await t.md.enter();
		t.md.noteModelTurnEnded();
		t.say('Sutando, come back');
		await tick();
		await t.md.afterConnectionReplaced();
		assert.equal(t.injected[1].mode, 'live');
	});
});

describe('wiring to the session: bodhi\'s event order at a fresh connection', () => {
	function wired() {
		const handlers: Record<string, Array<(e: unknown) => void>> = {};
		const bus = { subscribe: (ev: string, h: (e: unknown) => void) => { (handlers[ev] ??= []).push(h); } };
		const emit = (ev: string, e: unknown = {}) => { for (const h of handlers[ev] ?? []) h(e); };
		const dir = mkdtempSync(join(tmpdir(), 'meet-wire-'));
		let mode: 'agent' | 'transcription' = 'agent';
		const listeners: Array<(e: DictationTranscriptEvent) => void> = [];
		const injected: Array<{ text: string; mode: string }> = [];
		const md = attachMeetingDictation({
			session: {
				setTranscriptionMode: async (m: 'agent' | 'transcription') => { mode = m; },
				getTranscriptionMode: () => mode,
				clearDictationBuffer: () => {},
				injectText: async (text: string, o: { mode: string }) => { injected.push({ text, mode: o.mode }); return true; },
				onDictationTranscript: (l: (e: DictationTranscriptEvent) => void) => { listeners.push(l); return () => {}; },
			},
			notePathFor: (d) => join(dir, `meeting-${d}.md`), onExitByVoice: () => {}, log: () => {},
		});
		restoreAfterFreshConnection(bus, md, 0);
		const say = (text: string) => { for (const l of listeners) l({ text, partial: false }); };
		// bodhi: abandon the active turn (interrupted, then end), then the boundary, then ACTIVE on the new socket.
		const freshConnection = async (abandoned?: string) => {
			if (abandoned) { emit('turn.interrupted', { turnId: abandoned }); emit('turn.end', { turnId: abandoned }); }
			emit('session.reconnectBoundary', { reason: 'human-retry' });
			emit('session.stateChange', { toState: 'ACTIVE' });
			await tick(5);
		};
		const meeting = async (line: string) => { await md.enter(); say(line); say('Sutando, come back'); await tick(); };
		return { md, emit, injected, freshConnection, meeting };
	}

	it('the turn bodhi abandons at the boundary is not an answer: the transcript is sent again, live', async () => {
		const t = wired();
		await t.meeting('we ship on Friday');
		await t.freshConnection('turn_7');
		assert.equal(t.injected.length, 2);
		assert.equal(t.injected[1].mode, 'live');
		assert.match(t.injected[1].text, /we ship on Friday/);
	});

	it('a turn the model finished is the answer: only the quiet line, and only once', async () => {
		const t = wired();
		await t.meeting('we ship on Friday');
		t.emit('turn.end', { turnId: 'turn_8' });
		await t.freshConnection();
		assert.deepEqual(t.injected.slice(1), [{ text: MEETING_OVER_CONTEXT, mode: 'quiet' }]);
		await t.freshConnection();
		assert.equal(t.injected.length, 2, 'a later fresh connection hears nothing more');
	});

	it('nothing happens before ACTIVE, nor on ACTIVE without a boundary (a resumed connection)', async () => {
		const t = wired();
		await t.meeting('we ship on Friday');
		t.emit('session.reconnectBoundary', {});
		t.emit('session.stateChange', { toState: 'RECONNECTING' });
		await tick(5);
		assert.equal(t.injected.length, 1);
		t.emit('session.stateChange', { toState: 'ACTIVE' });
		await tick(5);
		assert.equal(t.injected.length, 2, 'sent once ACTIVE comes');
		t.emit('session.stateChange', { toState: 'ACTIVE' });
		await tick(5);
		assert.equal(t.injected.length, 2, 'an ACTIVE without a boundary sends nothing');
	});

	it('in a second meeting after one that ended, a fresh connection sends nothing', async () => {
		const t = wired();
		await t.meeting('first meeting');
		t.emit('turn.end', { turnId: 'turn_1' });
		await t.md.enter();
		t.emit('turn.end', { turnId: 'turn_2' });
		await t.freshConnection();
		assert.equal(t.injected.length, 1, 'the model stays quiet in the meeting');
	});
});

describe('a meeting that ends by itself is said out loud', () => {
	function session() {
		const handlers: Record<string, Array<(e: unknown) => void>> = {};
		const emit = async (ev: string, e: unknown = {}) => { for (const h of handlers[ev] ?? []) h(e); await tick(5); };
		const state = { mode: 'agent' as 'agent' | 'transcription', connected: true, client: true, left: 0 };
		const said: string[] = [];
		const md = attachMeetingDictation({
			session: {
				setTranscriptionMode: async (m) => { state.mode = m; },
				getTranscriptionMode: () => state.mode,
				clearDictationBuffer: () => {},
				injectText: async (text) => { if (state.connected && state.mode === 'agent') said.push(text); return state.connected && state.mode === 'agent'; },
				onDictationTranscript: () => () => {},
			},
			notePathFor: (d) => join(mkdtempSync(join(tmpdir(), 'meet-end-')), `meeting-${d}.md`),
			onExitByVoice: () => { state.left++; }, log: () => {}, clientConnected: () => state.client, lastWordsMs: 20,
		});
		restoreAfterFreshConnection({ subscribe: (ev, h) => { (handlers[ev] ??= []).push(h); } }, md, 0);
		return { md, emit, said, state };
	}

	it('the transcriber gave up: agent mode again, and one sentence instead of "the notes are saved"', async () => {
		const t = session();
		await t.md.enter();
		await t.md.transcriberGaveUp();
		assert.equal(t.state.mode, 'agent');
		assert.equal(t.state.left, 1);
		assert.equal(t.said.length, 1);
		assert.ok(t.said[0].includes(`"${MEETING_STOPPED_SAY}"`));
		await t.md.transcriberGaveUp();
		assert.equal(t.said.length, 1, 'said once');
	});

	for (const fresh of [false, true]) {
		it(`not connected at that moment: said once on the ${fresh ? 'fresh' : 'resumed'} connection`, async () => {
			const t = session();
			await t.md.enter();
			t.state.connected = false;
			await t.md.transcriberGaveUp();
			assert.deepEqual(t.said, []);
			t.state.connected = true;
			if (fresh) await t.emit('session.reconnectBoundary');
			await t.emit('session.stateChange', { toState: 'ACTIVE' });
			assert.equal(t.said.length, 1);
			assert.ok(t.said[0].includes(MEETING_STOPPED_SAY));
			await t.emit('turn.end', { turnId: 'turn_1' });
			await t.emit('session.stateChange', { toState: 'ACTIVE' });
			assert.equal(t.said.length, 1);
		});
	}

	it('the fresh connection drops too: said on the one after it', async () => {
		const t = session();
		await t.md.enter();
		t.state.connected = false;
		await t.md.transcriberGaveUp();
		await t.emit('session.reconnectBoundary');
		await t.emit('session.stateChange', { toState: 'ACTIVE' });
		assert.deepEqual(t.said, []);
		t.state.connected = true;
		await t.emit('session.stateChange', { toState: 'ACTIVE' });
		assert.equal(t.said.length, 1);
		assert.ok(t.said[0].includes(MEETING_STOPPED_SAY));
	});

	it('counts as said only after the model finished the turn that says it, also on a retry', async () => {
		const t = session();
		let heard = 0;
		t.state.connected = false;
		await t.md.tell(MEETING_NOT_STARTED_SAY, () => { heard++; });
		await t.emit('turn.end', { turnId: 'turn_1' });
		assert.equal(heard, 0, 'no connection took it');
		t.state.connected = true;
		await t.emit('session.stateChange', { toState: 'ACTIVE' });
		assert.equal(t.said.length, 1);
		assert.equal(heard, 0, 'not finished yet');
		await t.emit('turn.end', { turnId: 'turn_2' });
		await t.emit('turn.end', { turnId: 'turn_3' });
		assert.equal(t.said.length, 1);
		assert.equal(heard, 1);
	});

	it('talked over: not said again, not even on a fresh connection', async () => {
		const t = session();
		let heard = 0;
		await t.md.tell(MEETING_NOT_STARTED_SAY, () => { heard++; });
		await t.emit('turn.interrupted', { turnId: 'turn_1' });
		await t.emit('turn.end', { turnId: 'turn_1' });
		assert.equal(heard, 1);
		await t.emit('turn.end', { turnId: 'turn_2' });
		await t.emit('session.reconnectBoundary');
		await t.emit('session.stateChange', { toState: 'ACTIVE' });
		assert.equal(t.said.filter((s) => s.includes(MEETING_NOT_STARTED_SAY)).length, 1);
		assert.equal(heard, 1);
	});

	for (const fresh of [false, true]) it(`cut off by a lost connection (${fresh ? 'host redial' : 'fresh session'}): said again`, async () => {
		const t = session();
		let heard = 0;
		await t.md.tell(MEETING_NOT_STARTED_SAY, () => { heard++; });
		// bodhi's order at a replaced connection, all in one step.
		void t.emit('turn.interrupted', { turnId: 'turn_1' });
		void t.emit('turn.end', { turnId: 'turn_1' });
		void t.emit('session.stateChange', { toState: 'RECONNECTING' });
		if (fresh) void t.emit('session.reconnectBoundary');
		await tick(5);
		assert.equal(heard, 0);
		await t.emit('session.stateChange', { toState: 'ACTIVE' });
		assert.equal(t.said.length, 2);
		await t.emit('turn.end', { turnId: 'turn_2' });
		assert.equal(heard, 1);
	});

	it('an interrupted earlier turn does not count for a sentence that starts right after it', async () => {
		const t = session();
		let heard = 0;
		void t.emit('turn.interrupted', { turnId: 'greeting' });
		void t.emit('turn.end', { turnId: 'greeting' });
		await t.md.tell(MEETING_NOT_STARTED_SAY, () => { heard++; });
		await tick(5);
		assert.equal(heard, 0);
		await t.emit('turn.end', { turnId: 'turn_1' });
		assert.equal(heard, 1);
	});

	it('a second sentence keeps the callback of the first one', async () => {
		const t = session();
		const heard: string[] = [];
		await t.md.tell(MEETING_NOT_STARTED_SAY, () => { heard.push('first'); });
		await t.md.tell(MEETING_NOT_STARTED_SAY, () => { heard.push('second'); });
		await t.emit('turn.end', { turnId: 'turn_1' });
		assert.deepEqual(heard, ['first', 'second']);
	});

	it('a late failure of an earlier meeting does not end a newer one', async () => {
		const t = session();
		await t.md.enter();
		const late = t.md.transcriberGaveUp();
		await t.md.exit();
		await t.md.enter();
		await late;
		assert.equal(t.state.mode, 'transcription');
		assert.equal(t.state.left, 0);
		assert.ok(!t.said.some((s) => s.includes(MEETING_STOPPED_SAY)));
	});

	it('the client leaves before the sentence is over: said again once it is back', async () => {
		const t = session();
		let heard = 0;
		await t.md.tell(MEETING_NOT_STARTED_SAY, () => { heard++; });
		t.state.client = false;
		t.md.sayingCutOff();
		await t.emit('turn.end', { turnId: 'turn_1' });
		assert.equal(heard, 0, 'nobody listened');
		assert.equal(t.said.length, 1);
		t.state.client = true;
		await t.emit('turn.end', { turnId: 'greeting' });
		assert.equal(t.said.length, 2);
		await t.md.sayUnsaid();
		assert.equal(t.said.length, 2, 'the fallback after a connect does not repeat it');
		await t.emit('turn.end', { turnId: 'turn_3' });
		assert.equal(heard, 1);
	});

	it('no client at all: nothing is sent until one is there', async () => {
		const t = session();
		t.state.client = false;
		await t.md.tell(MEETING_NOT_STARTED_SAY);
		assert.deepEqual(t.said, []);
		t.state.client = true;
		await t.md.sayUnsaid();
		assert.equal(t.said.length, 1);
	});

	it('a new meeting drops a sentence about the last one that was never said', async () => {
		const t = session();
		t.state.connected = false;
		await t.md.tell(MEETING_NOT_STARTED_SAY);
		t.state.connected = true;
		await t.md.enter();
		await t.md.exit();
		await t.emit('turn.end', { turnId: 'turn_1' });
		await t.emit('session.stateChange', { toState: 'ACTIVE' });
		assert.ok(!t.said.some((s) => s.includes(MEETING_NOT_STARTED_SAY)));
	});
});

describe('voice-agent wires meeting dictation to the session', () => {
	it('through restoreAfterFreshConnection', () => {
		const src = readFileSync(join(import.meta.dirname ?? '.', '..', 'src/voice-agent.ts'), 'utf-8');
		assert.match(src, /restoreAfterFreshConnection\(session\.eventBus, meetingDictation\);/);
	});
});

describe('meeting entry gate', () => {
	it('enters after the confirmation turn, not the tool-call turn', () => {
		let fired = 0;
		const g = createMeetingEntryGate({ fallbackMs: 10_000, onFire: () => fired++ });
		g.schedule();
		g.noteTurnCompleted(); // turn that carried switch_mode
		assert.equal(fired, 0);
		g.noteTurnCompleted(); // "I have switched to meeting mode."
		assert.equal(fired, 1);
		g.noteTurnCompleted();
		assert.equal(fired, 1, 'fires once');
	});

	it('enters when the tool-call turn itself carried the spoken confirmation', async () => {
		let fired = 0;
		const g = createMeetingEntryGate({ fallbackMs: 10_000, tailMs: 0, minMs: 1, onFire: () => fired++ });
		g.noteModelAudio(0); // speech before the switch is not the confirmation
		g.schedule();
		g.noteModelAudio(1);
		await tick(5);
		assert.equal(fired, 0, 'not while the confirmation is still being spoken');
		g.noteTurnCompleted();
		assert.equal(fired, 1);
		g.noteTurnCompleted();
		assert.equal(fired, 1, 'fires once');
		g.cancel();
	});

	it('falls back when no confirmation turn arrives', async () => {
		let fired = 0;
		const g = createMeetingEntryGate({ fallbackMs: 10, onFire: () => fired++ });
		g.schedule();
		g.noteTurnCompleted();
		await tick(20);
		assert.equal(fired, 1);
	});

	it('cancel (switching back before entry) prevents entering', async () => {
		let fired = 0;
		const g = createMeetingEntryGate({ fallbackMs: 10, onFire: () => fired++ });
		g.schedule();
		g.cancel();
		g.noteTurnCompleted();
		g.noteTurnCompleted();
		await tick(20);
		assert.equal(fired, 0);
		assert.equal(g.pending, false);
	});
});

describe('meeting entry on a real voice session', () => {
	const audio = { serverContent: { modelTurn: { parts: [{ inlineData: { data: Buffer.alloc(48).toString('base64'), mimeType: 'audio/pcm' } }] } } };
	const speech = (ms: number) => ({ serverContent: { modelTurn: { parts: [{ inlineData: { data: Buffer.alloc(48 * ms).toString('base64'), mimeType: 'audio/pcm' } }] } } });
	const turnComplete = { serverContent: { turnComplete: true } };
	const interrupted = { serverContent: { interrupted: true } };
	const toolCall = { toolCall: { functionCalls: [{ id: 'c1', name: 'switch_mode', args: {} }] } };

	function voice(fallbackMs = 10_000, tailMs = 0, minMs = 1) {
		const t = { fired: 0, firedAt: 0, said: '', transcript: () => '', send: (_m: unknown) => {}, gate: null as unknown as ReturnType<typeof createMeetingEntryGate> };
		t.gate = createMeetingEntryGate({ fallbackMs, tailMs, minMs, onFire: (said) => { t.said = said ?? ''; t.fired++; t.firedAt = Date.now(); } });
		const switchMode = {
			name: 'switch_mode', description: 'switch', parameters: z.object({}), execution: 'inline',
			execute: async () => { t.gate.schedule(); return { status: 'meeting_mode' }; },
		};
		const session = new VoiceSession({
			sessionId: 'entry', userId: 'user', apiKey: 'test-key', port: 0, host: '127.0.0.1', initialAgent: 'main',
			agents: [{ name: 'main', instructions: '', tools: [switchMode], onTurnCompleted: async () => t.gate.noteTurnCompleted() }],
		} as never);
		noteAudioForEntry(session as never, t.gate);
		session.sessionManager.transitionTo('CONNECTING');
		session.sessionManager.transitionTo('ACTIVE');
		const { transport } = session as unknown as { transport: { handleMessage(m: unknown): void } };
		t.send = (m) => transport.handleMessage(m);
		t.transcript = () => session.conversationContext.items.filter((i) => i.role === 'assistant').map((i) => i.content).join('|');
		return t;
	}
	async function switched(t: ReturnType<typeof voice>) {
		t.send(toolCall);
		for (let i = 0; i < 100 && !t.gate.pending; i++) await tick(5);
		assert.ok(t.gate.pending, 'the switch ran');
	}

	async function entered(t: ReturnType<typeof voice>) {
		for (let i = 0; i < 1000 && !t.fired; i++) await tick(5);
		assert.equal(t.fired, 1);
	}

	it('switch and confirmation in one turn: enters as that turn ends', async () => {
		const t = voice();
		t.send(audio); // a word before the tool call
		await switched(t);
		t.send(audio);
		assert.equal(t.fired, 0);
		t.send(turnComplete);
		await entered(t);
	});

	it('hands over the words the model spoke after the switch, and they still reach the transcript', async () => {
		const t = voice();
		const words = (text: string) => t.send({ serverContent: { outputTranscription: { text } } });
		t.send(audio);
		words('The budget is approved. ');
		await switched(t);
		t.send(audio);
		words('Meeting mode on. Say Sutando, ');
		words('come back when you need me.');
		t.send(turnComplete);
		await entered(t);
		assert.equal(t.said, 'Meeting mode on. Say Sutando, come back when you need me.');
		assert.equal(t.transcript(), 'The budget is approved. Meeting mode on. Say Sutando, come back when you need me.');
	});

	it('switch in one turn, confirmation in the next: enters as the second ends', async () => {
		const t = voice();
		t.send(audio); // a word before the tool call
		await switched(t);
		t.send(turnComplete);
		assert.equal(t.fired, 0, 'the confirmation is still to come');
		t.send(audio);
		assert.equal(t.fired, 0);
		t.send(turnComplete);
		await entered(t);
	});

	it('a turn that ends before its speech is played: enters after the speech and its tail', async () => {
		const t = voice(10_000, 60);
		await switched(t);
		const start = Date.now();
		t.send(speech(100));
		t.send(speech(100));
		t.send(turnComplete);
		await entered(t);
		assert.ok(t.firedAt - start >= 255, `entered after ${t.firedAt - start} ms, with speech still playing`);
	});

	it('a word before the switch is still playing: the confirmation waits behind it', async () => {
		const t = voice(10_000, 60);
		const start = Date.now();
		t.send(speech(400));
		await switched(t);
		t.send(speech(100));
		t.send(turnComplete);
		await entered(t);
		assert.ok(t.firedAt - start >= 555, `entered after ${t.firedAt - start} ms, with speech still playing`);
	});

	it('a short word after the switch, a pause, then the confirmation: enters after the confirmation', async () => {
		const t = voice(10_000, 20, 200);
		await switched(t);
		t.send(speech(50));
		t.send(turnComplete);
		await tick(150);
		assert.equal(t.fired, 0, 'the confirmation is still to come');
		t.send(speech(250));
		t.send(turnComplete);
		await entered(t);
	});

	it('a confirmation spread over two turns: waits for the end of both', async () => {
		const t = voice(10_000, 60);
		await switched(t);
		const start = Date.now();
		t.send(speech(100));
		t.send(turnComplete);
		t.send(speech(300));
		await tick(250);
		assert.equal(t.fired, 0, 'the confirmation is still being spoken');
		t.send(turnComplete);
		await entered(t);
		assert.ok(t.firedAt - start >= 455, `entered after ${t.firedAt - start} ms, with speech still playing`);
	});

	it('a confirmation the user talks over: enters as it is cut off', async () => {
		const t = voice(10_000, 60);
		await switched(t);
		t.send(speech(5_000));
		t.send(interrupted);
		assert.equal(t.fired, 1);
	});

	it('a cancelled switch never enters while the confirmation still plays', async () => {
		const t = voice();
		await switched(t);
		t.send(speech(40));
		t.send(turnComplete);
		t.gate.cancel();
		await tick(80);
		assert.equal(t.fired, 0);
	});

	it('every chunk of speech is still played, once and in order', async () => {
		const played: string[] = [];
		const session = {
			handleAudioOutput(this: unknown, data: string) { assert.equal(this, session); played.push(data); },
			transport: { audioFormat: { outputSampleRate: 24_000 } },
			eventBus: { subscribe: () => {} },
		};
		const heard: number[] = [];
		noteAudioForEntry(session, { noteModelAudio: (ms) => heard.push(ms), noteModelText: () => {}, noteInterrupted: () => {} });
		const chunks = [10, 20, 30].map((ms) => Buffer.alloc(48 * ms, ms).toString('base64'));
		for (const c of chunks) session.handleAudioOutput(c);
		assert.deepEqual(played, chunks);
		assert.deepEqual(heard, [10, 20, 30]);
	});

	it('no spoken confirmation: enters by the time limit', async () => {
		const t = voice(60);
		await switched(t);
		t.send(turnComplete);
		assert.equal(t.fired, 0);
		await tick(90);
		assert.equal(t.fired, 1);
	});

	it('a cancelled switch never enters', async () => {
		const t = voice(30);
		await switched(t);
		t.send(audio);
		t.gate.cancel();
		t.send(turnComplete);
		await tick(60);
		assert.equal(t.fired, 0);
	});

	it('voice-agent feeds the gate', () => {
		const src = readFileSync(join(import.meta.dirname ?? '.', '..', 'src/voice-agent.ts'), 'utf-8');
		assert.match(src, /noteAudioForEntry\(session as any, meetingEntry\);/);
		assert.match(src, /onFire: \(confirmation\) => enterMeetingDictation\(confirmation\)/);
		assert.match(src, /meetingDictation\?\.enter\(confirmation\)/);
	});
});

describe('meeting transcript carried back to the agent', () => {
	it('keeps a long meeting\'s end and says where the rest is', async () => {
		const { meetingEndedContext } = await import('../src/meeting-dictation.js');
		const long = Array.from({ length: 2000 }, (_, i) => `line ${i} ${'x'.repeat(30)}`);
		const ctx = meetingEndedContext('/n.md', long);
		assert.match(ctx, /only the end of the meeting/);
		assert.ok(ctx.includes('line 1999 '));
		assert.ok(!ctx.includes('line 0 '));
		assert.match(ctx, /<MEETING_TRANSCRIPT_START>\nline \d+ x/, 'starts on a whole line');
	});
});
