/**
 * The voice library's `log` option: its lines without the words it quotes, which are the user's
 * (`text="…"` in the input-transcription line) and the instruction text after "Reinforcing directives: ".
 */
export function sessionLog(line: string): void {
	console.log(line.replace(/\btext="[\s\S]*"/, 'text="…"').replace(/(\bReinforcing directives: )[\s\S]*$/, '$1…'));
}
