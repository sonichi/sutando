/**
 * The voice library's `log` option: its lines without the words it quotes: the user's (`text="…"` in the
 * input-transcription line), both transcripts of a shadow-STT divergence, and the instruction text after
 * "Reinforcing directives: ".
 */
export function sessionLog(line: string): void {
	console.log(line
		.replace(/\btext="[\s\S]*"/, 'text="…"')
		.replace(/(\bDIVERGENCE turn=\S+ )live="[\s\S]*$/, '$1live="…" shadow="…"')
		.replace(/(\bReinforcing directives: )[\s\S]*$/, '$1…'));
}
