"""Windows cron fires: the exact dispatcher consumes prompts, and shell jobs stop at their limit."""
import importlib.util
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
spec = importlib.util.spec_from_file_location('cron_windows_consumer', ROOT / 'src/cron-runner.py')
cron = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cron)


class WindowsView(unittest.TestCase):
    def setUp(self):
        # Patch only the runner's OS view; pathlib and file locking use the real host.
        view = {k: v for k, v in vars(os).items() if k not in ('getpgid', 'killpg')}
        windows = SimpleNamespace(**{**view, 'name': 'nt', 'path': ntpath})
        for name, value in [('os', windows), ('REPO_ROOT', PureWindowsPath('C:/cron fixture/checkout'))]:
            patcher = patch.object(cron, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class WindowsConsumer(WindowsView):

    def test_exact_pid_executable_and_script_are_required(self):
        with tempfile.TemporaryDirectory(prefix='cron consumer ') as folder:
            workspace = Path(folder)
            (workspace / 'state').mkdir()
            pid_file = workspace / 'state/task-dispatcher.pid'
            pid_file.write_text('123')
            script = cron.REPO_ROOT / 'src/task-dispatcher.ps1'
            good = f'123 1 "C:\\Program Files\\PowerShell\\7\\pwsh.exe" -NoProfile -File "{script}" -Background\n'
            cases = [
                (good, True), (None, False), ('', False),
                (good.replace('123 1', '124 1'), False),
                (good.replace('pwsh.exe', 'other.exe'), False),
                (good.replace(str(script), str(script) + '.bak'), False),
                (good.replace('-File', '-Command'), False),
                (good.replace('pwsh.exe', 'powershell.exe'), True),
                (good.replace('-File', '-fIlE').replace(str(script), str(script).upper()), True),
                ('123 1 pwsh.exe -File', False),
                ('123 1 pwsh.exe -File "unterminated', False),
                ('123\n' + good, True),
            ]
            with patch.object(cron, 'WORKSPACE', workspace):
                for snapshot, expected in cases:
                    with self.subTest(snapshot=snapshot), patch('sutando_platform.process_snapshot', return_value=snapshot):
                        self.assertEqual(cron.local_core_alive(), expected)
                pid_file.write_text('not-a-pid')
                self.assertFalse(cron.local_core_alive())
                pid_file.unlink()
                self.assertFalse(cron.local_core_alive())
                self.assertEqual(cron._core_alive_reason(1700000040),
                                 'this installation has no verified Windows task dispatcher')

    def test_verified_dispatcher_releases_due_prompt_without_tmux_heartbeat(self):
        with tempfile.TemporaryDirectory(prefix='cron prompt ') as folder:
            workspace = Path(folder)
            (workspace / 'state').mkdir()
            (workspace / 'state/task-dispatcher.pid').write_text('123')
            config = workspace / 'crons.json'
            config.write_text(json.dumps([{
                'name': 'proof', 'cron': '* * * * *', 'launchd': True, 'prompt': 'Return OK',
            }]))
            snapshot = f'123 1 pwsh.exe -File "{cron.REPO_ROOT / "src/task-dispatcher.ps1"}"\n'
            with patch.multiple(cron, WORKSPACE=workspace, CRONS_FILE=config,
                                STATE_FILE=workspace / 'state/cron.json', TASKS_DIR=workspace / 'tasks'), \
                    patch('sutando_platform.process_snapshot', return_value=snapshot), \
                    patch.object(cron, '_emit_cron_telemetry'):
                with patch('sutando_platform.process_snapshot', return_value=None):
                    self.assertEqual(cron.run(now_epoch=1700000040), [])
                self.assertFalse((workspace / 'tasks').exists())
                held = workspace / 'state' / cron.HOLD_FILE.name
                self.assertEqual(json.loads(held.read_text())['reason'],
                                 'this installation has no verified Windows task dispatcher')
                self.assertEqual(cron.run(now_epoch=1700000040), ['proof'])
                self.assertFalse(held.exists())
                tasks = list((workspace / 'tasks').glob('task-cron-proof-*.txt'))
                self.assertEqual(len(tasks), 1)
                self.assertIn('task: Return OK', tasks[0].read_text())
                self.assertEqual(cron.run(now_epoch=1700000040), [])

    def test_a_paused_schedule_does_not_run_and_resumes_at_its_next_slot(self):
        with tempfile.TemporaryDirectory(prefix='cron paused ') as folder:
            workspace = Path(folder)
            config = workspace / 'crons.json'

            def tick(epoch, **fields):
                config.write_text(json.dumps([{
                    'name': 'proof', 'cron': '* * * * *', 'launchd': True, 'prompt': 'Return OK', **fields,
                }]))
                return cron.run(now_epoch=epoch)

            with patch.multiple(cron, WORKSPACE=workspace, CRONS_FILE=config,
                                STATE_FILE=workspace / 'state/cron.json', TASKS_DIR=workspace / 'tasks'), \
                    patch.object(cron, 'local_core_alive', return_value=True) as consumer, \
                    patch.object(cron, '_emit_cron_telemetry'):
                self.assertEqual(tick(1700000040, disabled=True), [])
                self.assertEqual(tick(1700000160, disabled=True), [])
                self.assertEqual(tick(1700000190), [], 'a slot from the pause was replayed')
                consumer.assert_not_called()  # An idle tick must not list every process.
                hold = workspace / 'state' / cron.HOLD_FILE.name
                hold.write_text('{}')
                self.assertEqual(tick(1700000200), [])
                self.assertFalse(hold.exists(), 'the hold outlived the outage')
                consumer.assert_called_once()
                self.assertEqual(tick(1700000220), ['proof'])

    def test_a_skill_written_with_its_slash_is_not_doubled(self):
        with tempfile.TemporaryDirectory(prefix='cron skill ') as folder, \
                patch.multiple(cron, WORKSPACE=Path(folder), TASKS_DIR=Path(folder, 'tasks')):
            for skill in ('briefing', '/briefing'):
                with self.subTest(skill=skill):
                    task = cron.emit_task(f'job {len(skill)}', {'prompt_skill': skill})
                    self.assertIn('task: /briefing', task.read_text())

    @unittest.skipUnless(os.name == 'nt', 'needs a real junction')
    def test_dispatcher_started_through_a_junction_is_accepted(self):
        import _winapi
        with tempfile.TemporaryDirectory(prefix='cron junction ') as folder:
            checkout, alias = Path(folder, 'checkout'), Path(folder, 'alias')
            for name in ('task-dispatcher.ps1', 'other.ps1'):
                (checkout / 'src' / name).parent.mkdir(parents=True, exist_ok=True)
                (checkout / 'src' / name).write_text('')
            (checkout / 'state').mkdir()
            (checkout / 'state/task-dispatcher.pid').write_text('123')
            _winapi.CreateJunction(str(checkout), str(alias))
            self.addCleanup(lambda: os.path.lexists(alias) and os.rmdir(alias))
            with patch.multiple(cron, WORKSPACE=checkout, REPO_ROOT=checkout):
                for name, expected in (('task-dispatcher.ps1', True), ('other.ps1', False)):
                    row = f'123 1 pwsh.exe -File "{alias / "src" / name}"\n'
                    with self.subTest(name=name), patch('sutando_platform.process_snapshot', return_value=row):
                        self.assertEqual(cron.local_core_alive(), expected)
                # The runner works in its own checkout, so an incomplete path says nothing about the process.
                previous = os.getcwd()
                os.chdir(checkout)
                try:
                    rooted = os.path.splitdrive(checkout / 'src' / 'task-dispatcher.ps1')[1]
                    for script in ('src\\task-dispatcher.ps1', rooted):
                        row = f'123 1 pwsh.exe -File "{script}"\n'
                        with self.subTest(script=script), \
                                patch('sutando_platform.process_snapshot', return_value=row):
                            self.assertFalse(cron.local_core_alive())
                finally:
                    os.chdir(previous)
            os.rmdir(alias)


class WindowsShellJobs(WindowsView):
    def test_timeout_is_logged_with_the_result_of_the_tree_kill(self):
        stopped = Mock(returncode=0)
        cases = [
            (stopped, 'process tree killed'), (Mock(returncode=128), 'may still run (taskkill returned 128)'),
            (Mock(returncode=1), 'may still run (taskkill returned 1)'),
            (FileNotFoundError('no taskkill'), 'may still run (no taskkill)'),
            (subprocess.TimeoutExpired('taskkill', 60), 'may still run ('),
        ]
        for outcome, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory(prefix='cron timeout ') as folder:
                process = Mock(pid=4242)
                process.communicate.side_effect = [subprocess.TimeoutExpired('job', 2), ('partial', 'x' * 70_000)]
                with patch.object(cron, 'STATE_FILE', Path(folder, 'state/cron.json')), \
                        patch.object(cron.subprocess, 'Popen', return_value=process), \
                        patch.object(cron.subprocess, 'run', side_effect=[outcome]) as run:
                    self.assertEqual(cron._run_shell_job('slow', 'job', 2), 124)
                    log = cron._shell_log_path('slow').read_text()
                self.assertEqual(ntpath.basename(run.call_args.args[0][0]), 'taskkill.exe')
                self.assertEqual(run.call_args.args[0][1:], ['/PID', '4242', '/T', '/F'])
                process.kill.assert_called_once_with()
                self.assertIn('slow exceeded 2s; ', log)
                self.assertIn(expected, log)
                self.assertIn('partial', log)

    def test_output_that_stays_open_after_the_kill_is_reported(self):
        with tempfile.TemporaryDirectory(prefix='cron drain ') as folder:
            process = Mock(pid=4242)
            process.communicate.side_effect = subprocess.TimeoutExpired('job', 2)
            with patch.object(cron, 'STATE_FILE', Path(folder, 'state/cron.json')), \
                    patch.object(cron.subprocess, 'Popen', return_value=process), \
                    patch.object(cron.subprocess, 'run', return_value=Mock(returncode=0)):
                self.assertEqual(cron._run_shell_job('slow', 'job', 2), 124)
                log = cron._shell_log_path('slow').read_text()
            self.assertIn('slow exceeded 2s; part of its process tree still holds its output open', log)

    def test_output_in_another_code_page_stays_in_the_log(self):
        with tempfile.TemporaryDirectory(prefix='cron code page ') as folder:
            Path(folder, 'emit.py').write_text(
                'import sys; sys.stdout.buffer.write("\\u4e2d\\u6587 done".encode("gbk"))')
            with patch.object(cron, 'STATE_FILE', Path(folder, 'state/cron.json')), \
                    patch.object(cron, 'REPO_ROOT', Path(folder)):
                self.assertEqual(cron._run_shell_job('gbk', f'"{sys.executable}" emit.py', 60), 0)
                self.assertIn(b' done', cron._shell_log_path('gbk').read_bytes().split(b'stdout:')[1])

    @unittest.skipUnless(os.name == 'nt', 'needs real Windows processes')
    def test_timeout_stops_every_descendant_before_the_lock_is_released(self):
        with tempfile.TemporaryDirectory(prefix='cron tree ') as folder:
            beat = Path(folder, 'beat.txt')
            Path(folder, 'leaf.py').write_text(
                'import itertools, pathlib, sys, time\n'
                'for i in itertools.count():\n'
                '    pathlib.Path(sys.argv[1]).write_text(str(i)); time.sleep(0.2)\n')
            Path(folder, 'parent.py').write_text(
                'import subprocess, sys\n'
                'subprocess.run([sys.executable, "leaf.py", sys.argv[1]])\n')
            with patch.object(cron, 'STATE_FILE', Path(folder, 'state/cron.json')), \
                    patch.object(cron, 'REPO_ROOT', Path(folder)):
                command = f'"{sys.executable}" parent.py "{beat}"'
                self.assertEqual(cron._run_shell_job('tree', command, 5), 124)
                last = beat.read_text()
                self.assertIn('process tree killed', cron._shell_log_path('tree').read_text())
                time.sleep(1.5)
                self.assertEqual(beat.read_text(), last, 'a descendant still ran after the lock was released')
                self.assertEqual(cron._run_shell_job('tree', 'exit 0', 30), 0)

    @unittest.skipUnless(os.name == 'nt', 'needs PowerShell and a real detached process')
    def test_a_tick_does_not_wait_for_its_shell_job(self):
        with tempfile.TemporaryDirectory(prefix='cron tick ') as folder:
            done = Path(folder, 'done.txt')
            tick = Path(folder, 'tick.py')
            tick.write_text(
                'import importlib.util, pathlib, sys\n'
                f'sys.path.insert(0, {str(ROOT / "src")!r})\n'
                f'spec = importlib.util.spec_from_file_location("cron", {str(ROOT / "src/cron-runner.py")!r})\n'
                'cron = importlib.util.module_from_spec(spec); spec.loader.exec_module(cron)\n'
                f'cron.STATE_FILE = pathlib.Path({str(Path(folder, "state/cron.json"))!r})\n'
                f'cron.REPO_ROOT = pathlib.Path({folder!r})\n'
                'cron._launch_shell_job("slow", sys.argv[1], 120)\n')
            Path(folder, 'job.py').write_text(
                f'import pathlib, time; time.sleep(20); pathlib.Path({str(done)!r}).write_text("done")')
            # Same redirection as src/cron-runner.ps1.
            wrapper = '& $env:TICK_PYTHON $env:TICK_SCRIPT $env:TICK_COMMAND *>> $env:TICK_LOG; exit $LASTEXITCODE'
            env = {**os.environ, 'TICK_PYTHON': sys.executable, 'TICK_SCRIPT': str(tick),
                   'TICK_COMMAND': f'"{sys.executable}" job.py', 'TICK_LOG': str(Path(folder, 'tick.log'))}
            result = subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-Command', wrapper], env=env, timeout=90)
            self.assertEqual(result.returncode, 0)
            self.assertFalse(done.exists(), 'the tick waited for its shell job')
            deadline = time.monotonic() + 90
            while not done.exists() and time.monotonic() < deadline:
                time.sleep(0.5)
            self.assertTrue(done.exists(), 'the shell job did not outlive its tick')
            log = Path(folder, 'logs/cron')
            while not list(log.glob('*.log')) and time.monotonic() < deadline:
                time.sleep(0.2)
            self.assertIn('exit_code=0', next(log.glob('*.log')).read_text())


if __name__ == '__main__':
    unittest.main()
