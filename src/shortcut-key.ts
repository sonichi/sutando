/** The key of a keyboard shortcut as an AppleScript term: one quoted character, or a named key. */

const NAMED_KEYS: Record<string, string> = { return: 'return', enter: 'return', tab: 'tab', space: 'space' };

/** The term to put after `keystroke`, or null when the key is not one this accepts. */
export function shortcutKeyTerm(key: string): string | null {
	if ([...key].length === 1) {
		if (/[\p{Cc}\p{Cf}]/u.test(key)) return null;
		return `"${key.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
	}
	return Object.hasOwn(NAMED_KEYS, key) ? NAMED_KEYS[key] : null;
}

const MODIFIERS: Record<string, string> = {
	cmd: 'command down', command: 'command down', shift: 'shift down',
	ctrl: 'control down', control: 'control down', alt: 'option down', option: 'option down',
};

/** The modifiers of a shortcut as AppleScript terms, or null when one of them is not known. */
export function shortcutModifierTerms(names: string[]): string[] | null {
	const terms: string[] = [];
	for (const name of names) {
		if (!Object.hasOwn(MODIFIERS, name)) return null;
		if (!terms.includes(MODIFIERS[name])) terms.push(MODIFIERS[name]);
	}
	return terms;
}
