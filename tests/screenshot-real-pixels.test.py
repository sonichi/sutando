"""On Windows a screenshot holds every real pixel, also on a display scaled above 100%."""
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import sutando_platform as platform  # noqa: E402

# In a process of its own: this one's awareness can't be changed once it is set.
REAL_SIZE = (
    "import ctypes; u = ctypes.windll.user32; "
    "u.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]; "
    "u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4)); "
    "print(u.GetSystemMetrics(78), u.GetSystemMetrics(79))"
)


@unittest.skipUnless(os.name == "nt", "Windows screenshots")
class RealPixels(unittest.TestCase):
    def test_the_image_is_as_large_as_all_screens(self):
        size = subprocess.run([sys.executable, "-c", REAL_SIZE], capture_output=True, text=True, check=True).stdout
        with tempfile.TemporaryDirectory(prefix="it's a shot ") as folder:
            path = Path(folder) / "shot.png"
            self.assertTrue(platform.capture_screen(str(path)))
            self.assertEqual(list(struct.unpack(">II", path.read_bytes()[16:24])), [int(n) for n in size.split()])


if __name__ == "__main__":
    unittest.main()
