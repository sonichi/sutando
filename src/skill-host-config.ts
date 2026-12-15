// The host skill-config.json tier for the TS loader. src/skill_config.py owns the precedence
// (CLI > env > .env > this file > manifest default); this mirrors its file reader.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { resolveHostLabel } from './util_paths.js';

export type HostSkillConfig = Record<string, Record<string, string>>;

const warnedBadFiles = new Set<string>();

export function hostSkillConfigPath(workspace: string, host: string = resolveHostLabel()): string {
	return join(workspace, 'hosts', host, 'skill-config.json');
}

/** `{"<skill>": {"KEY": "value"}}` from this host's file; {} when missing, unreadable or invalid. */
export function readHostSkillConfig(workspace: string, host?: string): HostSkillConfig {
	let path: string;
	let text: string;
	try {
		path = hostSkillConfigPath(workspace, host);
		text = readFileSync(path, 'utf8');
	} catch {
		return {};
	}
	let data: unknown;
	try {
		data = JSON.parse(text);
	} catch (err) {
		if (!warnedBadFiles.has(path)) {
			warnedBadFiles.add(path);
			console.warn(`[skill-config] ignoring ${path}: invalid JSON (${err instanceof Error ? err.message : err})`);
		}
		return {};
	}
	if (!data || typeof data !== 'object' || Array.isArray(data)) return {};
	const out: HostSkillConfig = {};
	for (const [skill, entry] of Object.entries(data as Record<string, unknown>)) {
		if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue;
		const keys: Record<string, string> = {};
		for (const [k, v] of Object.entries(entry as Record<string, unknown>)) if (typeof v === 'string') keys[k] = v;
		out[skill] = keys;
	}
	return out;
}

/** A manifest's `local_only_config`: keys the synced host file may not set. Malformed refuses them all. */
export function localOnlyKeys(raw: unknown): Set<string> | 'all' {
	if (raw === undefined) return new Set();
	if (!Array.isArray(raw) || !raw.every((k) => typeof k === 'string')) return 'all';
	return new Set(raw as string[]);
}

/** The manifest's declared defaults, each replaced by a non-empty host value for a key not local-only. */
export function skillConfigDefaults(
	declared: Record<string, string> | undefined,
	host: Record<string, string> | undefined,
	localOnly: unknown = undefined,
): Record<string, string> {
	const refused = localOnlyKeys(localOnly);
	const out: Record<string, string> = {};
	for (const [k, v] of Object.entries(declared || {})) {
		const hv = refused === 'all' || refused.has(k) ? '' : host?.[k]?.trim();
		out[k] = hv ? hv : v;
	}
	return out;
}

/** The loader's step for one manifest: set each resolved default only where `env` lacks the key. */
export function applySkillConfig(
	declared: Record<string, string> | undefined,
	host: Record<string, string> | undefined,
	localOnly: unknown = undefined,
	env: NodeJS.ProcessEnv = process.env,
): void {
	for (const [k, v] of Object.entries(skillConfigDefaults(declared, host, localOnly))) {
		if (env[k] === undefined) env[k] = v;
	}
}
