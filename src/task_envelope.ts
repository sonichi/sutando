/**
 * task_envelope.ts — TypeScript mirror of src/task_envelope.py's stamping
 * half, for the TS task writers (voice delegation seam, context-drop,
 * wearable). Wire format, key location, and canonical-slot rules are the
 * Python module's; the cross-language parity test pins them together.
 * Verification stays Python-only — consumers are Python, so TS never
 * needs (and does not get) a verify path.
 */
import { createHmac, randomBytes } from 'node:crypto';
import { linkSync, mkdirSync, readFileSync, unlinkSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { requirePython } from './python-binary.js';
import { repoSrcScriptPath } from './sutando_config.js';
import { resolveWorkspace } from './workspace_default.js';

const STAMP_PREFIX = 'envelope_hmac: v1:';
const KEY_SCRIPT = repoSrcScriptPath('task_envelope.py', dirname(fileURLToPath(import.meta.url)));

export function keyPath(workspace?: string): string {
	return join(workspace ?? resolveWorkspace(), 'state', 'auth', 'task-hmac.key');
}

function parseKey(text: string, p: string): Buffer {
	// Buffer.from(..,'hex') never throws: an empty or malformed key file
	// silently yields a short (even zero-length) key that stamps envelopes
	// no verifier accepts. Reject anything but exactly 32 bytes of hex.
	const key = Buffer.from(text, 'hex');
	if (text.length !== 64 || key.length !== 32) {
		throw new Error(`invalid task-hmac key at ${p} (want 64 hex chars, got ${text.length})`);
	}
	return key;
}

/** Makes the key through `task_envelope.py ensure-key`, which creates it private; throws when it cannot. */
export type KeyCreator = (workspace: string) => void;
const pythonCreator: KeyCreator = (workspace) => {
	execFileSync(requirePython(), [KEY_SCRIPT, 'ensure-key', workspace], { timeout: 15_000, stdio: 'ignore' });
};
let createKey: KeyCreator = pythonCreator;
/** For tests: the creator used on Windows; no argument restores the real one. */
export function setKeyCreatorForTests(creator?: KeyCreator): void {
	createKey = creator ?? pythonCreator;
}

function loadOrCreateKey(workspace?: string): Buffer {
	const p = keyPath(workspace);
	let text: string | null = null;
	try {
		text = readFileSync(p, 'utf-8').trim();
	} catch { /* no key yet — create below */ }
	if (text === null) {
		mkdirSync(dirname(p), { recursive: true });
		if (process.platform === 'win32') {
			// A file mode protects nothing on Windows: the Python writer makes the key, or nothing does.
			createKey(workspace ?? resolveWorkspace());
		} else {
			// Complete bytes land in a tmp file first; link() publishes atomically
			// with first-writer-wins — a reader can never see a partial key.
			const tmp = `${p}.tmp-${process.pid}-${randomBytes(6).toString('hex')}`;
			writeFileSync(tmp, randomBytes(32).toString('hex'), { mode: 0o600, flag: 'wx' });
			try {
				linkSync(tmp, p);
			} catch { /* concurrent creator won — read theirs */ } finally {
				try { unlinkSync(tmp); } catch { /* already gone */ }
			}
		}
		text = readFileSync(p, 'utf-8').trim();
	}
	return parseKey(text, p);
}

/** Canonical slot only (line 0, or line 1 after `id:`) — a stamp-shaped
 *  line anywhere else is user content and must survive byte-identically. */
function stripStamp(text: string): { body: string; mac: string | null } {
	const lines = text.split('\n');
	for (const i of [0, 1]) {
		if (i < lines.length && lines[i].startsWith(STAMP_PREFIX)
			&& (i === 0 || lines[0].startsWith('id:'))) {
			const mac = lines[i].slice(STAMP_PREFIX.length).trim();
			return { body: [...lines.slice(0, i), ...lines.slice(i + 1)].join('\n'), mac };
		}
	}
	return { body: text, mac: null };
}

function mac(bodyWithoutStamp: string, key: Buffer): string {
	return createHmac('sha256', key).update(bodyWithoutStamp, 'utf-8').digest('hex');
}

/** Mirror of Python stamp_text: fresh stamp after the `id:` line (slot 1),
 *  else at line 0; a pre-existing canonical stamp is replaced, never doubled. */
export function stampText(text: string, workspace?: string): string {
	const { body } = stripStamp(text);
	const key = loadOrCreateKey(workspace);
	const lines = body.split('\n');
	const at = lines.length > 0 && lines[0].startsWith('id:') ? 1 : 0;
	lines.splice(at, 0, STAMP_PREFIX + mac(body, key));
	return lines.join('\n');
}

/** Fail-open wrapper for writer edges: a stamping error costs the stamp,
 *  never the task write. */
export function tryStampText(text: string, workspace?: string): string {
	try {
		return stampText(text, workspace);
	} catch {
		return text;
	}
}
