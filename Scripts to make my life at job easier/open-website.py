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

# After login: the tab to open inside the web page
ORDERS_TAB_NAME = "orders"    # visible text of the tab (not case-sensitive)
ORDERS_TAB_INDEX = 5          # fallback: its position from the left (1 = first)
PAGE_TIMEOUT = 30             # seconds to wait for the page after login

# Step 3: the magnifying-glass button on the Orders page.
# Words looked for in the button's name, tooltip or id (lower case):
SEARCH_KEYWORDS = ("search", "find", "lookup", "look up", "query", "magnif", "søg")
# If automatic detection fails, put the button's auto_id from the page dump here
# (e.g. "imgSearch") and the script will use exactly that button:
SEARCH_BUTTON_AUTO_ID = ""
POPUP_TIMEOUT = 20            # seconds to wait for the popup after clicking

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


kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def process_name(pid: int) -> str:
    """Program name of a process, e.g. 'msedge.exe' or 'iexplore.exe'."""
    handle = kernel32.OpenProcess(0x1000, False, pid)  # query limited info
    if not handle:
        return "?"
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = wintypes.DWORD(260)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return "?"
    finally:
        kernel32.CloseHandle(handle)


def describe_window(win) -> str:
    try:
        info = win.element_info
        pid = info.process_id
        return (f"handle={win.handle} class={info.class_name!r} "
                f"title={win.window_text()!r} pid={pid} "
                f"program={process_name(pid)!r}")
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


def find_new_edge_window(ignore_handles: set, timeout: float = 15):
    """Wait for the new Edge browser window and return it (or None)."""
    end = time.time() + timeout
    while time.time() < end:
        for win in new_windows(ignore_handles):
            try:
                if (win.element_info.class_name == "Chrome_WidgetWin_1"
                        and win.is_visible() and win.window_text()):
                    return win
            except Exception:
                continue
        time.sleep(0.5)
    log.warning("New Edge window not found within %d s", timeout)
    return None


def place_edge_window(edge_win, monitors: list) -> None:
    """Move the Edge browser window to the main monitor, maximized."""
    if edge_win is None:
        return
    place_on_primary(edge_win.handle, monitors)
    log.info("Edge window moved to the main monitor: %s", describe_window(edge_win))


# ------------------------------------------------------- web page helpers ---
CLICKABLE_PRIORITY = {"TabItem": 0, "Hyperlink": 1, "Button": 2,
                      "ListItem": 3, "MenuItem": 4, "Text": 5}


def get_page_roots(edge_win):
    """
    Where the web page lives inside the Edge window.
    - IE mode (old sites): the page is an 'Internet Explorer_Server' pane,
      run by a separate iexplore.exe process.
    - Normal Edge page: a UI Automation 'Document'.
    Returns (list_of_roots, mode_description).
    """
    try:
        ie = edge_win.descendants(class_name="Internet Explorer_Server")
        if ie:
            return ie, "IE mode"
    except Exception:
        pass
    try:
        docs = edge_win.descendants(control_type="Document")
        if docs:
            return docs, "Edge page"
    except Exception:
        pass
    return [], "no page found"


def page_controls(edge_win) -> list:
    roots, _ = get_page_roots(edge_win)
    controls = []
    for root in roots:
        try:
            controls.extend(root.descendants())
        except Exception:
            pass
    return controls


def help_text(info) -> str:
    """Tooltip text of a control (IE pages map the HTML 'title' here)."""
    try:
        return info.element.CurrentHelpText or ""
    except Exception:
        return ""


def log_control(ctrl, indent: str = "  ") -> None:
    info = ctrl.element_info
    r = info.rectangle
    log.debug("%stype=%r name=%r tooltip=%r auto_id=%r class=%r pos=(%d,%d) size=%dx%d",
              indent, info.control_type, info.name, help_text(info),
              info.automation_id, info.class_name,
              r.left, r.top, r.width(), r.height())


def dump_page(edge_win, label: str) -> None:
    """Log the page's controls (type, name, id, position) to find buttons.
    Only controls with a name, plus buttons/links/tabs/images, are listed."""
    log.info("Writing page dump '%s' to the log file", label)
    log.debug("=" * 70)
    log.debug("PAGE DUMP: %s", label)
    roots, mode = get_page_roots(edge_win)
    log.debug("  page type: %s, %d page area(s)", mode, len(roots))

    always = {"Button", "Hyperlink", "TabItem", "Image", "Edit", "MenuItem",
              "ComboBox", "ListItem"}
    shown = 0
    for i, root in enumerate(roots, 1):
        try:
            controls = root.descendants()
        except Exception as exc:
            log.debug("  area %d: <could not read: %s>", i, exc)
            continue
        log.debug("  --- area %d: %d control(s) in total", i, len(controls))
        for ctrl in controls:
            try:
                info = ctrl.element_info
                if (not info.name and info.control_type not in always
                        and not help_text(info)):
                    continue
                log_control(ctrl, "    ")
                shown += 1
            except Exception:
                pass

    if shown == 0:
        # Nothing found in the page itself: list the structure of the whole
        # Edge window so we can see where the content actually is.
        log.debug("  Nothing useful in the page; listing the Edge window structure:")
        try:
            for ctrl in edge_win.descendants()[:400]:
                log_control(ctrl, "    ")
        except Exception as exc:
            log.debug("    <could not read Edge window: %s>", exc)


def click(edge_win, ctrl) -> None:
    """Activate a web control: invoke/select via UI Automation, mouse as fallback."""
    info = ctrl.element_info
    log.info("Clicking %s %r", info.control_type, info.name)
    for method in ("invoke", "select", "click"):
        try:
            getattr(ctrl, method)()
            log.debug("  done with %s()", method)
            return
        except Exception as exc:
            log.debug("  %s() not possible: %s", method, exc)
    edge_win.set_focus()
    ctrl.click_input()
    log.debug("  done with a mouse click")


def wait_for_page_stable(edge_win, timeout: float, settle_checks: int = 3) -> None:
    """Wait until the page (all its frames) stops growing, i.e. has loaded."""
    log.info("Waiting for the page to finish loading...")
    end = time.time() + timeout
    last, stable = -1, 0
    while time.time() < end:
        count = len(page_controls(edge_win))
        if count == last and count > 0:
            stable += 1
            if stable >= settle_checks:
                log.info("Page loaded (%d controls)", count)
                return
        else:
            log.debug("  page has %d controls", count)
            stable = 0
        last = count
        time.sleep(1)
    log.warning("Page still changing after %d s; continuing anyway", timeout)


def find_search_button(edge_win):
    """Find the magnifying-glass button by id, name, tooltip or image name."""
    kinds = {"Button", "Image", "Hyperlink", "SplitButton", "MenuItem"}
    candidates = []
    for ctrl in page_controls(edge_win):
        try:
            info = ctrl.element_info
            if info.control_type not in kinds:
                continue
            r = info.rectangle
            if r.width() == 0 or r.height() == 0:
                continue  # invisible
            if SEARCH_BUTTON_AUTO_ID:
                if info.automation_id == SEARCH_BUTTON_AUTO_ID:
                    return ctrl
                continue
            text = " ".join((info.name or "", help_text(info),
                             info.automation_id or "")).lower()
            if any(k in text for k in SEARCH_KEYWORDS):
                candidates.append(ctrl)
        except Exception:
            continue

    for c in candidates:
        log_control(c, "  search candidate: ")
    if not candidates:
        return None
    # Prefer real buttons/links over plain images.
    candidates.sort(key=lambda c: {"Button": 0, "Hyperlink": 1}.get(
        c.element_info.control_type, 2))
    return candidates[0]


def wait_for_new_popup(before: set, timeout: float):
    """Wait for a new IE-style dialog (or other popup) window to appear."""
    end = time.time() + timeout
    while time.time() < end:
        for win in new_windows(before):
            try:
                if (win.element_info.class_name in POPUP_CLASSES
                        and win.is_visible()):
                    return win
            except Exception:
                continue
        time.sleep(0.5)
    return None


def dump_window(win, label: str) -> None:
    """Log the controls of a popup window (for the next step)."""
    log.info("Writing dump of popup '%s' to the log file", label)
    log.debug("=" * 70)
    log.debug("POPUP DUMP: %s  %s", label, describe_window(win))
    always = {"Button", "Hyperlink", "Image", "Edit", "ComboBox", "CheckBox",
              "RadioButton", "List", "ListItem", "DataItem", "Table"}
    try:
        for ctrl in win.descendants():
            info = ctrl.element_info
            if info.name or info.control_type in always or help_text(info):
                log_control(ctrl, "    ")
    except Exception as exc:
        log.debug("    <could not read popup: %s>", exc)


def open_search_popup(edge_win):
    """Click the magnifying-glass button and return the popup that opens."""
    log.info("Looking for the magnifying-glass (search) button...")
    btn = None
    end = time.time() + PAGE_TIMEOUT
    while time.time() < end and btn is None:
        btn = find_search_button(edge_win)
        if btn is None:
            time.sleep(1)
    if btn is None:
        dump_page(edge_win, "search button not found")
        raise LookupError(
            "Search button not found automatically. Look in the page dump for "
            "the magnifying-glass button (small Image/Button near the top or "
            "left of the Orders page) and put its auto_id into "
            "SEARCH_BUTTON_AUTO_ID, or send me the dump.")

    before = current_window_handles()
    click(edge_win, btn)
    log.info("Waiting up to %d s for the search popup...", POPUP_TIMEOUT)
    popup = wait_for_new_popup(before, POPUP_TIMEOUT)
    if popup is None:
        log.warning("No new popup window appeared. It may have opened inside "
                    "the page instead; dumping the page.")
        dump_page(edge_win, "after clicking search")
        return None
    log.info("Search popup opened: %s", describe_window(popup))
    time.sleep(2)  # let its content load
    dump_window(popup, "search popup")
    return popup


def open_tab(edge_win, name: str, index: int, timeout: float) -> None:
    """Open a tab in the web page by its text; fall back to its position."""
    log.info("Looking for the %r tab...", name)
    end = time.time() + timeout
    while time.time() < end:
        controls = page_controls(edge_win)
        if controls:
            matches = [c for c in controls
                       if (c.element_info.name or "").strip().lower().startswith(name)]
            if matches:
                matches.sort(key=lambda c: CLICKABLE_PRIORITY.get(
                    c.element_info.control_type, 9))
                click(edge_win, matches[0])
                return

            tabs = [c for c in controls if c.element_info.control_type == "TabItem"]
            if len(tabs) >= index:
                log.warning("No control named %r; using tab number %d from the "
                            "left instead (%r)", name, index,
                            tabs[index - 1].element_info.name)
                click(edge_win, tabs[index - 1])
                return
        time.sleep(1)

    dump_page(edge_win, f"{name} tab not found")
    raise TimeoutError(f"Tab {name!r} not found within {timeout} s. "
                       f"See the page dump in {LOG_FILE}")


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


SUBMIT_NAMES = {"sign in", "log ind", "ok", "log on", "logon", "login", "log in"}


def submit(win, pass_edit) -> None:
    """Click the sign-in button if there is one, otherwise press Enter."""
    try:
        buttons = win.descendants(control_type="Button")
    except Exception:
        buttons = []
    log.debug("Buttons in login window: %s",
              [b.element_info.name for b in buttons])
    for btn in buttons:
        name = (btn.element_info.name or "").strip().lower()
        if name in SUBMIT_NAMES:
            try:
                log.info("Pressing button %r", btn.element_info.name)
                btn.invoke()
                return
            except Exception as exc:
                log.debug("Button %r not usable: %s", btn.element_info.name, exc)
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
    edge_win = find_new_edge_window(existing)
    if EDGE_ON_PRIMARY:
        place_edge_window(edge_win, monitors)
    log.info("Waiting up to %d s for the login popup...", LOGIN_TIMEOUT)

    user_edit, pass_edit, win = wait_for_login_fields(existing, LOGIN_TIMEOUT)
    log.info("Using window: %s", describe_window(win))

    if user_edit is not None:
        fill(win, user_edit, username, "username")
    else:
        log.warning("No username field found, filling only the password")
    fill(win, pass_edit, password, "password")
    submit(win, pass_edit)
    log.info("Login submitted.")

    # ---- Step 2: open the Orders tab -------------------------------------
    if edge_win is None:
        raise RuntimeError("Edge window unknown - cannot continue after login")
    open_tab(edge_win, ORDERS_TAB_NAME, ORDERS_TAB_INDEX, PAGE_TIMEOUT)

    # Wait until all frames of the Orders page have loaded, then record them.
    wait_for_page_stable(edge_win, PAGE_TIMEOUT)
    dump_page(edge_win, "Orders page loaded")

    # ---- Step 3: magnifying-glass button -> popup -------------------------
    open_search_popup(edge_win)
    log.info("Done.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("The script stopped with an error:")
    finally:
        # Keep the console open so the messages can be read.
        input("\nPress Enter to close...")
