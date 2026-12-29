import assert from 'node:assert/strict';
import { existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';
import { spawnSync } from 'node:child_process';

const ws = mkdtempSync(join(tmpdir(), 'live-tr-ws-'));
process.env.SUTANDO_TEST_MODE = '1';
process.env.SUTANDO_WORKSPACE = ws;
const lt = await import('../src/live-transcript.js');
const { ffmpegFilterPath } = lt;
const mode = (p: string) => lstatSync(p).mode & 0o777;
const noLegacy = [join(ws, 'no-legacy-files')];

after(() => rmSync(ws, { recursive: true, force: true }));

test('folder is 0700 under the workspace state dir and files are 0600', () => {
	const p = lt.phoneTranscriptPath('CA' + 'a'.repeat(32));
	assert.ok(lt.startLiveTranscript(p, 'head\n'));
	lt.appendLiveTranscript(p, '[00:00:01] Caller: hi\n');
	assert.equal(lt.liveTranscriptDir(), join(ws, 'state', 'live-transcript'));
	assert.equal(mode(lt.liveTranscriptDir()), 0o700);
	assert.equal(mode(p), 0o600);
	assert.match(readFileSync(p, 'utf8'), /Caller: hi/);
	lt.endPhoneTranscript('CA' + 'a'.repeat(32));
});

test('a folder that already exists with a wider mode is tightened', () => {
	lt.ensureLiveTranscriptDir();
	rmSync(lt.liveTranscriptDir(), { recursive: true });
	mkdirSync(lt.liveTranscriptDir(), { mode: 0o755 });
	lt.ensureLiveTranscriptDir();
	assert.equal(mode(lt.liveTranscriptDir()), 0o700);
});

test('a symlinked folder is refused', () => {
	rmSync(lt.liveTranscriptDir(), { recursive: true });
	const elsewhere = mkdtempSync(join(tmpdir(), 'live-tr-else-'));
	symlinkSync(elsewhere, lt.liveTranscriptDir());
	assert.equal(lt.startLiveTranscript(lt.voiceTranscriptPath(), 'x'), false);
	assert.deepEqual(readdirSync(elsewhere), []);
	unlinkSync(lt.liveTranscriptDir());
	rmSync(elsewhere, { recursive: true });
});

test('call end removes the transcript and the current-call link', () => {
	const sid = 'CA' + 'b'.repeat(32);
	lt.startLiveTranscript(lt.phoneTranscriptPath(sid), 'h\n');
	lt.setPhoneCurrent(sid);
	assert.equal(lt.readPhoneCurrent(), lt.phoneTranscriptPath(sid));
	lt.endPhoneTranscript(sid);
	assert.equal(existsSync(lt.phoneTranscriptPath(sid)), false);
	assert.equal(lt.readPhoneCurrent(), '');
	lt.appendLiveTranscript(lt.phoneTranscriptPath(sid), 'late\n');
	assert.equal(existsSync(lt.phoneTranscriptPath(sid)), false, 'a late line does not recreate the file');
});

test('recording starts, call ends, recording stops: the call words stay for the subtitles, then the file is gone', () => {
	const sid = 'CA' + '2'.repeat(32);
	const p = lt.phoneTranscriptPath(sid);
	lt.startLiveTranscript(p, 'h\n');
	lt.setPhoneCurrent(sid);
	lt.appendLiveTranscript(p, '[00:00:01] Caller: before the recording\n');
	lt.markRecordingUses(p); // the recorder (another process) names the file it reads
	lt.appendLiveTranscript(p, '[00:00:02] Caller: during the recording\n');
	lt.endPhoneTranscript(sid); // the phone server ends the call
	assert.equal(lt.readPhoneCurrent(), '');
	assert.match(readFileSync(p, 'utf8'), /during the recording/, 'the subtitles can still read the call');
	lt.releaseRecordingFile(p); // the recording stops
	assert.equal(existsSync(p), false);
	assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
});

test('recording stops before the call ends: the call end removes the file; a crashed run leaves nothing at next start', () => {
	const a = 'CA' + '3'.repeat(32), b = 'CA' + '4'.repeat(32);
	lt.startLiveTranscript(lt.phoneTranscriptPath(a), 'h');
	lt.markRecordingUses(lt.phoneTranscriptPath(a));
	lt.releaseRecordingFile(lt.phoneTranscriptPath(a));
	lt.endPhoneTranscript(a);
	assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
	lt.startLiveTranscript(lt.phoneTranscriptPath(b), 'h');
	lt.markRecordingUses(lt.phoneTranscriptPath(b));
	lt.endPhoneTranscript(b); // the recorder never comes back
	assert.ok(existsSync(lt.phoneTranscriptPath(b)));
	lt.removeLeftoverTranscripts('phone', noLegacy);
	lt.removeLeftoverTranscripts('voice', noLegacy);
	assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
});

test('ending one call leaves the link of another owner call alone', () => {
	const a = 'CA' + 'c'.repeat(32), b = 'CA' + 'd'.repeat(32);
	lt.startLiveTranscript(lt.phoneTranscriptPath(a), 'h');
	lt.startLiveTranscript(lt.phoneTranscriptPath(b), 'h');
	lt.setPhoneCurrent(b);
	lt.endPhoneTranscript(a);
	assert.equal(lt.readPhoneCurrent(), lt.phoneTranscriptPath(b));
	lt.endPhoneTranscript(b);
});

test('leftovers of a crashed run are removed at start, per kind', () => {
	const sid = 'CA' + 'e'.repeat(32);
	lt.startLiveTranscript(lt.phoneTranscriptPath(sid), 'h');
	lt.setPhoneCurrent(sid);
	lt.startLiveTranscript(lt.voiceTranscriptPath(), 'h');
	writeFileSync(lt.subtitleSrtPath(), 'x');
	lt.removeLeftoverTranscripts('phone', noLegacy);
	assert.equal(existsSync(lt.phoneTranscriptPath(sid)), false);
	assert.equal(lt.readPhoneCurrent(), '');
	assert.ok(existsSync(lt.voiceTranscriptPath()), 'the voice file is not the phone server leftover');
	lt.removeLeftoverTranscripts('voice', noLegacy);
	assert.equal(existsSync(lt.voiceTranscriptPath()), false);
	assert.equal(existsSync(lt.subtitleSrtPath()), false);
	assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
});

test('old temp-folder files are removed by exact name; other files stay', () => {
	const dir = mkdtempSync(join(tmpdir(), 'live-tr-legacy-'));
	const old = join(dir, 'sutando-live-transcript-voice.txt');
	const oldCall = join(dir, 'sutando-live-transcript-CA' + 'f'.repeat(32) + '.txt');
	const keep = join(dir, 'sutando-live-transcript-notes.txt');
	const keepCall = join(dir, 'sutando-live-transcript-CA' + 'f'.repeat(31) + '.txt');
	for (const p of [old, oldCall, keep, keepCall]) writeFileSync(p, 'x');
	try {
		lt.removeLegacyTmpTranscripts([dir]);
		assert.equal(existsSync(old), false);
		assert.equal(existsSync(oldCall), false);
		assert.ok(existsSync(keep));
		assert.ok(existsSync(keepCall));
	} finally {
		rmSync(dir, { recursive: true, force: true });
	}
});

test('writers and readers share the one path helper; no /tmp literal remains', () => {
	const read = (p: string) => readFileSync(new URL(p, import.meta.url), 'utf8');
	const phone = read('../skills/phone-conversation/scripts/conversation-server.ts');
	const rec = read('../src/recording-tools.ts');
	const voice = read('../src/voice-agent.ts');
	for (const [name, src] of [['phone', phone], ['recording', rec], ['voice', voice]] as const) {
		assert.doesNotMatch(src, /sutando-live-transcript/, `${name} names a transcript path itself`);
		assert.match(src, /live-transcript\.js/, `${name} imports the helper`);
	}
	assert.doesNotMatch(read('../src/tmp-paths.ts'), /live-transcript/);
	assert.match(phone, /phoneTranscriptPath\(/);
	assert.match(rec, /readPhoneCurrent\(\)/);
	assert.match(rec, /voiceTranscriptPath\(\)/);
	assert.match(voice, /voiceTranscriptPath\(\)/);
});

test('ffmpegFilterPath escapes the characters the filter syntax reads', () => {
	assert.equal(ffmpegFilterPath("/a b/Some User's App, v1:2/x.srt"), "/a b/Some User\\\\\\'s App\\, v1\\\\:2/x.srt");
});

test('the subtitles filter accepts a workspace path with a space, apostrophe, comma and colon', (t) => {
	const probe = spawnSync('ffmpeg', ['-hide_banner', '-filters'], { encoding: 'utf8' });
	if (probe.error || probe.status !== 0) return t.skip('ffmpeg not installed');
	if (!/\bsubtitles\b/.test(probe.stdout)) return t.skip('this ffmpeg build has no subtitles filter');
	const dir = join(mkdtempSync(join(tmpdir(), 'live-tr-ff-')), "Some User's App, v1:2");
	mkdirSync(dir);
	const srt = join(dir, 'subtitle.srt');
	writeFileSync(srt, '1\n00:00:00,000 --> 00:00:00,900\nhello\n\n');
	const out = join(dir, 'out.mp4');
	const r = spawnSync('ffmpeg', ['-y', '-f', 'lavfi', '-i', 'color=c=black:s=320x240:d=1', '-vf',
		`subtitles=${ffmpegFilterPath(srt)}:force_style='FontSize=20,Outline=2'`, '-frames:v', '5', out], { encoding: 'utf8' });
	try {
		assert.equal(r.status, 0, r.stderr.slice(-400));
		assert.ok(existsSync(out));
	} finally { rmSync(dir, { recursive: true, force: true }); }
});

test('the phone server removes live-call files at exit; the voice agent empties its file when a conversation ends', () => {
	const read = (p: string) => readFileSync(new URL(p, import.meta.url), 'utf8');
	assert.match(read('../skills/phone-conversation/scripts/conversation-server.ts'),
		/process\.on\('exit', \(\) => \{ for \(const sid of activeCalls\.keys\(\)\) endPhoneTranscript\(sid\); \}\);/);
	const voice = read('../src/voice-agent.ts');
	assert.match(voice, /submitVoiceSessionEndTask\([^)]*\);\s*emptyVoiceTranscript\(\);/);
	assert.match(voice, /if \(liveTranscriptInUse\(\)\) \{ emptyAfterRecording = true; return; \}/);
	assert.match(voice, /onLiveTranscriptReleased\(/);
});

test('the helper writes only inside the workspace folder and leaves nothing after the call', () => {
	const sid = 'CA' + '1'.repeat(32);
	lt.startLiveTranscript(lt.phoneTranscriptPath(sid), 'h');
	lt.setPhoneCurrent(sid);
	assert.ok(lt.phoneTranscriptPath(sid).startsWith(ws + '/'));
	lt.endPhoneTranscript(sid);
	assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
});
