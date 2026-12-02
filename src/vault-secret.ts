/**
 * Read a secret the owner stored with `vault set KEY …` from the Keychain item
 * that src/vault_intercept.py writes (`security add-generic-password -a sutando -s KEY`).
 *
 * TypeScript twin of src/channel_token.py's vault tier: a service that reads
 * its credentials from process.env alone makes `vault set` a no-op for it.
 * `envOrVault()` keeps the same order as the Python resolver — an exported
 * value (the sourced .env included) wins, the vault answers only when the
 * environment has nothing usable.
 *
 * Total on failure: no `security` binary, a locked keychain, a missing item
 * or a bad key name all read as '' — never a throw, never a log line that
 * carries the value.
 */
import { execFile, execFileSync } from 'node:child_process';

export const VAULT_KEYCHAIN_ACCOUNT = 'sutando';

// Keys double as env-var names (src/vault_intercept.py's _ENV_KEY_RE).
const ENV_KEY = /^[A-Za-z_][A-Za-z0-9_]*$/;

export type SecretExec = typeof execFileSync;

export function vaultSecret(key: string, exec: SecretExec = execFileSync): string {
	if (!ENV_KEY.test(key)) return '';
	try {
		const out = exec('security', ['find-generic-password', '-a', VAULT_KEYCHAIN_ACCOUNT, '-s', key, '-w'], {
			encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], timeout: 5_000,
		});
		return String(out).trim();
	} catch {
		return '';
	}
}

export type VaultLookupResult = { state: 'found' | 'absent' | 'error'; value: string };
export type AsyncSecretExec = (
	file: string, args: string[], opts: { timeout: number; encoding: 'utf8' },
	cb: (err: (Error & { code?: unknown }) | null, stdout: string) => void,
) => unknown;

// errSecItemNotFound: the item is absent, not unreadable.
const ITEM_NOT_FOUND = 44;

/** The secret under `key` without blocking the event loop: absent and unreadable are told apart. */
export function vaultLookup(key: string, exec: AsyncSecretExec = execFile as unknown as AsyncSecretExec): Promise<VaultLookupResult> {
	if (!ENV_KEY.test(key)) return Promise.resolve({ state: 'absent', value: '' });
	return new Promise((resolve) => {
		try {
			exec('security', ['find-generic-password', '-a', VAULT_KEYCHAIN_ACCOUNT, '-s', key, '-w'],
				{ timeout: 5_000, encoding: 'utf8' }, (err, stdout) => {
					if (!err) {
						const value = String(stdout).trim();
						resolve(value ? { state: 'found', value } : { state: 'absent', value: '' });
					} else resolve({ state: err.code === ITEM_NOT_FOUND ? 'absent' : 'error', value: '' });
				});
		} catch {
			resolve({ state: 'error', value: '' });
		}
	});
}

export function envOrVault(key: string, env: NodeJS.ProcessEnv = process.env, exec?: SecretExec): string {
	const fromEnv = (env[key] ?? '').trim();
	return fromEnv || vaultSecret(key, exec);
}
