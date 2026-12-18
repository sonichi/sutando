/**
 * mac-quick-actions — direct voice tools for small Mac jobs the voice agent used to
 * hand to the core: make a folder and move a file into it, open a Mail reply draft.
 */

import { execFile } from 'node:child_process';
import { homedir } from 'node:os';
import { z } from 'zod';
import type { ToolDefinition } from 'bodhi-realtime-agent';
import { isMacOS, macOSOnlyError } from '../../src/platform.js';
import { MAIL_REPLY_DRAFT_SCRIPT, makeFolderAndMove, parseMailDraftOutput, type Place } from './actions.js';

const ts = () => new Date().toLocaleTimeString('en-US', { hour12: false });

export const makeFolderAndMoveTool: ToolDefinition = {
	name: 'make_folder_and_move',
	description:
		'Make a folder on the Desktop, in Documents or in Downloads, and optionally move one file from that same ' +
		'place into it. Use for: "create a folder named Bench on the Desktop", "make a folder called Taxes in ' +
		'Documents and move report.pdf into it". Instant: do NOT use work for this. It never overwrites or deletes. ' +
		'If it returns ambiguous, ask which candidate the user means and call again with that exact name.',
	parameters: z.object({
		folder: z.string().describe('The folder name, e.g. "Bench". A plain name, not a path.'),
		place: z.enum(['desktop', 'documents', 'downloads']).optional().describe('Where the folder goes and where the file is now. Default: desktop.'),
		file: z.string().optional().describe('Name of one file in that same place to move into the folder, e.g. "test.txt". Omit to only make the folder.'),
	}),
	execution: 'inline',
	async execute(args) {
		const { folder, place = 'desktop', file } = args as { folder: string; place?: Place; file?: string };
		if (!isMacOS()) return macOSOnlyError('make_folder_and_move');
		try {
			const r = makeFolderAndMove(homedir(), place, folder, file);
			console.log(`${ts()} [QuickActions] make_folder_and_move ${place}/${folder} file=${file ?? '-'} → ${r.status}`);
			const { folderPath: _f, from: _a, to: _b, ...spoken } = r;
			return { ...spoken, folder: folder.trim(), place };
		} catch (err) {
			return { status: 'failed', error: err instanceof Error ? err.message : String(err) };
		}
	},
};

export const mailReplyDraftTool: ToolDefinition = {
	name: 'mail_reply_draft',
	description:
		'Open a reply to the message selected in the Mail app and put the given text at the top of the draft. ' +
		'Use for: "reply saying I\'ll be there at 3", "draft a reply that I need one more day". Instant: do NOT use ' +
		'work for this. It NEVER sends: the draft stays open, and you tell the user it is ready to read and send. ' +
		'Write the reply as the user would, in their words; do not add a greeting or sign-off they did not ask for.',
	parameters: z.object({
		text: z.string().describe('The reply text to put in the draft.'),
		reply_all: z.boolean().optional().describe('Reply to everyone on the message. Default: reply to the sender only.'),
	}),
	execution: 'inline',
	timeout: 15_000,
	async execute(args) {
		const { text, reply_all } = args as { text: string; reply_all?: boolean };
		if (!isMacOS()) return macOSOnlyError('mail_reply_draft');
		if (!text.trim()) return { status: 'failed', error: 'no reply text given' };
		return new Promise(resolve => {
			execFile('osascript', ['-e', MAIL_REPLY_DRAFT_SCRIPT, text, reply_all ? 'all' : 'one'], { timeout: 12_000 }, (err, stdout) => {
				const r = err && !stdout
					? { status: 'failed' as const, error: err.message.split('\n')[0].slice(0, 200) }
					: parseMailDraftOutput(String(stdout));
				console.log(`${ts()} [QuickActions] mail_reply_draft → ${r.status}`);
				resolve(r.status === 'drafted' ? { ...r, sent: false } : r);
			});
		});
	},
};

export const tools: ToolDefinition[] = [makeFolderAndMoveTool, mailReplyDraftTool];
