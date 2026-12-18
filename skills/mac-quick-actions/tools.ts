/** mac-quick-actions: voice tool declarations for small Mac jobs the voice agent used to hand to the core. */

import { execFile } from 'node:child_process';
import { homedir } from 'node:os';
import { z } from 'zod';
import type { ToolDefinition } from 'bodhi-realtime-agent';
import type { VoiceSurfaceContribution } from '../../src/skill-setup-runner.js';
import { isMacOS, macOSOnlyError } from '../../src/platform.js';
import { MAIL_REPLY_DRAFT_SCRIPT, makeFolder, parseMailDraftOutput, type Place } from './actions.js';

const ts = () => new Date().toLocaleTimeString('en-US', { hour12: false });

export const makeFolderTool: ToolDefinition = {
	name: 'make_folder',
	description:
		'Make a new, empty folder on the Desktop, in Documents or in Downloads. Use for: "create a folder named ' +
		'Bench on the Desktop", "make a folder called Taxes in Documents". Instant: do NOT use work for this. ' +
		'It only makes the folder: it moves, renames, overwrites and deletes nothing. To put files into the ' +
		'folder, use work.',
	parameters: z.object({
		folder: z.string().describe('The folder name, e.g. "Bench". A plain name, not a path.'),
		place: z.enum(['desktop', 'documents', 'downloads']).optional().describe('Where the folder goes. Default: desktop.'),
	}),
	execution: 'inline',
	async execute(args) {
		const { folder, place = 'desktop' } = args as { folder: string; place?: Place };
		if (!isMacOS()) return macOSOnlyError('make_folder');
		const r = makeFolder(homedir(), place, folder);
		console.log(`${ts()} [QuickActions] make_folder ${place}/${folder} → ${r.status}`);
		return { ...r, folder: folder.trim(), place };
	},
};

export const mailReplyDraftTool: ToolDefinition = {
	name: 'mail_reply_draft',
	description:
		'Open a reply to the message selected in the Mail app and put the given text at the top of the draft. ' +
		'Use for: "reply saying I\'ll be there at 3", "draft a reply that I need one more day". Instant: do NOT use ' +
		'work for this. It NEVER sends: the draft stays open, and you tell the user it is ready to read and send. ' +
		'If clipboard_restored is false, tell the user their clipboard now holds the reply text. On not_ready or ' +
		'not_front nothing was pasted: say so, and try once more only if the user asks. ' +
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

/** Nothing goes on the shared tool table, which the phone agent also gets. */
export const tools: ToolDefinition[] = [];

/** The desk voice session only, and only on a Mac. */
export function voiceSurface(): VoiceSurfaceContribution {
	return { tools: isMacOS() ? [makeFolderTool, mailReplyDraftTool] : [] };
}
