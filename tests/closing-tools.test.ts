// Run: npx tsx --test --test-force-exit tests/closing-tools.test.ts
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { after, describe, it } from 'node:test';
import { QwenRealtimeTransport } from 'bodhi-realtime-agent';

// Proof run for another host: CLOSING_TEST_PLATFORM=linux npx tsx --test --test-force-exit tests/closing-tools.test.ts
if (process.env.CLOSING_TEST_PLATFORM) Object.defineProperty(process, 'platform', { value: process.env.CLOSING_TEST_PLATFORM });
const workspace = mkdtempSync(join(tmpdir(), 'closing-tools-'));
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_WORKSPACE = workspace;
after(() => rmSync(workspace, { recursive: true, force: true }));

const { CLOSING_REFUSAL, MEETING_REFUSAL, SWITCH_UNCONFIRMED_REFUSAL, refuseDuringMeeting, refuseOutwardWhileClosing } = await import('../src/closing-tools.js');
const { inlineTools, forHostPlatform, slideControlTool, fullscreenTool } = await import('../src/inline-tools.js');
const { workTool } = await import('../src/task-bridge.js');
const { RelayAgent } = await import('../src/relay-agent.js');

type Shown = { name: string; outward?: boolean; execute: (...a: never[]) => unknown };
// The room tools exist only where the core has an s.space MCP entry and a gateway token.
const claudeDir = mkdtempSync(join(tmpdir(), 'closing-tools-claude-'));
writeFileSync(join(claudeDir, '.claude.json'), JSON.stringify({ mcpServers: { 'ag2-space': { command: process.execPath, args: ['-e', ''] } } }));
process.env.CLAUDE_CONFIG_DIR = claudeDir;
process.env.REMOTE_TASK_TOKEN = 'test';
after(() => rmSync(claudeDir, { recursive: true, force: true }));
// What voice-agent composes: work, its own two tools, inlineTools, and each skill's tools and voiceSurface(). A sibling
// checkout's skills win by name in inlineTools, so this repo's own skills are loaded from their modules.
const skillsDir = fileURLToPath(new URL('../skills/', import.meta.url));
const skillTools: Shown[] = [];
for (const dir of readdirSync(skillsDir).sort()) {
	let manifest: { enabled?: boolean; tools?: string };
	try { manifest = JSON.parse(readFileSync(join(skillsDir, dir, 'manifest.json'), 'utf8')); } catch { continue; }
	if (!manifest.enabled || !manifest.tools) continue;
	const mod = await import(pathToFileURL(join(skillsDir, dir, manifest.tools)).href);
	skillTools.push(...(mod.tools ?? []), ...(typeof mod.voiceSurface === 'function' ? mod.voiceSurface().tools ?? [] : []));
}
const shown: Shown[] = [
	workTool as Shown,
	...(inlineTools as Shown[]).filter((t) => !skillTools.some((s) => s.name === t.name)),
	// Shown only while presenting.
	...forHostPlatform([slideControlTool, fullscreenTool] as Shown[]).filter((t) => !inlineTools.some((i) => i.name === t.name)),
	...skillTools,
];

// Every tool the voice agent shows that is not outward: a new tool in neither place fails the test below.
const SAFE = new Set([
	'work', 'get_task_status', 'switch_mode', 'scroll', 'switch_tab', 'switch_app', 'capture_screen', 'volume', 'brightness',
	'clipboard', 'cancel_task', 'toggle_tasks', 'get_current_time', 'get_core_status', 'lookup_meeting_id', 'describe_screen',
	'point_at', 'scroll_and_describe', 'play_video', 'pause_video', 'resume_video',
	'replay_video', 'show_view', 'read_note', 'save_note', 'recent_context',
	'stop_vision', 'set_active_artifact', 'query_active_artifact', 'clear_active_artifact', 'switch_voice_config',
	'create_chat_task', 'triage_email', 'read_email', 'search_email', 'add_to_vault', 'run_dream',
	'activate_screen_companion', 'deactivate_screen_companion', 'vision_query', 'take_note', 'look_up_reference',
	'make_folder', 'navigate_ui', 'current_room', 'read_room', 'search_room', 'search_commons', 'read_page', 'list_rooms',
	'navigate_space', 'find_room_actions', 'describe_room_action',
]);
const OUTWARD = [
	'call_contact', 'join_gmeet', 'join_zoom', 'summon', 'dismiss', 'send_message', 'add_comment', 'write_page', 'run_room_action',
	'type_text', 'press_key', 'click', 'click_control', 'close_tab', 'open_url', 'open_file', 'delete_note',
	'screen_record', 'record_screen_with_narration', 'start_vision', 'send_vision_frame', 'fullscreen', 'close_video', 'slide_control',
];
// A tool this host does not show (macOS-only elsewhere) may be missing; any other must be shown.
const hidden = OUTWARD.filter((n) => forHostPlatform([{ name: n }]).length === 0);
const expectedOutward = OUTWARD.filter((n) => !hidden.includes(n));
const unclassified = (tools: Shown[]) => tools.filter((t) => !t.outward && !SAFE.has(t.name)).map((t) => t.name);

describe('closing window: outward tools', () => {
	it('every tool shown is marked outward or listed safe', () => {
		assert.deepEqual(unclassified(shown), []);
	});

	it('a new tool that is neither marked nor listed safe is found', () => {
		const fresh = { name: 'send_fax', execute: async () => 'sent' };
		assert.deepEqual(unclassified([...shown, fresh]), ['send_fax']);
	});

	it('marks exactly the outward tools', () => {
		assert.deepEqual(shown.filter((t) => t.outward).map((t) => t.name).sort(), [...expectedOutward].sort());
		assert.deepEqual(shown.filter((t) => SAFE.has(t.name) && t.outward).map((t) => t.name), []);
	});

	it('refuses an outward tool while closing and runs the others', async () => {
		let closing = true;
		const make = (name: string, outward?: boolean) => ({ name, outward, execute: async () => ({ ok: name }) });
		const [call, save] = refuseOutwardWhileClosing([make('x_call', true), make('x_save')], () => closing);
		assert.deepEqual(await call.execute(), CLOSING_REFUSAL);
		assert.deepEqual(await save.execute(), { ok: 'x_save' });
		closing = false;
		assert.deepEqual(await call.execute(), { ok: 'x_call' });
	});

	it('the refusal says it was not done, to tell the person so, and not to ask or try another tool', () => {
		assert.match(CLOSING_REFUSAL.message, /^Nothing was done:/);
		assert.ok(CLOSING_REFUSAL.message.includes('Do not ask a question and do not try another tool'));
	});

	it('the mark survives the wrapper, so a second wrap still refuses', async () => {
		const wrapped = refuseOutwardWhileClosing(refuseOutwardWhileClosing(shown, () => true), () => true);
		assert.deepEqual(wrapped.filter((t) => t.outward).map((t) => t.name).sort(), [...expectedOutward].sort());
		const call = wrapped.find((t) => t.name === 'call_contact')!;
		assert.deepEqual(await call.execute(), CLOSING_REFUSAL);
	});

	it('the flag is not sent to the model provider', () => {
		const wrapped = refuseOutwardWhileClosing(shown, () => true);
		const transport = new QwenRealtimeTransport({ apiKey: 'k', tools: wrapped } as never) as unknown as { buildToolsArray(): Array<Record<string, unknown>> };
		const sent = transport.buildToolsArray();
		assert.equal(sent.length, wrapped.length);
		assert.ok(!JSON.stringify(sent).includes('outward'));
		assert.deepEqual(Object.keys(sent[0]).sort(), ['description', 'name', 'parameters', 'type']);
	});

	it('every outward tool, and no other, is refused until a switch back is confirmed; a goodbye comes first', async () => {
		let unconfirmed = true;
		let closing = false;
		let refused = 0;
		const ran: string[] = [];
		const wrapped = refuseOutwardWhileClosing(shown.map((t) => ({ ...t, execute: async () => { ran.push(t.name); return 'ran'; } })), () => closing, () => { refused++; }, () => unconfirmed);
		for (const t of wrapped) assert.deepEqual(await t.execute({} as never), t.outward ? SWITCH_UNCONFIRMED_REFUSAL : 'ran', t.name);
		assert.ok(ran.length > 0 && !ran.some((n) => expectedOutward.includes(n)));
		assert.equal(refused, 0, 'the goodbye window is told about a call it did not refuse');
		const outward = wrapped.find((t) => t.outward === true)!;
		closing = true;
		assert.deepEqual(await outward.execute({} as never), CLOSING_REFUSAL);
		closing = unconfirmed = false;
		assert.equal(await outward.execute({} as never), 'ran');
	});

	it('is applied to the voice agent tool table from the goodbye window', () => {
		const source = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf8');
		assert.ok(source.includes('refuseOutwardWhileClosing(mainAgentTools, () => goodbyeWindow.ending(), () => goodbyeWindow.refused(Date.now()), () => switchBack.unconfirmed())'));
		assert.ok(source.includes('tools: sessionTools,'));
	});

	it('a tool that can also stop something is refused only for the start', async () => {
		const real = shown.find((t) => t.name === 'screen_record')!;
		const o = real.outward as (a: Record<string, unknown>) => boolean;
		assert.equal(o({ action: 'start' }), true);
		assert.equal(o({ action: 'stop' }), false);
		const fake = { name: 'x_rec', outward: o, execute: async (a: { action: string }) => ({ ran: a.action }) };
		const [rec] = refuseOutwardWhileClosing([fake], () => true);
		assert.deepEqual(await rec.execute({ action: 'start' } as never), CLOSING_REFUSAL);
		assert.deepEqual(await rec.execute({ action: 'stop' } as never), { ran: 'stop' });
	});

	it('a refusal is reported once per refused call, and only then', async () => {
		let refused = 0;
		const tool = { name: 'x_call', outward: true as const, execute: async () => 'ran' };
		const [wrapped] = refuseOutwardWhileClosing([tool], () => false, () => { refused++; });
		assert.equal(await wrapped.execute(), 'ran');
		assert.equal(refused, 0);
		const [closed] = refuseOutwardWhileClosing([tool], () => true, () => { refused++; });
		await closed.execute();
		assert.equal(refused, 1);
	});

	it('a refusal is a promise: the voice library calls .then on what a tool returns', async () => {
		const [tool] = refuseOutwardWhileClosing([{ name: 'x_call', outward: true as const, execute: async () => 'called' }], () => true);
		const answer = tool.execute() as unknown as Promise<unknown>;
		assert.equal(typeof answer?.then, 'function');
		assert.deepEqual(await answer, CLOSING_REFUSAL);
	});
});

describe('voice tools are off while a meeting is being transcribed', () => {
	/** Every tool shown, doing nothing but noting that it ran. */
	const counted = () => {
		const ran: string[] = [];
		return { ran, tools: [...shown, { name: 'switch_mode' } as Shown, { name: 'added_later' } as Shown].map((t) => ({ ...t, execute: async () => { ran.push(t.name); return 'ran'; } })) };
	};
	const names = (tools: Array<{ name: string }>) => tools.map((t) => t.name);

	it('every tool shown is refused, once each in the log by name, and runs again afterwards', async () => {
		const { ran, tools } = counted();
		let transcribing = true;
		const off: string[] = [];
		const guarded = refuseDuringMeeting(refuseOutwardWhileClosing(tools, () => false), () => transcribing ? MEETING_REFUSAL : undefined, (name) => { off.push(name); });
		assert.ok(guarded.length > 40);
		for (const t of guarded) assert.deepEqual(await t.execute({ mode: 'meeting' } as never), MEETING_REFUSAL, t.name);
		assert.deepEqual(ran, []);
		assert.deepEqual(off, names(tools));
		transcribing = false;
		for (const t of guarded) assert.equal(await t.execute({} as never), 'ran', t.name);
		assert.deepEqual(ran, names(tools));
		assert.equal(off.length, tools.length);
	});

	it('only the switch back to active mode runs', async () => {
		const { ran, tools } = counted();
		for (const t of refuseDuringMeeting(tools, () => MEETING_REFUSAL)) await t.execute({ mode: 'active' } as never);
		assert.deepEqual(ran, ['switch_mode']);
	});

	it('the one tool that runs as a subagent is refused there: a new call only, closed without a spoken answer', async () => {
		assert.deepEqual(names((shown as Array<Shown & { execution?: string }>).filter((t) => t.execution === 'background')), ['work']);
		let transcribing = false;
		let silent = true;
		const submitted: unknown[] = [];
		let turnOver = () => {};
		const speech = { waitTurnOver: () => new Promise<void>((r) => { turnOver = r; }) };
		const relay = new RelayAgent({
			submit: async (args) => { submitted.push(args.task); return { status: 'rejected' }; },
			store: undefined as never, speech: speech as never, refuse: () => (transcribing ? { text: 'off', silent } : undefined),
		});
		const before = relay.invokeWithScheduling('work', { task: 'before' });
		transcribing = true;
		assert.deepEqual(await relay.invokeWithScheduling('work', { task: 'during' }), { text: 'off', scheduling: 'silent' });
		silent = false;
		assert.equal(await relay.invokeWithScheduling('work', { task: 'during' }), 'off');
		turnOver();
		await before;
		assert.deepEqual(submitted, ['before']);
	});

	it('is applied to the whole voice agent tool table', () => {
		const source = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf8');
		for (const line of ['const sessionTools = refuseDuringMeeting(closingGuarded, toolRefusal, noteToolOff);', 'tools: sessionTools,', 'updateTools?.(tools), sessionTools);'])
			assert.ok(source.includes(line), line);
	});
});
