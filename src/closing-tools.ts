/**
 * Tools of the voice agent that must not run while a goodbye closes the session: they act towards
 * other people, on the computer in front of the person, or delete. Every other tool keeps working,
 * so "Goodbye. Oh, and add milk to my list" is still served.
 */

/** Refused in the closing window. A tool in neither list runs: one only a user's own skill folder provides is not known here. */
export const OUTWARD_TOOLS: readonly string[] = [
	'call_contact', 'join_gmeet', 'join_zoom', 'summon',
	'send_message', 'add_comment', 'write_page', 'run_room_action',
	'type_text', 'press_key', 'click', 'click_control', 'close_tab', 'open_url', 'open_file',
	'delete_note',
];

/** Every other tool the voice agent is shown; the test fails for a tool listed in neither. */
export const CLOSING_SAFE_TOOLS: readonly string[] = [
	'work', 'get_task_status', 'switch_mode', 'scroll', 'switch_tab', 'switch_app', 'capture_screen', 'volume', 'brightness',
	'clipboard', 'cancel_task', 'toggle_tasks', 'get_current_time', 'get_core_status', 'lookup_meeting_id', 'describe_screen',
	'point_at', 'record_screen_with_narration', 'screen_record', 'scroll_and_describe', 'play_video', 'pause_video', 'resume_video',
	'replay_video', 'close_video', 'show_view', 'read_note', 'save_note', 'recent_context', 'send_vision_frame', 'start_vision',
	'stop_vision', 'set_active_artifact', 'query_active_artifact', 'clear_active_artifact', 'switch_voice_config', 'slide_control',
	'fullscreen', 'create_chat_task', 'triage_email', 'read_email', 'search_email', 'add_to_vault', 'run_dream',
	'activate_screen_companion', 'deactivate_screen_companion', 'vision_query', 'take_note', 'look_up_reference', 'dismiss',
	'make_folder', 'navigate_ui', 'current_room', 'read_room', 'search_room', 'search_commons', 'read_page', 'list_rooms',
	'navigate_space', 'find_room_actions', 'describe_room_action',
];

export const CLOSING_REFUSAL = {
	error: 'session_closing',
	message: 'Nothing was done: the person had already said goodbye. Ask whether they still want it before anything else.',
};

/** The same tools, with an outward one answering CLOSING_REFUSAL while `closing()` is true. */
export function refuseOutwardWhileClosing<T extends { name: string; execute: (...a: any[]) => any }>(tools: readonly T[], closing: () => boolean): T[] {
	const outward = new Set(OUTWARD_TOOLS);
	return tools.map((t) => !outward.has(t.name) ? t : { ...t, execute: (...a: any[]) => (closing() ? CLOSING_REFUSAL : t.execute(...a)) });
}
