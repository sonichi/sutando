"""Runs at the start of every Python a test starts with a hermetic environment (hermetic_env puts this
folder on its PYTHONPATH): the child gets the test's own home too. Then the interpreter's own, if any."""
import os
import sys

import no_keychain
import own_passwd_home

no_keychain.install()
sys.modules.setdefault("_helpers.passwd_home.no_keychain", no_keychain)  # one RealKeychain, not two
own_passwd_home.install()

_here, _this = os.path.dirname(os.path.abspath(__file__)), sys.modules.pop(__name__, None)
sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != _here]
try:
    import sitecustomize  # noqa: F401
except ImportError:
    pass
finally:
    if _this is not None:
        sys.modules.setdefault(__name__, _this)
