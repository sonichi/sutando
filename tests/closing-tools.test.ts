// Run: npx tsx --test --test-force-exit tests/closing-tools.test.ts
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, describe, it } from 'node:test';
import { QwenRealtimeTransport } from 'bodhi-realtime-agent';

// Proof run for another host: CLOSING_TEST_PLATFORM=linux npx tsx --test --test-force-exit tests/closing-tools.test.ts
if (process.env.CLOSING_TEST_PLATFORM) Object.defineProperty(process, 'platform', { value: process.env.CLOSING_TEST_PLATFORM });
const workspace = mkdtempSync(join(tmpdir(), 'closing-tools-'));
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_WORKSPACE = workspace;
after(() => rmSync(workspace, { recursive: true, force: true }));

const { CLOSING_REFUSAL, refuseOutwardWhileClosing } = await import('../src/closing-tools.js');
const { inlineTools, forHostPlatform } = await import('../src/inline-tools.js');
const room = await import('../skills/ag2space-voice/room-read.js');
const actions = await import('../skills/ag2space-voice/room-actions.js');

type Shown = { name: string; outward?: boolean; execute: (...a: never[]) => unknown };
const deps = { client: () => null, currentRoom: () => null, index: {}, log: () => {} } as never;
const zoom = (await import('../skills/zoom/tools.js')).tools as Shown[];
// A sibling checkout's skills are scanned too and win by name: this repo's own zoom tools stand in for them.
const shown: Shown[] = [
	...(inlineTools as Shown[]).filter((t) => !zoom.some((z) => z.name === t.name)),
	...zoom,
	...[room.createReadRoomTool, room.createSearchRoomTool, room.createSearchCommonsTool, room.createReadPageTool, room.createWritePageTool,
		room.createAddCommentTool, room.createSendMessageTool, room.createNavigateSpaceTool, actions.createFindActionsTool,
		actions.createDescribeActionTool, actions.createRunActionTool].map((make) => make(deps) as Shown),
];

// Every tool the voice agent shows that is not outward: a new tool in neither place fails the test below.
const SAFE = new Set([
	'work', 'get_task_status', 'switch_mode', 'scroll', 'switch_tab', 'switch_app', 'capture_screen', 'volume', 'brightness',
	'clipboard', 'cancel_task', 'toggle_tasks', 'get_current_time', 'get_core_status', 'lookup_meeting_id', 'describe_screen',
	'point_at', 'record_screen_with_narration', 'screen_record', 'scroll_and_describe', 'play_video', 'pause_video', 'resume_video',
	'replay_video', 'close_video', 'show_view', 'read_note', 'save_note', 'recent_context', 'send_vision_frame', 'start_vision',
	'stop_vision', 'set_active_artifact', 'query_active_artifact', 'clear_active_artifact', 'switch_voice_config', 'slide_control',
	'fullscreen', 'create_chat_task', 'triage_email', 'read_email', 'search_email', 'add_to_vault', 'run_dream',
	'activate_screen_companion', 'deactivate_screen_companion', 'vision_query', 'take_note', 'look_up_reference', 'dismiss',
	'make_folder', 'navigate_ui', 'current_room', 'read_room', 'search_room', 'search_commons', 'read_page', 'list_rooms',
	'navigate_space', 'find_room_actions', 'describe_room_action',
]);
const OUTWARD = [
	'call_contact', 'join_gmeet', 'join_zoom', 'summon', 'send_message', 'add_comment', 'write_page', 'run_room_action',
	'type_text', 'press_key', 'click', 'click_control', 'close_tab', 'open_url', 'open_file', 'delete_note',
];
// A tool this host does not show (macOS-only elsewhere) may be missing; any other must be shown.
const hidden = OUTWARD.filter((n) => forHostPlatform([{ name: n }]).length === 0);
const expectedOutward = OUTWARD.filter((n) => !hidden.includes(n));
const unclassified =(tools: Shown[]) => tools.filter((t) => !t.outward && !SAFE.has(t.name)).map((t) => t.name);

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

	it('is applied to the voice agent tool table from the goodbye window', () => {
		const source = readFileSync(new URL('../src/voice-agent.ts', import.meta.url), 'utf8');
		assert.ok(source.includes('refuseOutwardWhileClosing(mainAgentTools, () => goodbyeWindow.ending())'));
		assert.ok(source.includes('tools: sessionTools,'));
	});
});
