import assert from 'node:assert/strict';
import childProcess from 'node:child_process';
import { syncBuiltinESMExports } from 'node:module';
import { afterEach, it, mock } from 'node:test';
import { clipboardRead, clipboardWrite } from '../src/platform.js';

const platform = Object.getOwnPropertyDescriptor(process, 'platform')!;
afterEach(() => {
	mock.restoreAll();
	syncBuiltinESMExports();
	Object.defineProperty(process, 'platform', platform);
});

function powershell(result: object) {
	Object.defineProperty(process, 'platform', { value: 'win32' });
	const calls: { args: string[]; input?: string; timeout?: number }[] = [];
	mock.restoreAll();
	mock.method(childProcess, 'spawnSync', (_file: string, args: string[], options: { input?: string; timeout?: number }) => {
		calls.push({ args, input: options.input, timeout: options.timeout });
		return result;
	});
	syncBuiltinESMExports();
	return calls;
}

it('a failed command is an error with the first line that PowerShell wrote', () => {
	powershell({ status: 1, stdout: 'partial', stderr: 'Set-Clipboard : The clipboard is busy.\r\nAt line:1 char:1\r\n' });
	assert.throws(() => clipboardWrite('text'), /^Error: Set-Clipboard : The clipboard is busy\.$/);
	assert.throws(clipboardRead, /The clipboard is busy\.$/);
	powershell({ status: 2, stdout: '', stderr: '' });
	assert.throws(clipboardRead, /PowerShell exit code 2/);
});

it('a write that ran out of time says that the text may be there', () => {
	powershell({ status: null, error: Object.assign(new Error('spawnSync powershell.exe ETIMEDOUT'), { code: 'ETIMEDOUT' }) });
	assert.throws(() => clipboardWrite('text'), /ETIMEDOUT\. The text may have been copied anyway/);
	assert.throws(clipboardRead, /ETIMEDOUT$/);
	powershell({ status: null, signal: 'SIGTERM' });
	assert.throws(clipboardRead, /PowerShell was stopped/);
});

it('a write that never started, or failed before it read the text, does not say so', () => {
	powershell({ status: null, error: Object.assign(new Error('spawnSync powershell.exe ENOENT'), { code: 'ENOENT' }) });
	assert.throws(() => clipboardWrite('text'), /ENOENT$/);
	powershell({ status: 0, stdout: '', error: Object.assign(new Error('spawnSync powershell.exe EPIPE'), { code: 'EPIPE' }) });
	assert.throws(() => clipboardWrite('text'), /EPIPE$/);
	powershell({ status: 1, stderr: 'It is blocked.\r\n', error: Object.assign(new Error('spawnSync powershell.exe EPIPE'), { code: 'EPIPE' }) });
	assert.throws(() => clipboardWrite('text'), /^Error: It is blocked\.$/);
});

it('an empty clipboard is not an error, and both commands stop at the first PowerShell error', () => {
	const calls = powershell({ status: 0, stdout: '', stderr: '' });
	assert.equal(clipboardRead(), '');
	clipboardWrite('');
	clipboardWrite('text');
	assert.deepEqual(calls.map(call => call.input), [undefined, '', 'text']);
	assert.match(calls[1].args.at(-1)!, /Set-Clipboard -Value \$null$/);
	for (const { args, timeout } of calls) {
		assert.match(args.at(-1)!, /^\$ErrorActionPreference = "Stop"; /);
		assert.equal(timeout, 3_000);
	}
});
