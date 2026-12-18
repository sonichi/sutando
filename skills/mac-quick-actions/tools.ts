/** mac-quick-actions: voice tool declarations for small Mac jobs the voice agent used to hand to the core. */

import { homedir } from 'node:os';
import { z } from 'zod';
import type { ToolDefinition } from 'bodhi-realtime-agent';
import type { VoiceSurfaceContribution } from '../../src/skill-setup-runner.js';
import { isMacOS, macOSOnlyError } from '../../src/platform.js';
import { makeFolderAndMove, type Place } from './actions.js';

const ts = () => new Date().toLocaleTimeString('en-US', { hour12: false });

export const makeFolderAndMoveTool: ToolDefinition = {
	name: 'make_folder_and_move',
	description:
		'Make a folder on the Desktop, in Documents or in Downloads, and optionally move one file from that same ' +
		'place into it (a file only, not a folder). Use for: "create a folder named Bench on the Desktop", "make a folder called Taxes in ' +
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

/** Nothing goes on the shared tool table, which the phone agent also gets. */
export const tools: ToolDefinition[] = [];

/** The desk voice session only, and only on a Mac. */
export function voiceSurface(): VoiceSurfaceContribution {
	return { tools: isMacOS() ? [makeFolderAndMoveTool] : [] };
}
