/** mac-quick-actions: the work behind the voice tools, free of the voice runtime. */

import { linkSync, lstatSync, mkdirSync, readdirSync, realpathSync, unlinkSync } from 'node:fs';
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
	status: 'ok' | 'invalid_name' | 'place_unavailable' | 'not_found' | 'ambiguous' | 'not_a_folder' | 'not_a_file' | 'already_there' | 'failed';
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
	if (kindAt(base) !== 'dir') return { status: 'place_unavailable', error: `${PLACES[place]} is not a real folder on this Mac` };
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

/** Which object is at a path, without following a link; '' when nothing is there. */
function identityAt(path: string): string {
	try {
		const st = lstatSync(path);
		return `${st.dev}:${st.ino}`;
	} catch { return ''; }
}

/** The two filesystem calls the move makes; tests replace them to stand in for a race. */
export interface MoveOps { link: (from: string, to: string) => void; unlink: (path: string) => void }
const REAL_OPS: MoveOps = { link: linkSync, unlink: unlinkSync };

/** Make the folder, then move the file. The file is linked in (which never replaces) and checked
 *  to be the same object, inside the same real folders, before the old name is removed. */
export function makeFolderAndMove(home: string, place: Place, folder: string, file?: string, ops: MoveOps = REAL_OPS): MovePlan & { created?: boolean; moved?: string } {
	const plan = planFolderAndMove(home, place, folder, file);
	if (plan.status !== 'ok' || !plan.folderPath) return plan;
	const base = join(home, PLACES[place]);
	const baseId = identityAt(base);
	const created = kindAt(plan.folderPath) === null;
	if (created) mkdirSync(plan.folderPath);
	const folderId = identityAt(plan.folderPath);
	if (kindAt(plan.folderPath) !== 'dir') return { ...plan, status: 'not_a_folder', created };
	if (!plan.from || !plan.to) return { ...plan, created };

	const fail = (error: string) => ({ ...plan, status: 'failed' as const, created, error });
	const sourceId = identityAt(plan.from);
	if (kindAt(plan.from) !== 'file' || !sourceId) return fail('the file changed before it could be moved');
	try {
		ops.link(plan.from, plan.to);
	} catch (err) {
		const code = (err as NodeJS.ErrnoException).code;
		if (code === 'EEXIST') return { ...plan, status: 'already_there', created };
		return fail(`the file could not be moved (${code ?? 'unknown error'})`);
	}
	// From here the file has two names. Remove the new one again unless every check holds.
	const undo = (error: string) => {
		if (identityAt(plan.to!) === sourceId) { try { ops.unlink(plan.to!); } catch { /* reported below */ } }
		return fail(error);
	};
	let inside = false;
	try { inside = realpathSync(plan.to) === join(realpathSync(base), parse(plan.folderPath).base, parse(plan.to).base); } catch { /* not inside */ }
	if (!inside || identityAt(base) !== baseId || identityAt(plan.folderPath) !== folderId || kindAt(plan.folderPath) !== 'dir') {
		return undo('the folder changed while the file was being moved; nothing was moved');
	}
	if (identityAt(plan.to) !== sourceId || identityAt(plan.from) !== sourceId) {
		return undo('the file changed while it was being moved; nothing was moved');
	}
	try {
		ops.unlink(plan.from);
	} catch (err) {
		return undo(`the old name could not be removed (${(err as NodeJS.ErrnoException).code ?? 'unknown error'}); nothing was moved`);
	}
	return { ...plan, created, moved: parse(plan.to).base };
}
