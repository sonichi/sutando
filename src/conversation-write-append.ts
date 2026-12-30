/**
 * Appends one line to conversation.log: the folder is created when missing, and a write that still
 * fails is reported on one console line (at most one a minute), never thrown.
 */
import { appendFileSync, mkdirSync } from 'node:fs';
import { appendFile, mkdir } from 'node:fs/promises';
import { dirname } from 'node:path';

const REPORT_EVERY_MS = 60_000;
let lastReport = 0;

function report(path: string, e: unknown): void {
	const now = Date.now();
	if (now - lastReport < REPORT_EVERY_MS) return;
	lastReport = now;
	console.error(`[conversation-log] append failed (${(e as NodeJS.ErrnoException)?.code ?? 'error'}): ${path}`);
}

const missing = (e: unknown): boolean => (e as NodeJS.ErrnoException)?.code === 'ENOENT';

export function appendLine(path: string, line: string): void {
	try {
		try { appendFileSync(path, line); }
		catch (e) {
			if (!missing(e)) throw e;
			mkdirSync(dirname(path), { recursive: true });
			appendFileSync(path, line);
		}
	} catch (e) { report(path, e); }
}

export async function appendLineAsync(path: string, line: string): Promise<void> {
	try {
		try { await appendFile(path, line); }
		catch (e) {
			if (!missing(e)) throw e;
			await mkdir(dirname(path), { recursive: true });
			await appendFile(path, line);
		}
	} catch (e) { report(path, e); }
}

/** For tests: the next failure is reported again at once. */
export function resetAppendReports(): void { lastReport = 0; }
