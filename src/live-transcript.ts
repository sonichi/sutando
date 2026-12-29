// Live call transcript files used for recording subtitles and pause/resume gating.
// One path owner for writers (voice agent, phone server) and readers (recording-tools):
// a 0700 folder under <workspace>/state, 0600 files, removed when the call ends.
import { appendFileSync, chmodSync, existsSync, lstatSync, mkdirSync, readFileSync, readdirSync, readlinkSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveWorkspace } from './workspace_default.js';

const DIR_MODE = 0o700;
const FILE_MODE = 0o600;
const PHONE_FILE = /^phone-[A-Za-z0-9_-]+\.(txt|txt\.ended)$/;
// Exact names written by earlier versions into the shared temp folders.
const LEGACY_NAMES = ['sutando-live-transcript.txt', 'sutando-live-transcript-voice.txt', 'sutando-live-transcript-subtitle.srt'];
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

// The recorder runs in the voice agent, the phone server is another process: the recorder
// names the file it reads in a marker, and the phone server leaves that file for it.
function recordingMarkerPath(): string { return join(liveTranscriptDir(), 'recording-active'); }

export function markRecordingUses(path: string): void {
	try { ensureLiveTranscriptDir(); writeFileSync(recordingMarkerPath(), path, { mode: FILE_MODE }); } catch {}
}

function recordingUses(): string {
	try { return readFileSync(recordingMarkerPath(), 'utf8'); } catch { return ''; }
}

/** A recording stopped: drop its marker, and remove its phone file if the call ended meanwhile. */
export function releaseRecordingFile(path: string): void {
	if (recordingUses() === path) removeLiveFile(recordingMarkerPath());
	const ended = `${path}.ended`;
	if (path && existsSync(ended)) { removeLiveFile(path); removeLiveFile(ended); }
}

export function endPhoneTranscript(callSid: string): void {
	const path = phoneTranscriptPath(callSid);
	if (readPhoneCurrent() === path) removeLiveFile(phoneCurrentLink());
	if (recordingUses() === path) {
		try { writeFileSync(`${path}.ended`, '', { mode: FILE_MODE }); return; } catch {}
	}
	removeLiveFile(path);
}

function removeOwned(path: string): void {
	try {
		const st = lstatSync(path);
		if (st.isDirectory() || (myUid() !== undefined && st.uid !== myUid())) return;
		unlinkSync(path);
	} catch {}
}

/** Remove earlier versions' files by exact name (and exact call-file shape), only those owned by this user. */
export function removeLegacyTmpTranscripts(bases: readonly string[] = ['/tmp', tmpdir()]): void {
	for (const base of new Set(bases)) {
		for (const n of LEGACY_NAMES) removeOwned(join(base, n));
		try {
			for (const n of readdirSync(base)) if (LEGACY_CALL_FILE.test(n)) removeOwned(join(base, n));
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
		removeOwned(recordingMarkerPath());
		return;
	}
	try {
		for (const n of readdirSync(dir)) if (PHONE_FILE.test(n)) removeOwned(join(dir, n));
	} catch {}
}
