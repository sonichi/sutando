/** mac-quick-actions: the work behind the voice tools, free of the voice runtime. */

import { existsSync, linkSync, lstatSync, mkdirSync, readdirSync, unlinkSync } from 'node:fs';
import { join, parse } from 'node:path';

export const PLACES = { desktop: 'Desktop', documents: 'Documents', downloads: 'Downloads' } as const;
export type Place = keyof typeof PLACES;

/** A plain file or folder name: one path segment, not hidden, nothing that walks the tree,
 *  and no control, format or slash-lookalike characters. */
export function isPlainName(name: string): boolean {
	const n = name.trim();
	return n.length > 0 && n.length <= 255 && !/[/\\:\p{Cc}\p{Cf}\u2215\uFF0F]/u.test(n) && !n.startsWith('.') && n !== '..';
}

/** What is at a path, without following a link; null when nothing is there. */
function kindAt(path: string): 'dir' | 'file' | 'other' | null {
	try {
		const st = lstatSync(path);
		return st.isDirectory() ? 'dir' : st.isFile() ? 'file' : 'other';
	} catch { return null; }
}

export interface MovePlan {
	status: 'ok' | 'invalid_name' | 'not_found' | 'ambiguous' | 'not_a_folder' | 'not_a_file' | 'already_there' | 'failed';
	folderPath?: string;
	from?: string;
	to?: string;
	candidates?: string[];
	error?: string;
}

/** Work out what would be made and moved, touching nothing. */
export function planFolderAndMove(home: string, place: Place, folder: string, file?: string): MovePlan {
	if (!isPlainName(folder)) return { status: 'invalid_name', error: `"${folder}" is not a plain folder name` };
	const base = join(home, PLACES[place]);
	const folderPath = join(base, folder.trim());
	const there = kindAt(folderPath);
	if (there !== null && there !== 'dir') {
		return { status: 'not_a_folder', folderPath, error: `"${folder}" exists there and is not a real folder` };
	}
	if (file === undefined || file.trim() === '') return { status: 'ok', folderPath };
	if (!isPlainName(file)) return { status: 'invalid_name', error: `"${file}" is not a plain file name` };
	const want = file.trim();
	let names: string[] = [];
	try { names = readdirSync(base).filter(n => !n.startsWith('.')); } catch { /* no such place */ }
	let match = names.find(n => n === want) ?? names.find(n => n.toLowerCase() === want.toLowerCase());
	if (!match) {
		const stems = names.filter(n => parse(n).name.toLowerCase() === want.toLowerCase());
		if (stems.length > 1) return { status: 'ambiguous', folderPath, candidates: stems.slice(0, 6) };
		match = stems[0];
	}
	if (!match) return { status: 'not_found', folderPath, error: `no "${want}" in ${PLACES[place]}` };
	if (match.toLowerCase() === folder.trim().toLowerCase()) return { status: 'invalid_name', error: 'a folder cannot be moved into itself' };
	if (kindAt(join(base, match)) !== 'file') return { status: 'not_a_file', folderPath, error: `"${match}" is not a file; only a file can be moved` };
	const to = join(folderPath, match);
	if (kindAt(to) !== null) return { status: 'already_there', folderPath, from: join(base, match), to, error: `"${match}" is already in "${folder}"` };
	return { status: 'ok', folderPath, from: join(base, match), to };
}

/** Make the folder, then move the file. The move links the file in and removes the old name,
 *  so something that appears at the destination meanwhile is never replaced. */
export function makeFolderAndMove(home: string, place: Place, folder: string, file?: string): MovePlan & { created?: boolean; moved?: string } {
	const plan = planFolderAndMove(home, place, folder, file);
	if (plan.status !== 'ok' || !plan.folderPath) return plan;
	const created = !existsSync(plan.folderPath);
	if (created) mkdirSync(plan.folderPath);
	if (plan.from && plan.to) {
		try {
			linkSync(plan.from, plan.to);
		} catch (err) {
			const code = (err as NodeJS.ErrnoException).code;
			if (code === 'EEXIST') return { ...plan, status: 'already_there', created };
			return { ...plan, status: 'failed', created, error: `the file could not be moved (${code ?? 'unknown error'})` };
		}
		unlinkSync(plan.from);
		return { ...plan, created, moved: parse(plan.to).base };
	}
	return { ...plan, created };
}
