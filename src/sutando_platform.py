"""Cross-platform OS abstraction for Sutando Python services.

Twin of src/platform.ts. Sutando was originally Mac-only and the legacy code
calls `osascript`, `screencapture`, `pbcopy/pbpaste`, `pgrep`, `pkill`, `lsof`
directly. Call sites now delegate to the helpers below — they branch on
`sys.platform` and pick the right backend (osascript on macOS, PowerShell on
Windows). Helpers never raise; they return False/empty/None and let the
caller decide whether the failure is fatal.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path


def is_windows() -> bool:
    return sys.platform == "win32"


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


# ---------- Notifications ----------

def notify(message: str, title: str = "Sutando") -> None:
    """Fire a desktop notification. Best-effort — never raises."""
    try:
        # Tests set SUTANDO_TEST_MODE=1; a native banner there lands on the developer's desktop.
        if os.environ.get("SUTANDO_TEST_MODE") == "1":
            print(f"[notify] SUTANDO_TEST_MODE=1, not shown: {title}: {message}", file=sys.stderr)
            return
        if is_macos():
            from sutando_config import resolve_macos_notifications  # noqa: PLC0415
            if not resolve_macos_notifications():  # off unless the owner opted in
                return
            safe = message.replace('"', '\\"')
            safe_title = title.replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display notification "{safe}" with title "{safe_title}"'],
                timeout=2.0,
                capture_output=True,
                check=False,
            )
            return
        if is_windows():
            safe = message.replace("'", "''")
            safe_title = title.replace("'", "''")
            script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                f"$n.BalloonTipTitle = '{safe_title}'; "
                f"$n.BalloonTipText = '{safe}'; "
                "$n.Visible = $true; "
                "$n.ShowBalloonTip(3000); "
                "Start-Sleep -Milliseconds 3500; "
                "$n.Dispose();"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=5.0,
                capture_output=True,
                check=False,
            )
            return
        # Linux best-effort
        try:
            subprocess.run(["notify-send", title, message], timeout=2.0, capture_output=True, check=False)
        except FileNotFoundError:
            pass
    except Exception:
        pass  # Notifications are advisory; failure is non-fatal.


# ---------- Clipboard ----------

def clipboard_read() -> str:
    """Return the current clipboard text; "" on failure."""
    try:
        if is_macos():
            r = subprocess.run(["pbpaste"], timeout=2.0, capture_output=True, text=True, check=False)
            return r.stdout or ""
        if is_windows():
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard"],
                timeout=3.0,
                capture_output=True,
                text=True,
                check=False,
            )
            return r.stdout or ""
        r = subprocess.run(
            ["xclip", "-selection", "clipboard", "-o"],
            timeout=2.0, capture_output=True, text=True, check=False,
        )
        return r.stdout or ""
    except Exception:
        return ""


def clipboard_write(text: str) -> None:
    """Write `text` to the clipboard. Best-effort — never raises."""
    try:
        if is_macos():
            subprocess.run(["pbcopy"], input=text, timeout=2.0, text=True, check=False)
            return
        if is_windows():
            # `$input | Set-Clipboard` reads from STDIN via the $input automatic
            # variable; plain `Set-Clipboard` (without `-Value`) ignores stdin.
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "$input | Set-Clipboard"],
                input=text,
                timeout=3.0,
                text=True,
                check=False,
            )
            return
        subprocess.run(
            ["xclip", "-selection", "clipboard"],
            input=text, timeout=2.0, text=True, check=False,
        )
    except Exception:
        pass


# ---------- Process listing / killing ----------

WINDOWS_CIM_TIMEOUT = 30.0


def process_executable(pid: str | int) -> str | None:
    """Return the executable path for a PID, or None when unavailable."""
    try:
        if is_windows():
            pid_value = int(pid)
            if pid_value < 0:
                return None
            script = (
                "[Console]::OutputEncoding = [Text.UTF8Encoding]::new(); "
                f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {pid_value}' "
                "-ErrorAction Stop; if ($p) { $p.ExecutablePath }"
            )
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=WINDOWS_CIM_TIMEOUT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        elif is_macos() or is_linux():
            result = subprocess.run(
                ["/bin/ps", "-o", "comm=", "-p", str(pid)],
                timeout=5.0,
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            return None
        if result.returncode != 0:
            return None
        return (result.stdout or "").strip() or None
    except Exception:
        return None


def windows_args(command: str) -> str:
    """A Windows command line, or a Windows multiplexer's pane start command, the way
    `ps -o args=` prints one: the program unquoted and without `.exe`, the rest without quotes."""
    quote = command[:1]
    if quote in ("'", '"') and quote in command[1:]:
        program, _, rest = command[1:].partition(quote)
    else:
        program, sep, rest = command.partition(" ")
        rest = sep + rest
    if program.lower().endswith(".exe"):
        program = program[:-4]
    return program + rest.replace('"', "").replace("'", "")


def _unwrap_routed_command(command: str) -> str:
    """Like `sutando_unwrap_routed_cmd` in src/agent/core-window.sh: what src/claude_routing.sh's
    `sh -c` wrapper starts, also when psmux put one pair of quotes around the whole command."""
    quote = '"' if command.startswith('"sh -c ') else ""
    if not re.match(r"sh -c .*claude_unset_local_proxy.*/claude_routing\.sh", command[len(quote):], re.S):
        return command
    rest = command.partition("/claude_routing.sh")[2].removeprefix('"').removeprefix(" ")
    return rest if rest.startswith('"') else quote + rest


def windows_pane_program(command: str) -> str:
    """The program a Windows multiplexer's pane was started as, like `sutando_windows_pane_program`
    in src/agent/host-proc.sh: no folder, no `.exe`, and past an `env` or the routing wrapper."""
    rest = _unwrap_routed_command(command.strip())
    while True:
        quote = rest[:1]
        if quote in ("'", '"') and quote:
            word, _, rest = rest[1:].partition(quote)
            # Quoted, either one path that may hold spaces (an .exe, or a file here) or a whole command.
            if re.match(r"(?i)([a-z]:)?[\\/].*?\.exe( |$)", word):
                word = re.sub(r"(?i)(\.exe) .*", r"\1", word)
            elif not os.path.isfile(word):
                word = word.partition(" ")[0]
        else:
            word, _, rest = rest.partition(" ")
        rest = rest.lstrip(" ")
        word = re.sub(r"(?i)\.exe$", "", re.split(r"[\\/]", word)[-1])
        if word != "env" or not rest:
            return word


def process_snapshot() -> str | None:
    """Return a `PID PPID ARGS` process table, or None when unavailable."""
    try:
        if is_macos() or is_linux():
            result = subprocess.run(
                ["ps", "-Ao", "pid,ppid,args"],
                timeout=5.0,
                capture_output=True,
                text=True,
                check=False,
            )
            return result.stdout if result.returncode == 0 else None
        rows = windows_process_rows(allow_partial=True)
        if rows is None:
            return None
        return "PID PPID ARGS\n" + "".join(
            f"{pid} {ppid} {' '.join(command.splitlines())}\n" for pid, ppid, command in rows)
    except Exception:
        return None


def windows_process_rows(*, allow_partial: bool = False) -> "list[tuple[int, int, str]] | None":
    """Return (pid, parent, command line) rows, or None on a failed scan.

    Windows hides the command line of an elevated process: such a Python has an empty one here.
    `allow_partial` leaves those rows out and skips malformed records."""
    if not is_windows():
        return None
    try:
        script = (
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new(); "
            "$rows = @(Get-CimInstance Win32_Process -ErrorAction Stop | "
            "Where-Object { $_.CommandLine -or $_.Name -like 'python*' } | "
            "Select-Object ProcessId, ParentProcessId, CommandLine); "
            "ConvertTo-Json -Compress -InputObject $rows"
        )
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            timeout=WINDOWS_CIM_TIMEOUT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode != 0:
            return None
        raw = (result.stdout or "").strip().lstrip("\ufeff")
        if not raw:
            return None
        payload = json.loads(raw)
        records = payload if isinstance(payload, list) else [payload]
        rows: list[tuple[int, int, str]] = []
        seen = set()
        for record in records:
            command = record.get("CommandLine") if isinstance(record, dict) else None
            if not isinstance(command, str) or not command.strip():
                if allow_partial:
                    continue
                command = ""
            pid = int(record["ProcessId"])
            if not allow_partial and (type(record["ProcessId"]) is not int or pid <= 0 or pid in seen):
                return None
            seen.add(pid)
            rows.append((
                pid,
                int(record.get("ParentProcessId") or 0),
                command,
            ))
        rows.sort(key=lambda row: row[0])
        return rows
    except Exception:
        return None


def _expand_alternatives(pattern: str) -> list[str]:
    """`a-(b|c)-d` -> [`a-b-d`, `a-c-d`]; groups do not nest. A pattern with none is itself."""
    start = pattern.find("(")
    end = pattern.find(")", start + 1)
    if start < 0 or end < 0 or "|" not in pattern[start:end]:
        return [pattern]
    head, tail = pattern[:start], pattern[end + 1:]
    return [out for option in pattern[start + 1:end].split("|")
            for out in _expand_alternatives(head + option + tail)]


def split_windows_command(line: str) -> "list[str] | None":
    """Split a Windows command line using the system parser."""
    import ctypes
    from ctypes import wintypes

    try:
        split = ctypes.WinDLL("shell32", use_last_error=True).CommandLineToArgvW
        free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    except (OSError, AttributeError):
        return None
    split.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    split.restype = ctypes.POINTER(wintypes.LPWSTR)
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    count = ctypes.c_int()
    parts = split(line, ctypes.byref(count))
    if not parts:
        return None
    try:
        return [parts[i] for i in range(count.value)]
    finally:
        free(parts)


def probe_pids(pattern: str, *, timeout: float | None = None) -> tuple[list[str], bool]:
    """Return matching PIDs and whether process enumeration succeeded.

    macOS/Linux: `pgrep -f <pattern>` (pattern is a regex, per pgrep).
    Windows: substring match on CommandLine (case-insensitive) via
    `Get-CimInstance Win32_Process` — PowerShell has no pgrep. A trailing `$`
    in the pattern is honored as an end-of-command-line anchor (mirroring
    pgrep's `$`), and a leading `^` as a start anchor, so one `foo\\.py$`-style
    pattern means the same thing on both platforms. Regex backslash-escapes
    (`\\.`) are normalized to plain chars for the Windows literal compare.
    The boolean distinguishes a clean no-match from a failed probe.
    """
    try:
        if is_macos() or is_linux():
            r = subprocess.run(["pgrep", "-f", pattern], timeout=3.0 if timeout is None else timeout, capture_output=True, text=True, check=False)
            if r.returncode not in (0, 1):
                return [], False
            pids = [p for p in (r.stdout or "").strip().split("\n") if p]
            return pids, True
        if is_windows():
            conds = []
            # Callers use `(a|b)`, `[[:space:]]`, anchors and `\.`: each alternative becomes its
            # own literal compare, with its own anchors.
            for alt in _expand_alternatives(pattern):
                anchor_start, anchor_end = alt.startswith("^"), alt.endswith("$")
                alt = alt[anchor_start:len(alt) - anchor_end].replace("[[:space:]]", " ")
                alt = alt.replace("\\.", ".").replace("\\", "")  # de-regex for literal compare
                safe = alt.replace("'", "''").lower()
                if anchor_start and anchor_end:
                    conds.append(f"$cl -eq '{safe}'")
                elif anchor_end:
                    conds.append(f"$cl.EndsWith('{safe}')")
                elif anchor_start:
                    conds.append(f"$cl.StartsWith('{safe}')")
                else:
                    conds.append(f"$cl.Contains('{safe}')")
            cond = conds[0] if len(conds) == 1 else "(" + " -or ".join(conds) + ")"
            # Tag the query and exclude its tag/$PID so the interpolated pattern
            # cannot make the helper or its wrapper self-match.
            sentinel = "__sutando_find_pids__"
            script = (
                f"# {sentinel}\n"
                "Get-CimInstance Win32_Process -ErrorAction Stop | "
                "Where-Object { $_.CommandLine -and $_.ProcessId -ne $PID } | "
                "ForEach-Object { $cl = $_.CommandLine.ToLower().Trim(); "
                "$cl = $cl.Replace('\"', '').Trim(\"'\"); "
                f"if ($cl -notlike '*{sentinel}*' -and {cond}) {{ $_.ProcessId }} }}"
            )
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=WINDOWS_CIM_TIMEOUT if timeout is None else timeout,
                capture_output=True,
                text=True,
                check=False,
            )
            if r.returncode != 0:
                return [], False
            pids = [p for p in (r.stdout or "").strip().split("\n")
                    if p.strip().isdigit()]
            return pids, True
    except Exception:
        pass
    return [], False


def find_pids(pattern: str, *, timeout: float | None = None) -> list[str]:
    """Return matching process IDs; preserve the legacy empty-on-failure API."""
    return probe_pids(pattern, timeout=timeout)[0]


def is_process_running(pattern: str) -> bool:
    """True iff some running process command line contains `pattern`."""
    try:
        if is_macos() or is_linux():
            r = subprocess.run(["pgrep", "-f", pattern], timeout=3.0, capture_output=True, check=False)
            return r.returncode == 0
        if is_windows():
            safe = pattern.replace("'", "''").lower()
            script = (
                # The query's own shell carries the pattern in its command line: skip it.
                "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
                f"$_.CommandLine -and $_.CommandLine.ToLower().Contains('{safe}') }} | "
                "Select-Object -First 1 ProcessId"
            )
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=5.0,
                capture_output=True,
                text=True,
                check=False,
            )
            return "ProcessId" in (r.stdout or "")
    except Exception:
        pass
    return False


def kill_process(pattern: str) -> None:
    """Best-effort kill of every process whose command line matches `pattern`."""
    try:
        if is_macos() or is_linux():
            subprocess.run(["pkill", "-f", pattern], timeout=3.0, capture_output=True, check=False)
            return
        if is_windows():
            safe = pattern.replace("'", "''").lower()
            script = (
                # The query's own shell carries the pattern in its command line: skip it.
                "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
                f"$_.CommandLine -and $_.CommandLine.ToLower().Contains('{safe}') }} | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=5.0,
                capture_output=True,
                check=False,
            )
    except Exception:
        pass


# ---------- Port-in-use check ----------

def _port_accepts(port: int, timeout: float = 0.5) -> bool:
    """A loopback connection to `port` is accepted: something listens there."""
    import socket
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def is_port_in_use(port: int) -> bool:
    """True iff any process is listening on `port`."""
    try:
        if is_macos() or is_linux():
            r = subprocess.run(["lsof", "-i", f":{port}"], timeout=3.0, capture_output=True, check=False)
            return r.returncode == 0
        if is_windows():
            r = subprocess.run(
                ["netstat", "-ano"],
                timeout=5.0, capture_output=True, text=True, check=False,
            )
            needle = f":{port} "
            for line in (r.stdout or "").splitlines():
                if needle in line and "LISTENING" in line.upper():
                    return True
            # netstat's table is not complete on every Windows build, so a listener it does
            # not show is still found by connecting to it, as the shell-side port check does.
            return _port_accepts(port)
    except Exception:
        pass
    return False


# ---------- Screen capture ----------

_SCREEN_PREFLIGHT = "unset"


def screen_capture_permitted() -> bool | None:
    """True/False from CGPreflightScreenCaptureAccess, or None when unknowable.

    Preflight only: never CGRequestScreenCaptureAccess and never a real capture,
    both of which make macOS show the Screen Recording prompt.
    """
    global _SCREEN_PREFLIGHT
    if _SCREEN_PREFLIGHT == "unset":
        try:
            import ctypes
            import ctypes.util
            _cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreGraphics"))
            _fn = _cg.CGPreflightScreenCaptureAccess
            _fn.restype = ctypes.c_bool
            _fn.argtypes = []
            _SCREEN_PREFLIGHT = _fn
        except Exception:
            _SCREEN_PREFLIGHT = None
    if _SCREEN_PREFLIGHT is None:
        return None
    try:
        return bool(_SCREEN_PREFLIGHT())
    except Exception:
        return None


def screen_capture_permission() -> str:
    """'granted', 'denied' or 'unknown': screen_capture_permitted() as a word."""
    return {True: "granted", False: "denied"}.get(screen_capture_permitted(), "unknown")


def capture_screen(out_path: str, fmt: str = "png") -> bool:
    """Capture the entire primary display to `out_path`. Returns True on success.

    `fmt` is 'png' or 'jpg'. On macOS uses /usr/sbin/screencapture; on Windows
    uses PowerShell + System.Drawing.
    """
    try:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    try:
        if is_macos():
            type_flag = "jpg" if fmt in ("jpg", "jpeg") else "png"
            r = subprocess.run(
                ["screencapture", "-x", "-t", type_flag, out_path],
                timeout=5.0, capture_output=True, check=False,
            )
            return r.returncode == 0 and Path(out_path).exists()
        if is_windows():
            fmt_token = "Jpeg" if fmt in ("jpg", "jpeg") else "Png"
            safe = out_path.replace("'", "''")
            script = (
                # Without this a display scaled above 100% loses its right and bottom part.
                "$dpi = Add-Type -PassThru -Namespace Sutando -Name Dpi -MemberDefinition "
                "'[DllImport(\"user32.dll\")] public static extern bool SetProcessDpiAwarenessContext(System.IntPtr context); "
                "[DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware();'; "
                # Windows 10 before 1703 has only the second one.
                "$real = $false; try { $real = $dpi::SetProcessDpiAwarenessContext([IntPtr]-4) } catch {}; "
                "if (-not $real) { [void]$dpi::SetProcessDPIAware() }; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Add-Type -AssemblyName System.Drawing; "
                "$b = [System.Windows.Forms.SystemInformation]::VirtualScreen; "
                "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height; "
                "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                "$g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size); "
                f"$bmp.Save('{safe}', [System.Drawing.Imaging.ImageFormat]::{fmt_token}); "
                "$g.Dispose(); $bmp.Dispose();"
            )
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=10.0, capture_output=True, check=False,
            )
            return r.returncode == 0 and Path(out_path).exists()
    except Exception:
        pass
    return False


def resize_image(path: str, maxdim: int | None, quality: int | None) -> bool:
    """Resize/recompress an image in place, returning whether conversion succeeded."""
    try:
        if not is_windows():
            cmd = ["sips"]
            if maxdim:
                cmd += ["--resampleHeightWidthMax", str(maxdim)]
            if quality:
                cmd += ["-s", "format", "jpeg", "-s", "formatOptions", str(quality)]
            subprocess.run(cmd + [path], timeout=10, capture_output=True, check=True)
            return True
        import tempfile
        target = Path(path)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            output = Path(tmp) / "resized"
            # Paths travel in the environment, not script source: PowerShell treats
            # U+2018-U+201B as quote delimiters too, so escaping ' alone is not enough.
            resize_env = {
                **os.environ,
                "SUTANDO_RESIZE_INPUT": str(target.resolve()),
                "SUTANDO_RESIZE_OUTPUT": str(output.resolve()),
            }
            script = (
                "$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName System.Drawing; "
                "$src = [System.Drawing.Image]::FromFile($env:SUTANDO_RESIZE_INPUT); "
                "$dst = $null; $g = $null; $params = $null; try { "
                f"$limit = {int(maxdim or 0)}; $quality = {int(quality or 0)}; "
                "$scale = 1.0; if ($limit -gt 0) { "
                "$scale = [Math]::Min(1.0, $limit / [double][Math]::Max($src.Width, $src.Height)) }; "
                "$w = [Math]::Max(1, [int][Math]::Floor($src.Width * $scale)); "
                "$h = [Math]::Max(1, [int][Math]::Floor($src.Height * $scale)); "
                "$dst = [System.Drawing.Bitmap]::new($w, $h); "
                "$g = [System.Drawing.Graphics]::FromImage($dst); "
                "$g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic; "
                "$g.DrawImage($src, 0, 0, $w, $h); "
                "if ($quality -gt 0) { "
                "$codec = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | "
                "Where-Object { $_.MimeType -eq 'image/jpeg' }; "
                "$params = [System.Drawing.Imaging.EncoderParameters]::new(1); "
                "$params.Param[0] = [System.Drawing.Imaging.EncoderParameter]::new("
                "[System.Drawing.Imaging.Encoder]::Quality, [long]$quality); "
                "$dst.Save($env:SUTANDO_RESIZE_OUTPUT, $codec, $params) "
                "} else { $dst.Save($env:SUTANDO_RESIZE_OUTPUT, $src.RawFormat) } "
                "} finally { if ($params) { $params.Dispose() }; if ($g) { $g.Dispose() }; "
                "if ($dst) { $dst.Dispose() }; $src.Dispose() }"
            )
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                timeout=10, capture_output=True, check=True, env=resize_env,
            )
            os.replace(output, target)
        return True
    except Exception:
        return False


# ---------- Open with default handler ----------

def open_with_default(target: str) -> None:
    """Open `target` (file path or URL) with the OS default handler."""
    try:
        if is_macos():
            subprocess.run(["open", target], timeout=5.0, capture_output=True, check=False)
            return
        if is_windows():
            # os.startfile is the canonical Windows API; falls through to ShellExecute.
            os.startfile(target)  # type: ignore[attr-defined]
            return
        subprocess.run(["xdg-open", target], timeout=5.0, capture_output=True, check=False)
    except Exception:
        pass


if __name__ == "__main__":
    # Shell callers ask without prompting: prints granted|denied|unknown, exit 0.
    if sys.argv[1:] == ["screen-recording-permission"]:
        print(screen_capture_permission())
        sys.exit(0)
    print("usage: sutando_platform.py screen-recording-permission", file=sys.stderr)
    sys.exit(2)
