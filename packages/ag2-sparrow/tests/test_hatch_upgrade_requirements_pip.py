"""The self-upgrade's requirement install against a real pip, in a throwaway venv, offline: a
local wheelhouse is the only index (PIP_NO_INDEX + PIP_FIND_LINKS). It adds a missing
requirement, never replaces an installed distribution, and never builds from source. Run:
    python3 packages/ag2-sparrow/tests/test_hatch_upgrade_requirements_pip.py
"""
import base64
import hashlib
import importlib.metadata
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

PKG_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_ROOT))
from ag2_sparrow.adapters.hatch import self_upgrade  # noqa: E402


def wheel(dest: Path, name: str, version: str, requires=()) -> None:
    """A pure-Python wheel of `name`, as a build backend writes one."""
    mod, info = name.replace("-", "_"), f"{name.replace('-', '_')}-{version}.dist-info"
    files = {f"{mod}/__init__.py": f'__version__ = "{version}"\n',
             f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
                                 + "".join(f"Requires-Dist: {r}\n" for r in requires),
             f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    rows = [f"{n},sha256={base64.urlsafe_b64encode(hashlib.sha256(t.encode()).digest()).rstrip(b'=').decode()},"
            f"{len(t.encode())}" for n, t in files.items()]
    with zipfile.ZipFile(dest / f"{mod}-{version}-py3-none-any.whl", "w") as zf:
        for n, t in files.items():
            zf.writestr(n, t)
        zf.writestr(f"{info}/RECORD", "\n".join(rows + [f"{info}/RECORD,,"]) + "\n")


class RealPip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.venv, cls.house, cls.state = root / "venv", root / "wheels", root / "state"
        cls.house.mkdir()
        r = subprocess.run([sys.executable, "-m", "venv", str(cls.venv)], capture_output=True, text=True)
        if r.returncode != 0:
            cls.tmp.cleanup()
            raise unittest.SkipTest(f"no venv with pip here: {r.stderr.strip()[-200:]}")
        cls.python = str(cls.venv / "bin" / "python")
        wheel(cls.house, "alpha-7201", "1.0")
        wheel(cls.house, "alpha-7201", "2.0")
        wheel(cls.house, "beta-7201", "1.0", ["alpha-7201>=2"])
        wheel(cls.house, "gamma-7201", "1.0")
        with tarfile.open(cls.house / "delta_7201-1.0.tar.gz", "w:gz"):
            pass  # an sdist only: building it would run its code
        cls.env = mock.patch.dict(os.environ, {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(cls.house),
                                               "PIP_DISABLE_PIP_VERSION_CHECK": "1"})
        cls.env.start()
        r = subprocess.run([cls.python, "-m", "pip", "install", "alpha-7201==1.0"],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.tmp.cleanup()

    def installed(self):
        site = subprocess.run([self.python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                              capture_output=True, text=True).stdout.strip()
        canonical = self_upgrade._packaging()[1]
        return {canonical(d.metadata["Name"]): d.version
                for d in importlib.metadata.distributions(path=[site])}

    def install(self, line):
        req = self_upgrade._packaging()[0](line)
        return self_upgrade.install_requirements(self.state, [req], self.installed(), python=self.python)

    def test_a_missing_requirement_is_added(self):
        r = self.install("gamma-7201>=1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.installed().get("gamma-7201"), "1.0")

    def test_an_installed_distribution_is_never_replaced(self):
        r = self.install("beta-7201")  # needs alpha>=2; alpha 1.0 is installed and pinned
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("ResolutionImpossible", r.stderr)
        have = self.installed()
        self.assertEqual(have.get("alpha-7201"), "1.0")
        self.assertNotIn("beta-7201", have)

    def test_a_requirement_with_no_wheel_is_never_built(self):
        r = self.install("delta-7201")
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn("No matching distribution found for delta-7201", r.stderr)
        self.assertNotIn("delta-7201", self.installed())


if __name__ == "__main__":
    unittest.main()
