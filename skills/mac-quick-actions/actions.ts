/**
 * mac-quick-actions — the work behind the voice tools, free of the voice runtime:
 * the folder-and-move plan and the Mail reply-draft script.
 */

import { existsSync, mkdirSync, readdirSync, renameSync, statSync } from 'node:fs';
import { join, parse } from 'node:path';

export const PLACES = { desktop: 'Desktop', documents: 'Documents', downloads: 'Downloads' } as const;
export type Place = keyof typeof PLACES;

/** A plain file or folder name: one path segment, not hidden, nothing that walks the tree. */
export function isPlainName(name: string): boolean {
	const n = name.trim();
	return n.length > 0 && n.length <= 255 && !/[/\\:\0]/.test(n) && !n.startsWith('.') && n !== '..';
}

export interface MovePlan {
	status: 'ok' | 'invalid_name' | 'not_found' | 'ambiguous' | 'not_a_folder' | 'already_there';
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
	if (existsSync(folderPath) && !statSync(folderPath).isDirectory()) {
		return { status: 'not_a_folder', folderPath, error: `"${folder}" exists there and is not a folder` };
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
	if (match === folder.trim()) return { status: 'invalid_name', error: 'a folder cannot be moved into itself' };
	const to = join(folderPath, match);
	if (existsSync(to)) return { status: 'already_there', folderPath, from: join(base, match), to, error: `"${match}" is already in "${folder}"` };
	return { status: 'ok', folderPath, from: join(base, match), to };
}

/** Make the folder, then move the file. Nothing is overwritten. */
export function makeFolderAndMove(home: string, place: Place, folder: string, file?: string): MovePlan & { created?: boolean; moved?: string } {
	const plan = planFolderAndMove(home, place, folder, file);
	if (plan.status !== 'ok' || !plan.folderPath) return plan;
	const created = !existsSync(plan.folderPath);
	if (created) mkdirSync(plan.folderPath);
	if (plan.from && plan.to) {
		if (existsSync(plan.to)) return { ...plan, status: 'already_there', created };
		renameSync(plan.from, plan.to);
		return { ...plan, created, moved: parse(plan.to).base };
	}
	return { ...plan, created };
}

/** argv: reply text, "all" or "one". Opens the reply window and pastes; there is no send in it. */
export const MAIL_REPLY_DRAFT_SCRIPT = `
on run argv
	set replyText to item 1 of argv
	set toAll to (item 2 of argv) is "all"
	tell application "Mail"
		set picked to selection
		if (count of picked) is 0 then return "no_selection"
		set original to item 1 of picked
		set theSubject to subject of original
		if toAll then
			set draft to reply original with opening window and reply to all
		else
			set draft to reply original with opening window
		end if
		activate
	end tell
	delay 0.6
	set saved to the clipboard as text
	set the clipboard to replyText
	tell application "System Events" to keystroke "v" using {command down}
	delay 0.2
	set the clipboard to saved
	return "drafted" & tab & theSubject
end run
`;

export function parseMailDraftOutput(stdout: string): { status: 'drafted' | 'no_selection' | 'failed'; subject?: string; error?: string } {
	const out = stdout.trim();
	if (out === 'no_selection') return { status: 'no_selection', error: 'No message is selected in Mail.' };
	if (out.startsWith('drafted\t')) return { status: 'drafted', subject: out.slice('drafted\t'.length) };
	return { status: 'failed', error: `unexpected Mail answer: ${out.slice(0, 120)}` };
}
