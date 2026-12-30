// The text itself isn't logged: what a tool typed, copied, read or was shown. Made-up text only. Every program a tool
// starts is a stand-in from a temp folder, the only one on PATH, so no real clipboard, keyboard or browser is touched.
// Run: npx tsx --test --test-force-exit tests/tool-text-not-logged.test.ts
import { describe, it, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const TMP = mkdtempSync(join(tmpdir(), 'tool-text-'));
process.env.SUTANDO_WORKSPACE = TMP;
process.env.SUTANDO_TEST_MODE = '1';
for (const d of ['tasks', 'results', 'logs', 'data', 'state', 'bin']) mkdirSync(join(TMP, d), { recursive: true });
const { typeTextTool, clipboardTool, pressKeyTool } = await import('../src/inline-tools.js');
const { openUrlTool, switchTabTool } = await import('../src/browser-tools.js');
const { textSize } = await import('../src/text-size.js');

const CLIP = join(TMP, 'clip');
const RAN = join(TMP, 'ran');
const real = { path: process.env.PATH, platform: process.platform };
before(() => {
	const stub = (name: string, body: string) => { writeFileSync(join(TMP, 'bin', name), `#!/bin/sh\necho "$@" >> "${RAN}"\n${body}\n`); chmodSync(join(TMP, 'bin', name), 0o755); };
	stub('pbcopy', `/bin/cat > "${CLIP}"`);
	stub('pbpaste', `/bin/cat "${CLIP}"`);
	stub('osascript', 'case "$1" in *switchtab*) echo "zqtitle of a tab";; esac');
	stub('sleep', ':');
	process.env.PATH = join(TMP, 'bin');
	Object.defineProperty(process, 'platform', { value: 'darwin' });
});
after(() => {
	process.env.PATH = real.path;
	Object.defineProperty(process, 'platform', { value: real.platform });
	rmSync(TMP, { recursive: true, force: true });
});

/** What `tool` answers for `args`, and what it logged. */
async function run(tool: { execute: (args: never, ctx: never) => unknown }, args: unknown): Promise<{ got: Record<string, unknown>; log: string }> {
	const lines: string[] = [];
	const was = { log: console.log, warn: console.warn, error: console.error };
	console.log = console.warn = console.error = (...said: unknown[]) => { lines.push(said.join(' ')); };
	try { return { got: await tool.execute(args as never, {} as never) as Record<string, unknown>, log: lines.join('\n') }; } finally { Object.assign(console, was); }
}

describe('the text itself is not logged', () => {
	it('typed text: its size and how it landed are', async () => {
		const short = await run(typeTextTool, { text: 'zqgreen horse' });
		assert.equal(short.got.status, 'typed');
		assert.match(short.log, /\[TypeText\] typed \(mode=at_caret\): 13 characters$/);
		writeFileSync(CLIP, 'zqbefore');
		const long = await run(typeTextTool, { text: 'zqgreen\nhorse', mode: 'append' });
		assert.equal(long.got.status, 'typed');
		assert.match(long.log, /\[TypeText\] pasted \(mode=append\): 13 characters in 2 lines$/);
		assert.match(readFileSync(RAN, 'utf-8'), /keystroke "zqgreen horse"/, 'it was typed, by the stand-in');
		assert.equal(readFileSync(CLIP, 'utf-8'), 'zqbefore');
	});

	it('the clipboard, read and written', async () => {
		const wrote = await run(clipboardTool, { action: 'write', text: 'zqblue house' });
		const read = await run(clipboardTool, { action: 'read' });
		assert.deepEqual([wrote.got.text, read.got.content], ['zqblue house', 'zqblue house'], 'the tools still answer with it');
		assert.match(wrote.log, /\[Clipboard\] wrote: 12 characters$/);
		assert.match(read.log, /\[Clipboard\] read: 12 characters$/);
	});

	it('a key that types a character; a named key or a shortcut is', async () => {
		assert.match((await run(pressKeyTool, { key: 'k' })).log, /\[PressKey\] 1 character$/);
		assert.match((await run(pressKeyTool, { key: 'zqword' })).log, /\[PressKey\] 6 characters$/);
		assert.match((await run(pressKeyTool, { key: 'K', modifiers: ['shift'] })).log, /\[PressKey\] shift\+1 character$/);
		assert.match((await run(pressKeyTool, { key: 'enter' })).log, /\[PressKey\] enter$/);
		assert.match((await run(pressKeyTool, { key: 'k', modifiers: ['command'] })).log, /\[PressKey\] command\+k$/);
	});

	it('the title of a tab, and what follows the ? of an address, also when it fails', async () => {
		const tab = await run(switchTabTool, { keyword: 'tab' });
		assert.equal(tab.got.status, 'switched');
		assert.doesNotMatch(tab.log, /zqtitle/);
		const url = 'https://example.com/a?token=zqred';
		assert.match((await run(openUrlTool, { url })).log, /\[OpenURL\] opened new tab: "https:\/\/example\.com\/a\?…"$/);
		writeFileSync(join(TMP, 'bin', 'osascript'), '#!/bin/sh\nexit 1\n');
		const failed = await run(openUrlTool, { url });
		assert.match(failed.log, /\[OpenURL\] FAILED/);
		assert.doesNotMatch(failed.log, /zqred/);
	});

	it('no line of the tools brings it back', () => {
		const at = join(import.meta.dirname ?? '.', '..');
		for (const file of ['src/inline-tools.ts', 'src/browser-tools.ts', 'src/recording-tools.ts', 'skills/phone-conversation/scripts/conversation-server.ts']) {
			assert.ok(existsSync(join(at, file)), file);
			readFileSync(join(at, file), 'utf-8').split('\n').forEach((line, n) => {
				if (!/console\.\w+\(/.test(line)) return;
				const rest = line.replace(/textSize\([^)]*\)|\w+\.length/g, '');
				assert.doesNotMatch(rest, /\$\{(?:(?:text|content|desc|fullDesc|digits?|pasteText|savedClipboard)[.}]|JSON\.stringify\(cp\))/, `${file}:${n + 1}`);
			});
		}
	});

	it('a size names characters and lines', () => {
		assert.deepEqual(['', 'a', 'ab', 'a\nb', '🤖x'].map(textSize), ['0 characters', '1 character', '2 characters', '3 characters in 2 lines', '2 characters']);
	});
});
