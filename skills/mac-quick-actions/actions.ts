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

/** argv: reply text, "all" or "one". Opens the reply window and pastes; there is no send in it. */
export const MAIL_REPLY_DRAFT_SCRIPT = `
on run argv
	set replyText to item 1 of argv
	set toAll to (item 2 of argv) is "all"
	tell application "System Events" to set windowsBefore to count of windows of process "Mail"
	tell application "Mail"
		set picked to selection
		if (count of picked) is 0 then return "no_selection"
		set original to item 1 of picked
		if toAll then
			reply original with opening window and reply to all
		else
			reply original with opening window
		end if
		activate
	end tell
	set ready to false
	repeat 25 times
		tell application "System Events"
			if (frontmost of process "Mail") and ((count of windows of process "Mail") > windowsBefore) then set ready to true
		end tell
		if ready then exit repeat
		delay 0.2
	end repeat
	if not ready then return "not_ready"
	set kept to true
	try
		set saved to (the clipboard as record)
	on error
		set kept to false
	end try
	set the clipboard to replyText
	delay 0.1
	set pasted to false
	tell application "System Events"
		if frontmost of process "Mail" then
			keystroke "v" using {command down}
			set pasted to true
		end if
	end tell
	delay 0.3
	set clip to "restored"
	if kept then
		try
			set the clipboard to saved
		on error
			set clip to "not_restored"
		end try
	else
		set clip to "not_restored"
	end if
	if not pasted then return "not_front" & tab & clip
	return "drafted" & tab & clip
end run
`;

export interface MailDraftResult {
	status: 'drafted' | 'no_selection' | 'not_ready' | 'not_front' | 'failed';
	/** False when what was on the clipboard before could not be put back. */
	clipboard_restored?: boolean;
	error?: string;
}

/** Read the script's answer. Only "drafted" means text went into a reply window. */
export function parseMailDraftOutput(stdout: string): MailDraftResult {
	const [head, clip] = stdout.trim().split('\t');
	const clipboard_restored = clip === undefined ? undefined : clip === 'restored';
	if (head === 'no_selection') return { status: 'no_selection', error: 'No message is selected in Mail.' };
	if (head === 'not_ready') return { status: 'not_ready', error: 'The reply window did not open in time. Nothing was pasted.' };
	if (head === 'not_front') return { status: 'not_front', clipboard_restored, error: 'Mail was not in front, so nothing was pasted. A reply window may be open.' };
	if (head === 'drafted' && clip !== undefined) return { status: 'drafted', clipboard_restored };
	return { status: 'failed', error: `unexpected Mail answer: ${stdout.trim().slice(0, 120)}` };
}

/** The osascript arguments for a reply draft. "--" ends option parsing, so reply text that
 *  starts with a dash is text and never an option. */
export function mailDraftArgs(text: string, replyAll: boolean): string[] {
	return ['-e', MAIL_REPLY_DRAFT_SCRIPT, '--', text, replyAll ? 'all' : 'one'];
}
