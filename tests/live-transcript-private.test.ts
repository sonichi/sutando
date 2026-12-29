import assert from 'node:assert/strict';
import { existsSync, lstatSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync, unlinkSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';
import { execFileSync, spawn, spawnSync, type ChildProcess } from 'node:child_process';
import { once } from 'node:events';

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

// A recording owned by a real process: 'own' is this process, 'other' a sleeping child that is killed for real.
type Rec = { id: string; stop: (mode: 'normal' | 'killed') => Promise<void> };
const children: ChildProcess[] = [];
function startRecording(owner: 'own' | 'other', path: string, n: number): Rec {
	if (owner === 'own') {
		const id = lt.markRecordingUses(path);
		return { id, stop: async () => lt.releaseRecordingFile(id) };
	}
	const child = spawn('sleep', ['300'], { stdio: 'ignore' });
	children.push(child);
	const start = execFileSync('ps', ['-o', 'lstart=', '-p', String(child.pid)], { encoding: 'utf8', env: { ...process.env, LC_ALL: 'C', TZ: 'UTC' } }).trim();
	const id = `recording-${child.pid}-${n}`;
	writeFileSync(join(lt.liveTranscriptDir(), id), JSON.stringify({ pid: child.pid, start, paths: [path] }));
	return { id, stop: async (mode) => {
		if (mode === 'killed') { const gone = once(child, 'exit'); child.kill('SIGKILL'); await gone; }
		else lt.releaseRecordingFile(id);
	} };
}
after(() => { for (const c of children) c.kill('SIGKILL'); });

// calls x recordings x who owns the recorder x how it stops x order of call end and recording stop
for (const calls of [1, 2]) for (const recs of [1, 2]) for (const owner of ['own', 'other'] as const)
	for (const mode of ['normal', 'killed'] as const) for (const order of ['call-first', 'recording-first'] as const) {
		if (mode === 'killed' && owner === 'own') continue; // a killed recorder is another process
		test(`table: ${calls} call(s), ${recs} overlapping recording(s) by ${owner} process, stop ${mode}, ${order}`, async () => {
			const sids = Array.from({ length: calls }, (_, i) => 'CA' + String(i + 6).repeat(32));
			const words = sids.map((s, i) => `[00:00:0${i}] Caller: words of call ${i}\n`);
			sids.forEach((s, i) => { lt.startLiveTranscript(lt.phoneTranscriptPath(s), 'h\n'); lt.appendLiveTranscript(lt.phoneTranscriptPath(s), words[i]); });
			const readsCall = (r: number) => r % calls;
			const rs = Array.from({ length: recs }, (_, r) => startRecording(owner, lt.phoneTranscriptPath(sids[readsCall(r)]), r + 1));
			const exists = (i: number) => existsSync(lt.phoneTranscriptPath(sids[i]));
			const stopOne = async (r: number) => { await rs[r].stop(mode); lt.sweep(); };
			if (order === 'call-first') {
				sids.forEach(s => lt.endPhoneTranscript(s));
				for (let r = 0; r < recs; r++) {
					for (let i = 0; i < calls; i++) {
						const needed = rs.slice(r).some((_, k) => readsCall(r + k) === i);
						assert.equal(exists(i), needed, `call ${i} file while recordings from ${r} on still run`);
						if (needed) assert.match(readFileSync(lt.phoneTranscriptPath(sids[i]), 'utf8'), new RegExp(`words of call ${i}`));
					}
					await stopOne(r);
				}
			} else {
				for (let r = 0; r < recs; r++) await stopOne(r);
				sids.forEach((s, i) => assert.ok(exists(i), 'a live call keeps its file after the recording stops'));
				sids.forEach(s => lt.endPhoneTranscript(s));
			}
			assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
		});
	}

test('a call that ends with a living recording keeps its file; start-up clean-up respects living owners only', () => {
	const sid = 'CA' + '5'.repeat(32);
	const p = lt.phoneTranscriptPath(sid);
	lt.startLiveTranscript(p, 'h');
	const id = lt.markRecordingUses(p);
	lt.endPhoneTranscript(sid);
	const dead = join(lt.liveTranscriptDir(), 'recording-999999-1');
	writeFileSync(dead, JSON.stringify({ pid: 999999, start: 'Thu Jan  1 00:00:00 1970', paths: [p] }));
	lt.removeLeftoverTranscripts('voice', noLegacy);
	assert.equal(existsSync(dead), false, 'a dead owner marker goes');
	assert.ok(existsSync(join(lt.liveTranscriptDir(), id)), 'a living owner keeps its marker');
	lt.removeLeftoverTranscripts('phone', noLegacy);
	assert.ok(existsSync(p), 'the file a living recording reads stays');
	// pid reuse: a living pid with another start time is not the owner
	writeFileSync(join(lt.liveTranscriptDir(), id), JSON.stringify({ pid: process.pid, start: 'not my start time', paths: [p] }));
	lt.sweep();
	assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
});

test('process start time does not depend on the caller language or time zone', async () => {
	const envs = [{ LANG: 'de_DE.UTF-8', LC_ALL: 'de_DE.UTF-8', TZ: 'Asia/Tokyo' }, { LANG: 'C', LC_ALL: 'C', TZ: 'America/Los_Angeles' }];
	const kids = envs.map(env => spawn('sleep', ['300'], { stdio: 'ignore', env: { ...process.env, ...env } }));
	const saved = { LANG: process.env.LANG, LC_ALL: process.env.LC_ALL, TZ: process.env.TZ };
	try {
		const seen = envs.map(env => { Object.assign(process.env, env); return kids.map(k => lt.startOf(k.pid!)); });
		assert.deepEqual(seen[0], seen[1]);
		assert.ok(seen[0].every(s => typeof s === 'string' && s.length > 0));
		kids.forEach((k, i) => writeFileSync(join(lt.liveTranscriptDir(), `recording-${k.pid}-1`), JSON.stringify({ pid: k.pid, start: seen[0][i], paths: ['/x/phone-none.txt'] })));
		for (const env of envs) { Object.assign(process.env, env); lt.sweep(); }
		kids.forEach(k => assert.ok(existsSync(join(lt.liveTranscriptDir(), `recording-${k.pid}-1`)), 'a living owner stays alive under any LANG/TZ'));
	} finally {
		for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v; }
		for (const k of kids) { const gone = once(k, 'exit'); k.kill('SIGKILL'); await gone; }
		lt.sweep();
	}
	assert.deepEqual(readdirSync(lt.liveTranscriptDir()), []);
});

test('the recorder marks each recording and releases its markers', () => {
	const rec = readFileSync(new URL('../src/recording-tools.ts', import.meta.url), 'utf8');
	assert.equal(rec.match(/if \(liveTranscriptResolvedPath\) liveMarkerIds\.push\(markRecordingUses\(liveTranscriptResolvedPath\)\);/g)?.length, 2, 'both recording starts mark');
	assert.match(rec, /for \(const id of liveMarkerIds\.splice\(0\)\) releaseRecordingFile\(id\);/);
});

test('the phone server wiring: cleanupCall ends the call file, start removes leftovers, voice shutdown removes its file', () => {
	const read = (f: string) => readFileSync(new URL(f, import.meta.url), 'utf8');
	const phone = read('../skills/phone-conversation/scripts/conversation-server.ts');
	const body = phone.slice(phone.indexOf('function cleanupCall('), phone.indexOf('\n}\n', phone.indexOf('function cleanupCall(')));
	assert.match(body, /endPhoneTranscript\(callSid\);/);
	assert.match(phone, /^removeLeftoverTranscripts\('phone'\);$/m);
	const voice = read('../src/voice-agent.ts');
	const shutdown = voice.slice(voice.indexOf('const shutdown = async'), voice.indexOf("process.on('SIGINT', shutdown)"));
	assert.match(shutdown, /removeLiveFile\(liveTranscriptPath\);/);
	assert.match(voice, /removeLeftoverTranscripts\('voice'\);/);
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
	const fresh = join(dir, 'sutando-live-transcript-CA' + 'a'.repeat(32) + '.txt');
	for (const p of [old, oldCall, keep, keepCall, fresh]) writeFileSync(p, 'x');
	const longAgo = new Date(Date.now() - 3600_000);
	for (const p of [old, oldCall]) utimesSync(p, longAgo, longAgo);
	try {
		lt.removeLegacyTmpTranscripts([dir]);
		assert.ok(existsSync(fresh), 'a file written in the last 10 minutes may belong to a running older server');
		assert.equal(existsSync(old), false);
		assert.equal(existsSync(oldCall), false);
		assert.ok(existsSync(keep));
		assert.ok(existsSync(keepCall));
		// the old link is judged by the age of its target
		const link = join(dir, 'sutando-live-transcript.txt');
		const target = join(dir, 'target.txt');
		writeFileSync(target, 'x');
		symlinkSync(target, link);
		lt.removeLegacyTmpTranscripts([dir]);
		assert.ok(existsSync(target) && lstatSync(link).isSymbolicLink(), 'a link to a fresh file stays');
		utimesSync(target, longAgo, longAgo);
		lt.removeLegacyTmpTranscripts([dir]);
		assert.throws(() => lstatSync(link), 'a link to an old file goes');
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
