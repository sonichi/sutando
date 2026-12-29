/** How a log names a text without the text itself: "12 characters", "80 characters in 3 lines". */
export function textSize(text: string): string {
	const characters = [...text].length;
	const lines = text.split('\n').length;
	return `${characters} character${characters === 1 ? '' : 's'}${lines > 1 ? ` in ${lines} lines` : ''}`;
}
