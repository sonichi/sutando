import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, describe, it } from 'node:test';
import { applySkillConfig, hostSkillConfigPath, readHostSkillConfig, skillConfigDefaults } from '../src/skill-host-config.js';

// The voice-agent loader's host skill-config.json tier: it replaces a manifest default, below env.

const ws = mkdtempSync(join(tmpdir(), 'skill-host-config-'));
after(() => rmSync(ws, { recursive: true, force: true }));
const HOST = 'fixture-host';
function writeHost(text: string): void {
	mkdirSync(join(ws, 'hosts', HOST), { recursive: true });
	writeFileSync(hostSkillConfigPath(ws, HOST), text);
}

describe('host skill-config.json', () => {
	it('lives under the workspace, per host', () => {
		assert.equal(hostSkillConfigPath(ws, HOST), join(ws, 'hosts', HOST, 'skill-config.json'));
	});

	it('a missing file reads as empty', () => {
		assert.deepEqual(readHostSkillConfig(join(ws, 'nowhere'), HOST), {});
	});

	it('invalid JSON warns once and reads as empty', () => {
		writeHost('{not json');
		const warn = console.warn;
		let warnings = 0;
		console.warn = () => { warnings++; };
		try {
			assert.deepEqual(readHostSkillConfig(ws, HOST), {});
			assert.deepEqual(readHostSkillConfig(ws, HOST), {});
		} finally {
			console.warn = warn;
		}
		assert.equal(warnings, 1);
	});

	it('a host value replaces only a declared default, and an empty one falls through', () => {
		writeHost(JSON.stringify({ 'fixture-skill': { FIXTURE_ROOM: 'from-host', FIXTURE_OTHER: ' ', UNDECLARED: 'x', N: 1 } }));
		const host = readHostSkillConfig(ws, HOST)['fixture-skill'];
		assert.deepEqual(skillConfigDefaults({ FIXTURE_ROOM: 'from-manifest', FIXTURE_OTHER: 'd' }, host),
			{ FIXTURE_ROOM: 'from-host', FIXTURE_OTHER: 'd' });
		assert.deepEqual(skillConfigDefaults({ A: 'a' }, undefined), { A: 'a' });
	});

	it('the loader step sets the host value below env', () => {
		writeHost(JSON.stringify({ 'fixture-skill': { FIXTURE_ROOM: 'from-host' } }));
		const host = readHostSkillConfig(ws, HOST)['fixture-skill'];
		const env: NodeJS.ProcessEnv = {};
		applySkillConfig({ FIXTURE_ROOM: 'from-manifest', FIXTURE_OTHER: 'd' }, host, undefined, env);
		assert.deepEqual(env, { FIXTURE_ROOM: 'from-host', FIXTURE_OTHER: 'd' });
		const set: NodeJS.ProcessEnv = { FIXTURE_ROOM: 'from-env', FIXTURE_OTHER: '' };
		applySkillConfig({ FIXTURE_ROOM: 'from-manifest', FIXTURE_OTHER: 'd' }, host, undefined, set);
		assert.deepEqual(set, { FIXTURE_ROOM: 'from-env', FIXTURE_OTHER: '' });
	});

	it('a local-only key is never taken from the host file; a malformed list refuses every key', () => {
		const host = { GRANT: '1', ROOM: 'from-host' };
		const declared = { GRANT: '0', ROOM: 'from-manifest' };
		const env: NodeJS.ProcessEnv = {};
		applySkillConfig(declared, host, ['GRANT'], env);
		assert.deepEqual(env, { GRANT: '0', ROOM: 'from-host' });
		assert.deepEqual(skillConfigDefaults(declared, host, 'GRANT'), declared);
		assert.deepEqual(skillConfigDefaults(declared, host, [1]), declared);
	});

	it('the voice-agent loader reads this host file from its workspace and applies it per skill', () => {
		const src = readFileSync(join(import.meta.dirname ?? '.', '..', 'src/inline-tools.ts'), 'utf-8');
		assert.match(src, /const hostConfig = readHostSkillConfig\(WORKSPACE_DIR\);/);
		assert.match(src, /applySkillConfig\(manifest\.config, hostConfig\[manifest\.name \|\| dirName\], manifest\.local_only_config\);/);
	});
});
