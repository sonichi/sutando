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

/** argv: reply text, "all" or "one". Opens the reply and sets its text through Mail itself:
 *  no paste, no keystroke, no clipboard. There is no send in it. */
export const MAIL_REPLY_DRAFT_SCRIPT = `
on run argv
	set replyText to item 1 of argv
	set toAll to (item 2 of argv) is "all"
	tell application "Mail"
		set picked to selection
		if (count of picked) is 0 then return "no_selection"
		set original to item 1 of picked
		if toAll then
			set draft to reply original with opening window and reply to all
		else
			set draft to reply original with opening window
		end if
		activate
		delay 0.8
		try
			set content of draft to replyText & return & return & (content of draft)
		on error
			return "opened_empty"
		end try
		delay 0.3
		set landed to false
		try
			set landed to ((content of draft) contains replyText)
		end try
	end tell
	if landed then return "drafted"
	return "opened_empty"
end run
`;

export interface MailDraftResult {
	/** drafted: the text is in the reply. opened_empty: the reply is open without it. */
	status: 'drafted' | 'opened_empty' | 'no_selection' | 'failed';
	error?: string;
}

/** Read the script's answer. Only "drafted" means the text is in the reply. */
export function parseMailDraftOutput(stdout: string): MailDraftResult {
	const out = stdout.trim();
	if (out === 'drafted') return { status: 'drafted' };
	if (out === 'opened_empty') return { status: 'opened_empty', error: 'The reply is open, but the text could not be put in it.' };
	if (out === 'no_selection') return { status: 'no_selection', error: 'No message is selected in Mail.' };
	return { status: 'failed', error: `unexpected Mail answer: ${out.slice(0, 120)}` };
}

/** The osascript arguments for a reply draft. "--" ends option parsing, so reply text that
 *  starts with a dash is text and never an option. */
export function mailDraftArgs(text: string, replyAll: boolean): string[] {
	return ['-e', MAIL_REPLY_DRAFT_SCRIPT, '--', text, replyAll ? 'all' : 'one'];
}
