/** An error as a log line may hold it: a JSON parse error quotes what it could not read, so only its name. */
export function errorForLog(err: unknown): string {
	if (err instanceof SyntaxError) return err.name;
	return err instanceof Error ? err.message : String(err);
}
