"""Whether the default macOS keychain is locked, asked without waiting and without a dialog.

`security` cannot tell: on a locked keychain it waits, with a question on the screen, `show-keychain-info` included.
Security.framework's SecKeychainGetStatus answers at once and asks nobody. The lock belongs to the login session: one
without a screen (ssh, a background job) is told locked while the person at the screen has the keychain open, and
`security` is refused there too.
"""
from __future__ import annotations

import ctypes
import sys
import threading

_SECURITY = "/System/Library/Frameworks/Security.framework/Security"
_CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_UNLOCKED = 1
# It takes milliseconds; a system service that does not answer must not hold up a save.
_WAIT_S = 2.0


def _status() -> "int | None":
    """The status bits of the default keychain; None when there is none or it cannot be asked."""
    if sys.platform != "darwin":
        return None
    security, core_foundation = ctypes.CDLL(_SECURITY), ctypes.CDLL(_CORE_FOUNDATION)
    ref, bits = ctypes.c_void_p(), ctypes.c_uint32()
    if security.SecKeychainCopyDefault(ctypes.byref(ref)) != 0 or not ref:
        return None                 # nothing to ask about; releasing a null reference would end the process
    try:
        return bits.value if security.SecKeychainGetStatus(ref, ctypes.byref(bits)) == 0 else None
    finally:
        core_foundation.CFRelease(ref)


def locked() -> bool:
    """True only when the system says so: a status that cannot be read is not a lock."""
    said: list = []

    def ask() -> None:
        try:
            said.append(_status())
        except Exception:  # noqa: BLE001 - no framework, no such call: nobody knows
            pass
    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    asking.join(_WAIT_S)
    return bool(said) and said[0] is not None and not said[0] & _UNLOCKED
