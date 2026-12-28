/** mac-quick-actions: the work behind the voice tools, free of the voice runtime. */

import { lstatSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';

export const PLACES = { desktop: 'Desktop', documents: 'Documents', downloads: 'Downloads' } as const;
export type Place = keyof typeof PLACES;

/** A plain folder name: one path segment, not hidden, nothing that walks the tree,
 *  and no control, format or slash-lookalike characters. */
export function isPlainName(name: string): boolean {
	const n = name.trim();
	return n.length > 0 && n.length <= 255 && !/[/\\:\p{Cc}\p{Cf}∕／]/u.test(n) && !n.startsWith('.') && n !== '..';
}

/** What is at a path, without following a link; null when nothing is there. */
function kindAt(path: string): 'dir' | 'file' | 'other' | null {
	try {
		const st = lstatSync(path);
		return st.isDirectory() ? 'dir' : st.isFile() ? 'file' : 'other';
	} catch { return null; }
}

export interface FolderResult {
	status: 'ok' | 'invalid_name' | 'place_unavailable' | 'not_a_folder' | 'failed';
	/** True when this call made the folder; false when it was already there. */
	created?: boolean;
	error?: string;
}

/** Make one folder directly inside a place. Creating a folder replaces nothing and follows no link. */
export function makeFolder(home: string, place: Place, folder: string): FolderResult {
	if (!isPlainName(folder)) return { status: 'invalid_name', error: `"${folder}" is not a plain folder name` };
	const base = join(home, PLACES[place]);
	if (kindAt(base) !== 'dir') return { status: 'place_unavailable', error: `${PLACES[place]} is not a real folder on this Mac` };
	const folderPath = join(base, folder.trim());
	const there = kindAt(folderPath);
	if (there === 'dir') return { status: 'ok', created: false };
	if (there !== null) return { status: 'not_a_folder', error: `"${folder}" exists there and is not a real folder` };
	try {
		mkdirSync(folderPath);
	} catch (err) {
		const code = (err as NodeJS.ErrnoException).code;
		if (code === 'EEXIST') return kindAt(folderPath) === 'dir' ? { status: 'ok', created: false } : { status: 'not_a_folder', error: `"${folder}" exists there and is not a real folder` };
		return { status: 'failed', error: `the folder could not be made (${code ?? 'unknown error'})` };
	}
	return { status: 'ok', created: true };
}
