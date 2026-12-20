/** Which voice tools answer a turn themselves, so the relay agent's turn check does not also send that turn
 *  to the core. Dependency-free so the set is testable without the voice runtime. */

/** Inline tools that carry out the user's request on this computer. Looking (describe_screen) is not one:
 *  what was seen may still need the core. */
export const SCREEN_ACTION_TOOLS: readonly string[] = [
	'switch_app', 'open_url', 'open_file', 'switch_tab', 'close_tab',
	'type_text', 'press_key', 'scroll', 'click', 'click_control',
];

/** The skills' answering tools, cancel_task, and the screen actions. A status call stays out: a request the
 *  voice model routed to get_task_status still reaches the turn check. */
export function answeringToolNames(fromSkills: readonly string[]): Set<string> {
	return new Set([...fromSkills, 'cancel_task', ...SCREEN_ACTION_TOOLS]);
}
