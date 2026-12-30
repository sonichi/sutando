/** mac-quick-actions: voice tool declarations for small Mac jobs the voice agent used to hand to the core. */

import { homedir } from 'node:os';
import { z } from 'zod';
import type { ToolDefinition } from 'bodhi-realtime-agent';
import type { VoiceSurfaceContribution } from '../../src/skill-setup-runner.js';
import { isMacOS, macOSOnlyError } from '../../src/platform.js';
import { makeFolder, type Place } from './actions.js';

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

/** Nothing goes on the shared tool table, which the phone agent also gets. */
export const tools: ToolDefinition[] = [];

/** The desk voice session only, and only on a Mac. */
export function voiceSurface(): VoiceSurfaceContribution {
	return { tools: isMacOS() ? [makeFolderTool] : [] };
}
