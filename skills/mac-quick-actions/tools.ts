/** mac-quick-actions: voice tool declarations for small Mac jobs the voice agent used to hand to the core. */

import { homedir } from 'node:os';
import { z } from 'zod';
import type { ToolDefinition } from 'bodhi-realtime-agent';
import type { VoiceSurfaceContribution } from '../../src/skill-setup-runner.js';
import { isMacOS, macOSOnlyError } from '../../src/platform.js';
import { keystrokeOutcome } from '../../src/osascript-setup-hint.js';
import { textSize } from '../../src/text-size.js';
import { makeFolder, type Place } from './actions.js';
import { focusWindow, type OsascriptRunner } from './window.js';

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

export function createFocusWindowTool(run?: OsascriptRunner): ToolDefinition {
	return {
		name: 'focus_window',
		description:
			'Bring one open window to the front by its title, with no screenshot. Use for: "switch to the Budget ' +
			'window", "go to the window called Inbox", "show the Terminal window with the build". Instant: do NOT use ' +
			'work for this. It only raises the window; it clicks, types and closes nothing. To switch to an app as a ' +
			'whole, use switch_app. Results: ambiguous means several windows match: ask which one. not_found: say so.',
		parameters: z.object({
			title: z.string().describe('Words from the window\'s title, e.g. "Budget". The app name works when the user names only the app.'),
			app: z.string().optional().describe('Only look in this app, e.g. "Google Chrome", when the user names it.'),
		}),
		execution: 'inline',
		async execute(args) {
			const { title, app = '' } = args as { title: string; app?: string };
			if (!isMacOS()) return macOSOnlyError('focus_window');
			const r = await focusWindow(title, app, run);
			console.log(`${ts()} [QuickActions] focus_window title=${textSize(title)}${app ? ` in=${textSize(app)}` : ''} → ${r.status} scanned=${r.scanned ?? '?'} ${r.ms ?? '?'}ms`);
			if (r.status === 'not_trusted') {
				return { ...r, error: 'Accessibility permission is off for this app. Ask the user to turn it on in System Settings → Privacy & Security → Accessibility.' };
			}
			if (r.status === 'failed') return keystrokeOutcome('focus_window', r.error ?? 'failed');
			return r;
		},
	};
}

export const focusWindowTool = createFocusWindowTool();

/** Nothing goes on the shared tool table, which the phone agent also gets. */
export const tools: ToolDefinition[] = [];

/** The desk voice session only, and only on a Mac. */
export function voiceSurface(): VoiceSurfaceContribution {
	const offered = isMacOS() ? [makeFolderTool, focusWindowTool] : [];
	// Each one reports what it did, so the relay's turn check sends the core only what is left of the request.
	const actionFields = { make_folder: ['folder', 'place'], focus_window: ['title', 'app'] };
	return { tools: offered, actionTools: offered.map(t => t.name), actionFields };
}
