// A plain screen recording takes its subtitles from the conversation it was started in.
import assert from 'node:assert/strict';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';

const root = mkdtempSync(join(tmpdir(), 'rec-subs-'));
const cwd = process.cwd();
const platform = Object.getOwnPropertyDescriptor(process, 'platform')!;
const realNow = Date.now;
after(() => { process.chdir(cwd); Object.defineProperty(process, 'platform', platform); Date.now = realNow; rmSync(root, { recursive: true, force: true }); });

// The recorder writes a file instead of filming; ffmpeg copies the subtitles it was given into its output.
mkdirSync(join(root, 'skills/screen-record/scripts'), { recursive: true });
writeFileSync(join(root, 'skills/screen-record/scripts/record.py'), `import json, os, sys
p = os.path.join(os.getcwd(), "rec.mov")
open(p, "w").write("x" * 2000)
print(json.dumps({"status": sys.argv[1], "path": p, "exists": True}))
`);
const ffmpeg = join(root, 'ffmpeg');
writeFileSync(ffmpeg, '#!/bin/sh\nfor out; do :; done\ncp "$SUBTITLES" "$out"\n');
chmodSync(ffmpeg, 0o755);

process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_WORKSPACE = join(root, 'ws');
process.env.TMPDIR = root;
process.env.FFMPEG_SUBTITLE_BIN = ffmpeg;
Object.defineProperty(process, 'platform', { value: 'darwin' });
process.chdir(root);
const lt = await import('../src/live-transcript.js');
const { screenRecordTool } = await import('../src/recording-tools.js');
process.env.SUBTITLES = lt.subtitleSrtPath();

const SID = 'CA' + 'c'.repeat(32);
const clock = () => new Date().toLocaleTimeString('en-US', { hour12: false });
const record = (action: 'start' | 'stop') => {
	const t = Date.now() + 6_000; // past the tool's pause between two calls
	Date.now = () => t;
	return screenRecordTool.execute({ action, subtitle: true, duration_seconds: 60 }, {} as never) as Promise<{ files?: { subtitled?: string } }>;
};
/** Records while `path` gets one spoken line; returns the subtitles in the video, or '' without a subtitled video. */
async function subtitlesOf(path: string, words: string): Promise<string> {
	rmSync(join(root, 'rec-subtitled.mov'), { force: true });
	await record('start');
	lt.appendLiveTranscript(path, `[${clock()}] Sutando: ${words}\n`);
	const { files } = await record('stop');
	return files?.subtitled && existsSync(files.subtitled) ? readFileSync(files.subtitled, 'utf8') : '';
}
const age = (path: string, seconds: number) => { const at = realNow() / 1000 - seconds; utimesSync(path, at, at); };

test('with no phone call, the voice agent\'s words become the subtitles', async () => {
	lt.startLiveTranscript(lt.voiceTranscriptPath(), 'head\n');
	assert.match(await subtitlesOf(lt.voiceTranscriptPath(), 'The tallest mountain in the world is Mount Everest.'), /Mount Everest/);
});

test('with both, the one written last is taken', async () => {
	const phone = lt.phoneTranscriptPath(SID);
	lt.startLiveTranscript(phone, 'head\n'); lt.setPhoneCurrent(SID);
	age(lt.voiceTranscriptPath(), 60);
	assert.equal(lt.currentTranscriptPath(), phone);
	assert.match(await subtitlesOf(phone, 'Blue whales are the largest animals that ever lived.'), /Blue whales/);
	age(phone, 120);
	assert.equal(lt.currentTranscriptPath(), lt.voiceTranscriptPath());
	assert.match(await subtitlesOf(lt.voiceTranscriptPath(), 'The harbor is full of small red sailing boats.'), /harbor/);
});

test('with no transcript there is nothing to take', () => {
	lt.endPhoneTranscript(SID); lt.removeLiveFile(lt.voiceTranscriptPath());
	assert.equal(lt.currentTranscriptPath(), '');
});
