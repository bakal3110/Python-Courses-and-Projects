"""
Open Microsoft Edge on a URL, wait for the login popup, and sign in.

Works without admin rights. Uses pywinauto's UI Automation backend, which can
read Edge's own "Sign in to access this site" dialog and the Windows Security
credential dialog.

Safe with other Edge windows open: the script remembers which windows existed
before it started Edge and only ever touches windows that appeared afterwards.

Logging:
    Everything is written to edge_login.log next to this script (detailed)
    and shown in the console (short). Passwords are never written to the log.
    If the popup is not found, the log contains a full dump of every new
    window's controls so we can see what the popup is made of.

Install once (per user, no admin):
    python -m pip install --user pywinauto

Credentials:
    Set the environment variables SITE_USER and SITE_PASS, or the script asks
    for them when it starts. Avoid writing the password into this file.
"""

import ctypes
import logging
import os
import subprocess
import sys
import time
from ctypes import wintypes
from getpass import getpass
from pathlib import Path

# ---------------------------------------------------------------- settings ---
try:
    from site_config import URL          # keep the real link in site_config.py
except ImportError:
    URL = "https://your-site-here"       # placeholder if site_config.py is missing
LOGIN_TIMEOUT = 60                       # seconds to wait for the popup
POLL_INTERVAL = 1.0                      # seconds between checks

# Window placement (two monitors):
CONSOLE_ON_SECONDARY = True   # move this console window to the secondary monitor
EDGE_ON_PRIMARY = True        # move the new Edge window to the main monitor, maximized
CONSOLE_SIZE = (1000, 700)    # console width, height in pixels
# With only one monitor, the console is instead kept "always on top"
# in the bottom-right corner so it stays visible over the browser.

EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

# Window classes that can host the login fields:
#   Chrome_WidgetWin_1           -> Edge windows and Edge's own sign-in dialog
#   Credential Dialog Xaml Host  -> Windows Security credential prompt (older)
#   Alternate Modal Top Most     -> Windows Security credential prompt (Windows 11,
#                                   shown when the site uses Windows login / NTLM)
POPUP_CLASSES = {"Chrome_WidgetWin_1", "Credential Dialog Xaml Host",
                 "Alternate Modal Top Most"}

USERNAME_NAMES = {"username", "user name", "user", "email", "brugernavn"}
PASSWORD_NAMES = {"password", "adgangskode"}

LOG_FILE = Path(__file__).with_name("edge_login.log")


# ----------------------------------------------------------------- logging ---
def setup_logging() -> logging.Logger:
    log = logging.getLogger("edge_login")
    log.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")

    file_handler = logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.INFO)
    console.setFormatter(fmt)

    log.addHandler(file_handler)
    log.addHandler(console)
    return log


log = setup_logging()


# -------------------------------------------------------- window placement ---
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# Make screen coordinates match real pixels on scaled (e.g. 125 %) displays.
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

kernel32.GetConsoleWindow.restype = wintypes.HWND
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetAncestor.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, wintypes.BOOL]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wintypes.UINT]

SW_MAXIMIZE, SW_RESTORE = 3, 9
HWND_TOPMOST = wintypes.HWND(-1)
SWP_NOSIZE_NOMOVE = 0x0001 | 0x0002
GA_ROOTOWNER = 3


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


def get_monitors() -> list:
    """List of monitors: {'primary': bool, 'work': (left, top, right, bottom)}.
    'work' is the usable area, i.e. without the taskbar."""
    monitors = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                               ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def callback(hmon, hdc, rect, lparam):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            w = info.rcWork
            monitors.append({"primary": bool(info.dwFlags & 1),
                             "work": (w.left, w.top, w.right, w.bottom)})
        return True

    cb = proto(callback)  # keep a reference while Windows calls it
    user32.EnumDisplayMonitors(None, None, cb, 0)
    return monitors


def get_console_hwnd():
    """Window of this console. Works for the classic console and for
    Windows Terminal (where the real window is the 'root owner')."""
    hwnd = kernel32.GetConsoleWindow()
    if hwnd:
        root = user32.GetAncestor(hwnd, GA_ROOTOWNER)
        if root and user32.IsWindowVisible(root):
            return root
        if user32.IsWindowVisible(hwnd):
            return hwnd
    # Fallback: the window in front right now is the one that started us.
    return user32.GetForegroundWindow()


def place_console(monitors: list) -> None:
    hwnd = get_console_hwnd()
    if not hwnd:
        log.warning("Could not find the console window; leaving it where it is")
        return
    secondary = next((m for m in monitors if not m["primary"]), None)
    width, height = CONSOLE_SIZE

    if secondary:
        left, top, right, bottom = secondary["work"]
        width, height = min(width, right - left), min(height, bottom - top)
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.MoveWindow(hwnd, left, top, width, height, True)
        log.info("Console moved to the secondary monitor at (%d, %d)", left, top)
    else:
        # One monitor: bottom-right corner, always on top of the browser.
        left, top, right, bottom = monitors[0]["work"] if monitors else (0, 0, 1920, 1040)
        width, height = min(width, (right - left) // 2), min(height, (bottom - top) // 2)
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.MoveWindow(hwnd, right - width, bottom - height, width, height, True)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOSIZE_NOMOVE)
        log.info("Only one monitor: console kept on top in the bottom-right corner")


def place_on_primary(hwnd, monitors: list) -> None:
    primary = next((m for m in monitors if m["primary"]), None)
    if not primary:
        return
    left, top, right, bottom = primary["work"]
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.MoveWindow(hwnd, left, top, right - left, bottom - top, True)
    user32.ShowWindow(hwnd, SW_MAXIMIZE)


try:
    from pywinauto import Desktop
except ImportError:
    log.error("pywinauto is not installed. Run: python -m pip install --user pywinauto")
    input("Press Enter to close...")
    sys.exit(1)


# ----------------------------------------------------------------- helpers ---
def find_edge() -> str:
    for path in EDGE_PATHS:
        if os.path.exists(path):
            return path
    return "msedge"  # fall back to whatever is on PATH / App Paths


def describe_window(win) -> str:
    try:
        info = win.element_info
        return (f"handle={win.handle} class={info.class_name!r} "
                f"title={win.window_text()!r} pid={info.process_id}")
    except Exception as exc:
        return f"<window not readable: {exc}>"


def describe_control(ctrl) -> str:
    info = ctrl.element_info
    return (f"type={info.control_type!r} name={info.name!r} "
            f"class={info.class_name!r} auto_id={info.automation_id!r} "
            f"password={is_password_field(ctrl)}")


def current_window_handles() -> set:
    """Handles of ALL top-level windows that exist right now."""
    handles = set()
    for win in Desktop(backend="uia").windows():
        try:
            handles.add(win.handle)
        except Exception:
            pass
    return handles


def new_windows(ignore_handles: set) -> list:
    """All top-level windows that did not exist before Edge was started."""
    result = []
    for win in Desktop(backend="uia").windows():
        try:
            if win.handle not in ignore_handles:
                result.append(win)
        except Exception:
            pass
    return result


def launch_edge(url: str) -> None:
    edge = find_edge()
    log.info("Starting Edge: %s", edge)
    log.debug("Command: %s --new-window <URL hidden>", edge)
    # Edge opens a new window in the normal user context: no elevation needed.
    subprocess.Popen([edge, "--new-window", url])


def place_edge_window(ignore_handles: set, monitors: list, timeout: float = 15) -> None:
    """Wait for the new Edge browser window and move it to the main monitor."""
    end = time.time() + timeout
    while time.time() < end:
        for win in new_windows(ignore_handles):
            try:
                if (win.element_info.class_name == "Chrome_WidgetWin_1"
                        and win.is_visible() and win.window_text()):
                    place_on_primary(win.handle, monitors)
                    log.info("Edge window moved to the main monitor: %s",
                             describe_window(win))
                    return
            except Exception:
                continue
        time.sleep(0.5)
    log.warning("New Edge window not found within %d s; not moved", timeout)


def escape_keys(text: str) -> str:
    """Escape characters that pywinauto's type_keys treats as commands."""
    special = set("+^%~(){}[]")
    return "".join("{" + c + "}" if c in special else c for c in text)


def is_password_field(edit) -> bool:
    name = (edit.element_info.name or "").strip().lower()
    if name in PASSWORD_NAMES:
        return True
    try:
        return bool(edit.element_info.element.CurrentIsPassword)
    except Exception:
        return False


def find_login_fields(ignore_handles: set, seen: dict):
    """
    Look only in windows that did NOT exist before Edge was started.
    Return (username_edit, password_edit, window) or None if not visible yet.
    `seen` remembers what was already logged, so the log only shows changes.
    """
    for win in new_windows(ignore_handles):
        try:
            win_desc = describe_window(win)
            class_name = win.element_info.class_name
        except Exception:
            continue

        if class_name not in POPUP_CLASSES:
            if seen.get(win.handle) != "other":
                log.debug("New window (ignored, class not in POPUP_CLASSES): %s", win_desc)
                seen[win.handle] = "other"
            continue

        try:
            edits = win.descendants(control_type="Edit")
        except Exception as exc:
            log.debug("Could not read controls of %s: %s", win_desc, exc)
            continue

        summary = (win.window_text(), tuple(describe_control(e) for e in edits))
        if seen.get(win.handle) != summary:
            log.info("New window: %s", win_desc)
            log.info("  contains %d text field(s)", len(edits))
            for e in edits:
                log.debug("    %s", describe_control(e))
            seen[win.handle] = summary

        pass_edit = next((e for e in edits if is_password_field(e)), None)
        if pass_edit is None:
            continue

        # Username: a field with a known label, otherwise the field just
        # before the password field inside the same dialog.
        user_edit = next(
            (e for e in edits
             if (e.element_info.name or "").strip().lower() in USERNAME_NAMES),
            None,
        )
        if user_edit is None:
            idx = edits.index(pass_edit)
            if idx > 0:
                user_edit = edits[idx - 1]

        return user_edit, pass_edit, win
    return None


def dump_new_windows(ignore_handles: set) -> None:
    """Write every control of the new candidate windows to the log file.
    Only windows of POPUP_CLASSES are dumped, so other apps stay private."""
    log.info("Writing a dump of the new browser/login windows to %s", LOG_FILE)
    wins = []
    for win in new_windows(ignore_handles):
        try:
            if win.element_info.class_name in POPUP_CLASSES:
                wins.append(win)
        except Exception:
            pass
    if not wins:
        log.warning("No new browser or login windows appeared after starting Edge.")
    for win in wins:
        log.debug("=" * 70)
        log.debug("WINDOW %s", describe_window(win))
        try:
            for ctrl in win.descendants():
                info = ctrl.element_info
                log.debug("  type=%r name=%r class=%r auto_id=%r",
                          info.control_type, info.name, info.class_name,
                          info.automation_id)
        except Exception as exc:
            log.debug("  <could not dump controls: %s>", exc)


def wait_for_login_fields(ignore_handles: set, timeout: float):
    seen: dict = {}
    start = time.time()
    checks = 0
    while time.time() - start < timeout:
        checks += 1
        found = find_login_fields(ignore_handles, seen)
        if found:
            log.info("Login fields found after %.1f s (%d checks)",
                     time.time() - start, checks)
            return found
        if checks % 10 == 0:
            log.info("Still waiting for the popup... (%.0f s)", time.time() - start)
        time.sleep(POLL_INTERVAL)

    dump_new_windows(ignore_handles)
    raise TimeoutError(
        f"Login popup not found within {timeout} s. "
        f"Details are in {LOG_FILE}"
    )


def fill(win, edit, text: str, label: str) -> None:
    """Put text into a field without ever typing into another window."""
    log.info("Filling %s field (%d characters)", label, len(text))
    win.set_focus()

    # 1) Preferred: set the value directly through UI Automation.
    #    No keystrokes are sent, so nothing can land in another window.
    try:
        edit.set_edit_text(text)
        log.debug("  %s set via UI Automation (no typing)", label)
        return
    except Exception as exc:
        log.debug("  Direct set failed for %s (%s), falling back to typing", label, exc)

    # 2) Fallback: type, but only after confirming the field has focus.
    edit.set_focus()
    time.sleep(0.2)
    if not edit.has_keyboard_focus():
        raise RuntimeError(
            f"{label} field did not get keyboard focus - stopping instead of "
            "typing into the wrong window."
        )
    edit.type_keys("^a{BACKSPACE}", set_foreground=False)
    edit.type_keys(escape_keys(text), with_spaces=True, pause=0.02,
                   set_foreground=False)
    log.debug("  %s typed", label)


def submit(win, pass_edit) -> None:
    """Click the sign-in button if there is one, otherwise press Enter."""
    for title in ("Sign in", "Log ind", "OK"):
        try:
            btn = win.child_window(title=title, control_type="Button")
            if btn.exists(timeout=0.5):
                log.info("Pressing button %r", title)
                btn.invoke()
                return
        except Exception as exc:
            log.debug("Button %r not usable: %s", title, exc)
    log.info("No sign-in button found, pressing Enter in the password field")
    pass_edit.set_focus()
    if pass_edit.has_keyboard_focus():
        pass_edit.type_keys("{ENTER}", set_foreground=False)
    else:
        log.warning("Password field lost focus; Enter was NOT sent")


# -------------------------------------------------------------------- main ---
def main() -> None:
    log.info("Log file: %s", LOG_FILE)
    log.debug("Python %s, pywinauto backend uia", sys.version.split()[0])

    monitors = get_monitors()
    for i, m in enumerate(monitors, 1):
        log.info("Monitor %d: %s, usable area %s", i,
                 "main" if m["primary"] else "secondary", m["work"])
    if CONSOLE_ON_SECONDARY:
        place_console(monitors)   # do this first, while the console is in front

    username = os.environ.get("SITE_USER") or input("Username: ")
    password = os.environ.get("SITE_PASS") or getpass("Password: ")
    log.debug("Username length %d, password length %d (values not logged)",
              len(username), len(password))

    existing = current_window_handles()   # remember the user's open windows
    log.info("Ignoring %d window(s) that were already open", len(existing))

    launch_edge(URL)
    if EDGE_ON_PRIMARY:
        place_edge_window(existing, monitors)
    log.info("Waiting up to %d s for the login popup...", LOGIN_TIMEOUT)

    user_edit, pass_edit, win = wait_for_login_fields(existing, LOGIN_TIMEOUT)
    log.info("Using window: %s", describe_window(win))

    if user_edit is not None:
        fill(win, user_edit, username, "username")
    else:
        log.warning("No username field found, filling only the password")
    fill(win, pass_edit, password, "password")
    submit(win, pass_edit)
    log.info("Done.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("The script stopped with an error:")
    finally:
        # Keep the console open so the messages can be read.
        input("\nPress Enter to close...")
