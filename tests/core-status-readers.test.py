"""Status readers must not turn a busy current record into an idle or stale one."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
src = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(src))
import progress_stream
import workspace_default


class Readers(unittest.TestCase):
    def test_a_busy_file_is_read_again_and_never_replaced_by_the_old_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            state = ws / "state"
            state.mkdir()
            legacy = ws / "core-status.json"
            legacy.write_text('{"status":"running","step":"old"}')
            current = state / legacy.name
            current.write_text('{"status":"running","step":"current"}')
            spec = importlib.util.spec_from_file_location("status_api", src / "agent-api.py")
            api = importlib.util.module_from_spec(spec)
            with patch.object(workspace_default, "resolve_workspace", return_value=ws):
                spec.loader.exec_module(api)
            handler = Mock(path="/core-status")
            handler.host_allowed.return_value = True

            def get():
                handler.send_json.reset_mock()
                api.Handler.do_GET(handler)
                handler.send_json.assert_called_once()
                return handler.send_json.call_args.args

            step = {"status": "running", "step": "current"}
            real, windows = Path.read_text, SimpleNamespace(name="nt")
            retry = workspace_default._shared_retry()
            retry.os = windows

            def busy(path, *args, **kwargs):
                if path == current:
                    raise PermissionError
                return real(path, *args, **kwargs)
            with patch.object(progress_stream, "os", windows), patch.object(workspace_default, "os", windows), \
                    patch.object(workspace_default, "_shared_retry", return_value=retry), patch("time.sleep"):
                for reader in (get, lambda: (200, progress_stream.read_core_status(state))):
                    replies = [PermissionError, current.read_text()]
                    with patch.object(Path, "read_text", autospec=True, side_effect=replies) as read:
                        self.assertEqual(reader(), (200, step))
                        self.assertEqual([call.args[0] for call in read.call_args_list], [current, current])
                with patch.object(Path, "read_text", busy):
                    self.assertIsNone(progress_stream.read_core_status(state))
                with patch.object(Path, "read_text", side_effect=PermissionError) as denied:
                    self.assertRaises(PermissionError, workspace_default.read_status_text, current)
                    self.assertEqual(denied.call_count, 20)
                current.write_text('{"status":"running","step":"\u96ea"}', encoding="utf-8")
                self.assertEqual(progress_stream.read_core_status(state)["step"], "\u96ea")
            with patch.object(Path, "read_text", side_effect=PermissionError) as denied:
                if workspace_default.os.name != "nt":
                    self.assertRaises(PermissionError, workspace_default.read_status_text, current)
                    denied.assert_called_once()


if __name__ == "__main__":
    unittest.main()
