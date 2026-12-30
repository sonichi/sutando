// Live call transcript files used for recording subtitles and pause/resume gating.
// One path owner for writers (voice agent, phone server) and readers (recording-tools):
// a 0700 folder under <workspace>/state, 0600 files, removed when the call ends.
import { appendFileSync, chmodSync, existsSync, lstatSync, mkdirSync, readFileSync, readdirSync, readlinkSync, statSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveWorkspace } from './workspace_default.js';

const DIR_MODE = 0o700;
const FILE_MODE = 0o600;
const PHONE_FILE = /^phone-[A-Za-z0-9_-]+\.txt$/;
// Exact names written by earlier versions into the shared temp folders.
const LEGACY_NAMES = ['sutando-live-transcript.txt', 'sutando-live-transcript-voice.txt', 'sutando-live-transcript-subtitle.srt'];
const LEGACY_MIN_AGE_MS = 10 * 60_000;
const LEGACY_CALL_FILE = /^sutando-live-transcript-CA[0-9a-f]{32}\.txt$/;

export function liveTranscriptDir(): string {
	return join(resolveWorkspace(), 'state', 'live-transcript');
}
export function voiceTranscriptPath(): string { return join(liveTranscriptDir(), 'voice.txt'); }
export function phoneTranscriptPath(callSid: string): string {
	return join(liveTranscriptDir(), `phone-${callSid.replace(/[^A-Za-z0-9_-]/g, '_')}.txt`);
}
/** Symlink to the owner's current phone call transcript. */
export function phoneCurrentLink(): string { return join(liveTranscriptDir(), 'phone-current.txt'); }
export function subtitleSrtPath(): string { return join(liveTranscriptDir(), 'subtitle.srt'); }

/** Escape a file path for `-vf subtitles=<path>`: once for the option, once for the filtergraph. */
export function ffmpegFilterPath(path: string): string {
	const option = path.replace(/[\\':]/g, '\\$&');
	return option.replace(/[\\'[\],;]/g, '\\$&');
}

const myUid =(): number | undefined => (typeof process.getuid === 'function' ? process.getuid() : undefined);

/** Create the folder as 0700 and refuse one that is a link or belongs to someone else. */
export function ensureLiveTranscriptDir(): string {
	const dir = liveTranscriptDir();
	mkdirSync(dir, { recursive: true, mode: DIR_MODE });
	const st = lstatSync(dir);
	if (!st.isDirectory() || (myUid() !== undefined && st.uid !== myUid())) throw new Error('live transcript folder is not private');
	chmodSync(dir, DIR_MODE);
	return dir;
}

/** Start (truncate) a transcript file as 0600. Returns false when the folder cannot be made private. */
export function startLiveTranscript(path: string, header: string): boolean {
	try {
		ensureLiveTranscriptDir();
		writeFileSync(path, header, { mode: FILE_MODE });
		chmodSync(path, FILE_MODE);
		sweep();
		return true;
	} catch { return false; }
}

/** Append to a transcript that is still live; a file already removed is not recreated. */
export function appendLiveTranscript(path: string, line: string): void {
	try { if (existsSync(path)) appendFileSync(path, line); } catch {}
}

export function removeLiveFile(path: string): void { try { unlinkSync(path); } catch {} }

export function setPhoneCurrent(callSid: string): void {
	try {
		const link = phoneCurrentLink();
		removeLiveFile(link);
		symlinkSync(phoneTranscriptPath(callSid), link);
	} catch {}
}

/** The transcript the owner's current phone call writes to, or '' when none. */
export function readPhoneCurrent(): string {
	try { return readlinkSync(phoneCurrentLink()); } catch { return ''; }
}

/** The transcript a recording takes its subtitles from: the voice agent's or the phone call's, whichever was written last; '' when none. */
export function currentTranscriptPath(): string {
	const writtenAt = (p: string) => { try { return p ? statSync(p).mtimeMs : -1; } catch { return -1; } };
	const voice = voiceTranscriptPath(), phone = readPhoneCurrent();
	const voiceAt = writtenAt(voice), phoneAt = writtenAt(phone);
	if (voiceAt < 0 && phoneAt < 0) return '';
	return phoneAt > voiceAt ? phone : voice;
}

// A recording may run in another process than the call it reads (either server has the recording
// tools). Each recording writes its own marker `recording-<pid>-<n>` {pid, start, paths}; sweep()
// removes ended calls' files that no marker with a living owner names, and dead owners' markers.
const MARKER = /^recording-\d+-\d+$/;
let ownStart: string | null | undefined;
let markerSeq = 0;
let sweepTimer: ReturnType<typeof setInterval> | undefined;

/** Start time of a process: '' when it does not exist, null when `ps` cannot tell. */
export function startOf(pid: number): string | null {
	const env = { ...process.env, LC_ALL: 'C', TZ: 'UTC' };
	try { return execFileSync('ps', ['-o', 'lstart=', '-p', String(pid)], { encoding: 'utf8', env, stdio: ['ignore', 'pipe', 'ignore'] }).trim(); }
	catch (e) { return (e as { status?: number }).status === 1 ? '' : null; }
}

function ownerAlive(pid: number, start: string): boolean {
	const now = pid === process.pid ? (ownStart ??= startOf(pid)) : startOf(pid);
	if (now === null) { try { process.kill(pid, 0); return true; } catch { return false; } }
	return now !== '' && now === start;
}

/** A recording starts reading `path`; returns its marker id for releaseRecordingFile. */
export function markRecordingUses(path: string): string {
	const id = `recording-${process.pid}-${++markerSeq}`;
	try {
		ensureLiveTranscriptDir();
		ownStart ??= startOf(process.pid);
		writeFileSync(join(liveTranscriptDir(), id), JSON.stringify({ pid: process.pid, start: ownStart ?? '', paths: [path] }), { mode: FILE_MODE });
	} catch {}
	sweep();
	return id;
}

/** A recording stopped. */
export function releaseRecordingFile(id: string): void {
	if (MARKER.test(id)) removeLiveFile(join(liveTranscriptDir(), id));
	sweep();
}

/**
 * Remove markers of dead owners, then every ended call's file (with its `.ended` flag) that no living
 * marker names. Returns how many ended files still wait; while any do, a light timer sweeps again.
 */
export function sweep(): number {
	const dir = liveTranscriptDir();
	const held = new Set<string>();
	let names: string[] = [];
	try { names = readdirSync(dir); } catch {}
	for (const n of names.filter(n => MARKER.test(n))) {
		try {
			const m = JSON.parse(readFileSync(join(dir, n), 'utf8')) as { pid: number; start: string; paths: string[] };
			if (ownerAlive(m.pid, m.start)) m.paths.forEach(p => held.add(p)); else removeLiveFile(join(dir, n));
		} catch { removeOwned(join(dir, n)); }
	}
	let waiting = 0;
	for (const n of names.filter(n => n.endsWith('.txt.ended'))) {
		const file = join(dir, n.slice(0, -'.ended'.length));
		if (held.has(file)) waiting++; else { removeLiveFile(file); removeLiveFile(join(dir, n)); }
	}
	if (waiting > 0 && !sweepTimer) {
		sweepTimer = setInterval(() => { if (sweep() === 0 && sweepTimer) { clearInterval(sweepTimer); sweepTimer = undefined; } }, 60_000);
		sweepTimer.unref();
	}
	return waiting;
}

/** The call is over: its file goes now, or at the sweep after the last recording that reads it. */
export function endPhoneTranscript(callSid: string): void {
	const path = phoneTranscriptPath(callSid);
	if (readPhoneCurrent() === path) removeLiveFile(phoneCurrentLink());
	try { writeFileSync(`${path}.ended`, '', { mode: FILE_MODE }); } catch { removeLiveFile(path); }
	sweep();
}

function removeOwned(path: string, minAgeMs = 0): void {
	try {
		const st = lstatSync(path);
		if (st.isDirectory() || (myUid() !== undefined && st.uid !== myUid())) return;
		// For a link, the age that counts is the one of the file it points to.
		let mtime = st.mtimeMs;
		if (st.isSymbolicLink()) { try { mtime = statSync(path).mtimeMs; } catch {} }
		if (minAgeMs > 0 && Date.now() - mtime < minAgeMs) return;
		unlinkSync(path);
	} catch {}
}

/**
 * Remove earlier versions' files by exact name (and exact call-file shape), only those owned by this
 * user and not written to in the last 10 minutes (an older server may still be in a call).
 */
export function removeLegacyTmpTranscripts(bases: readonly string[] = ['/tmp', tmpdir()]): void {
	for (const base of new Set(bases)) {
		for (const n of LEGACY_NAMES) removeOwned(join(base, n), LEGACY_MIN_AGE_MS);
		try {
			for (const n of readdirSync(base)) if (LEGACY_CALL_FILE.test(n)) removeOwned(join(base, n), LEGACY_MIN_AGE_MS);
		} catch {}
	}
}

/** At start: remove what a crashed run of this kind left behind, plus old temp-folder files. */
export function removeLeftoverTranscripts(kind: 'voice' | 'phone', legacyBases?: readonly string[]): void {
	removeLegacyTmpTranscripts(legacyBases);
	const dir = liveTranscriptDir();
	if (kind === 'voice') {
		removeOwned(join(dir, 'voice.txt'));
		removeOwned(subtitleSrtPath());
	} else {
		removeOwned(phoneCurrentLink());
		// Every call file found at a phone server's start belongs to a call that is over.
		try {
			for (const n of readdirSync(dir)) if (PHONE_FILE.test(n)) writeFileSync(join(dir, `${n}.ended`), '', { mode: FILE_MODE });
		} catch {}
	}
	sweep();
}
