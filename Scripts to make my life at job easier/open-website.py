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
try:
    # Optional, also in site_config.py: the second (verifier) user's login
    from site_config import VERIFIER_ID, VERIFIER_PASSWORD
except ImportError:
    pass                                  # asked for in the console instead
try:
    # Optional, also in site_config.py: the order number (blank = ask)
    from site_config import ORDER
except ImportError:
    ORDER = ""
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
                 "Alternate Modal Top Most", "Internet Explorer_TridentDlgFrame"}
IE_DIALOG_CLASS = "Internet Explorer_TridentDlgFrame"   # an IE "Webpage Dialog"

# After login: the tab to open inside the web page
ORDERS_TAB_NAME = "orders"    # visible text of the tab (not case-sensitive)
ORDERS_TAB_INDEX = 5          # fallback: its position from the left (1 = first)
PAGE_TIMEOUT = 30             # seconds to wait for the page after login

# Step 3: Quick Search. The magnifying-glass icon sits right of the "Find:" box.
FIND_FIELD_AUTO_ID = "txtFind"
QUICK_SEARCH_FIELD = "order number"   # part of the popup field's name (lower case)
QUICK_SEARCH_BUTTON = "find"          # popup button to press (lower case)
POPUP_TIMEOUT = 20                    # seconds to wait for a popup

# Step 4: the tree on the left (Search Results > <order> > General > Components)
TREE_PANE_SUFFIX = "/om/main/tree.aspx"
SEARCH_RESULTS_NODE = "search results"
TREE_PATH_AFTER_ORDER = ["general", "components"]
TREE_TIMEOUT = 30                     # seconds to wait for each tree node

# Step 5: dispensing each component ------------------------------------------
MAX_ITEMS = None         # how many components to process (None = all)
CONFIRM_STEPS = False    # True = pause in the console before each step (press Enter)
PAUSE_AFTER_QTY = False  # True = pause after reading Required Qty to take over by hand
# DEBUG_MODE = True writes full dumps of every page/popup to the log (slower).
# False (normal) only dumps when something goes wrong.
DEBUG_MODE = False
STEP_TIMEOUT = 60        # seconds to wait for each popup / view

CONTEXT_MENU_ITEM = "dispense component"
# Check-in after each dispense
DO_CHECK_IN = True
CHECK_IN_MENU_ITEM = "check in"
CHECK_IN_LOCATION = "RM43-2027-FZ-10Y10_11"
LOCATION_SCROLLS = 4     # mouse-wheel scrolls needed to bring it into view
# TEMPORARY, for testing check-in: the first component is already dispensed,
# so skip its dispensing and only check it in. Set back to False afterwards.
SKIP_FIRST_DISPENSE = False
WIZARD_MODULE = "support"
WIZARD_CONTAINER_TYPE = "no disp container"
WIZARD_PRINTER = "hil205l"
COMMENT_TEXT = "Test"
# Answers for the 6 checklist dropdowns, top to bottom (None = leave as is):
CHECKLIST_ANSWERS = ["clean or n/a", None, "wiped down or n/a",
                     "verified against prcd or n/a", None, "no or n/a"]
TARE_WEIGHT = "00"
COMPLETE_MESSAGE = "to finish the dispensing operation"
TARE_MESSAGE = "tare the dispensing container"   # prompt shown before Tare Wt
# Destination Container fields (the Source Container has its own Tare/Net Wt
# fields, txtSourceTareWt / txtSourceNetWt, which must NOT be used)
DEST_FIELD_IDS = {"tare wt": "txtTareWght", "net wt": "txtNetWt"}
# Syncade error popups ("DMI Message Dialog" / "Syncade System Message").
# When one appears, the script logs its message, closes it and carries on.
ERROR_DIALOG_TITLES = ("dmi message dialog",)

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


def nested_dialogs() -> list:
    """IE dialogs that live INSIDE another popup instead of as their own
    top-level window (e.g. the Comments popup opened from the Setup Wizard)."""
    result = []
    for top in Desktop(backend="uia").windows():
        try:
            if top.element_info.class_name not in POPUP_CLASSES:
                continue
            for w in top.descendants(control_type="Window"):
                if w.element_info.class_name == IE_DIALOG_CLASS and w.handle:
                    result.append(w)
        except Exception:
            continue
    return result


def current_window_handles() -> set:
    """Handles of ALL top-level windows (and nested IE dialogs) right now."""
    handles = set()
    for win in Desktop(backend="uia").windows():
        try:
            handles.add(win.handle)
        except Exception:
            pass
    for win in nested_dialogs():
        try:
            handles.add(win.handle)
        except Exception:
            pass
    return handles


def new_dialogs(before: set) -> list:
    """New top-level windows plus new nested IE dialogs."""
    result = new_windows(before)
    seen = {w.handle for w in result}
    for w in nested_dialogs():
        try:
            if w.handle not in before and w.handle not in seen:
                result.append(w)
                seen.add(w.handle)
        except Exception:
            continue
    return result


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


def dump_page(edge_win, label: str, debug_only: bool = False) -> None:
    """Log the page's controls (type, name, id, position) to find buttons.
    Only controls with a name, plus buttons/links/tabs/images, are listed."""
    if debug_only and not DEBUG_MODE:
        return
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


def wait_for_page_stable(edge_win, timeout: float, settle_checks: int = 2) -> None:
    """Wait until the page (all its frames) stops growing, i.e. has loaded."""
    log.info("Waiting for the page to finish loading...")
    end = time.time() + timeout
    last, stable = -1, 0
    while time.time() < end:
        if close_error_dialogs():
            stable = 0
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
        time.sleep(0.5)
    log.warning("Page still changing after %d s; continuing anyway", timeout)


def rect_of(ctrl):
    r = ctrl.element_info.rectangle
    return r.left, r.top, r.right, r.bottom


def is_shown(ctrl) -> bool:
    r = ctrl.element_info.rectangle
    return r.width() > 0 and r.height() > 0


def window_alive(win) -> bool:
    try:
        return bool(user32.IsWindow(win.handle)) and win.is_visible()
    except Exception:
        return False


_handled_dialogs = set()


def is_error_dialog(win) -> bool:
    """True for Syncade's 'DMI Message Dialog' error popup."""
    try:
        if win.element_info.class_name not in POPUP_CLASSES:
            return False
        names = [win.element_info.name or ""]
        names += [c.element_info.name or "" for c in win.children()]
        return any(t in n.lower() for n in names for t in ERROR_DIALOG_TITLES)
    except Exception:
        return False


_last_error_scan = 0.0


def close_error_dialogs() -> bool:
    """Close any Syncade error popup; log its message. Returns True if one was closed.
    Scans at most every 2 s (it is called from every wait loop)."""
    global _last_error_scan
    if time.time() - _last_error_scan < 2:
        return False
    _last_error_scan = time.time()
    closed = False
    for win in Desktop(backend="uia").windows():
        try:
            if not win.is_visible() or not is_error_dialog(win):
                continue
            texts = []
            for c in win.descendants(control_type="Text"):
                t = (c.element_info.name or "").strip()
                if t and t not in texts:
                    texts.append(t)
            if win.handle not in _handled_dialogs:
                log.warning("Syncade error popup appeared: %s", " | ".join(texts))
                dump_window(win, "Syncade error popup")
                _handled_dialogs.add(win.handle)
            try:
                btn = next((b for b in win.descendants(control_type="Button")
                            if (b.element_info.name or "").strip().lower()
                            in ("ok", "close", "luk")), None)
                if btn is not None:
                    btn.invoke()
                else:
                    win.close()
            except Exception:
                user32.PostMessageW(win.handle, 0x0010, 0, 0)   # WM_CLOSE
            log.info("  closed the error popup, continuing")
            closed = True
            time.sleep(1)
        except Exception:
            continue
    return closed


def wait_for_new_popup(before: set, timeout: float):
    """Wait for a new IE-style dialog (or other popup) window to appear."""
    end = time.time() + timeout
    while time.time() < end:
        close_error_dialogs()
        for win in new_dialogs(before):
            try:
                if (win.element_info.class_name in POPUP_CLASSES
                        and win.is_visible() and not is_error_dialog(win)):
                    return win
            except Exception:
                continue
        time.sleep(0.5)
    return None


def dump_window(win, label: str, debug_only: bool = False) -> None:
    """Log the controls of a popup window."""
    if debug_only and not DEBUG_MODE:
        return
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


# ------------------------------------------------------ step 3: Quick Search ---
def find_magnifier(edge_win):
    """The icon directly to the right of the 'Find:' text box."""
    controls = page_controls(edge_win)
    find_box = next((c for c in controls
                     if c.element_info.automation_id == FIND_FIELD_AUTO_ID), None)
    if find_box is None:
        return None
    _, f_top, f_right, f_bottom = rect_of(find_box)
    f_mid = (f_top + f_bottom) / 2
    icons = []
    for c in controls:
        try:
            if c.element_info.control_type not in ("Image", "Button", "Hyperlink"):
                continue
            if not is_shown(c):
                continue
            left, top, _, bottom = rect_of(c)
            if 0 <= left - f_right <= 40 and abs((top + bottom) / 2 - f_mid) <= 12:
                icons.append(c)
        except Exception:
            continue
    icons.sort(key=lambda c: rect_of(c)[0])
    return icons[0] if icons else None


def quick_search(edge_win, order_no: str) -> None:
    """Magnifier -> 'Quick Search' popup -> type order number -> Find."""
    log.info("Step 3: Quick Search for order %r", order_no)
    icon = None
    end = time.time() + PAGE_TIMEOUT
    while icon is None and time.time() < end:
        close_error_dialogs()
        icon = find_magnifier(edge_win)
        if icon is None:
            time.sleep(1)
    if icon is None:
        dump_page(edge_win, "magnifier not found")
        raise LookupError("Magnifying-glass icon next to 'Find:' not found")
    log_control(icon, "  magnifier: ")

    before = current_window_handles()
    click(edge_win, icon)
    popup = wait_for_new_popup(before, POPUP_TIMEOUT)
    if popup is None:
        dump_page(edge_win, "Quick Search popup did not open")
        raise TimeoutError("Quick Search popup did not appear")
    log.info("Popup opened: %s", describe_window(popup))

    # Wait for the popup's text field.
    field = None
    end = time.time() + POPUP_TIMEOUT
    while field is None and time.time() < end:
        try:
            edits = [e for e in popup.descendants(control_type="Edit") if is_shown(e)]
        except Exception:
            edits = []
        field = next((e for e in edits if QUICK_SEARCH_FIELD in
                      (e.element_info.name or "").lower()), None)
        if field is None and edits:
            field = edits[0]
            log.warning("No field named like %r; using the first visible field (%r)",
                        QUICK_SEARCH_FIELD, field.element_info.name)
        if field is None:
            time.sleep(0.5)
    if field is None:
        dump_window(popup, "Quick Search (no field found)")
        raise LookupError("No text field found in the Quick Search popup")

    fill(popup, field, order_no, "order number")

    # Press the 'Find' button.
    try:
        buttons = popup.descendants(control_type="Button")
    except Exception:
        buttons = []
    log.debug("Buttons in Quick Search: %s", [b.element_info.name for b in buttons])
    btn = next((b for b in buttons
                if (b.element_info.name or "").strip().lower() == QUICK_SEARCH_BUTTON),
               None)
    if btn is not None:
        click(popup, btn)
    else:
        log.warning("No %r button found; pressing Enter", QUICK_SEARCH_BUTTON)
        field.type_keys("{ENTER}", set_foreground=False)

    # Wait for the popup to close.
    end = time.time() + POPUP_TIMEOUT
    while window_alive(popup) and time.time() < end:
        time.sleep(0.5)
    if window_alive(popup):
        dump_window(popup, "Quick Search still open")
        raise TimeoutError("Quick Search popup did not close after Find")
    log.info("Quick Search closed")


# --------------------------------------------------------- step 4: the tree ---
def tree_items(edge_win) -> list:
    """Visible text items of the left tree, sorted top to bottom."""
    controls = page_controls(edge_win)
    pane = next((c for c in controls
                 if (c.element_info.name or "").lower().endswith(TREE_PANE_SUFFIX)),
                None)
    if pane is None:
        return []
    try:
        items = [c for c in pane.descendants(control_type="Text")
                 if is_shown(c) and (c.element_info.name or "").strip()
                 and (c.element_info.name or "").strip() not in ("+", "-")]
    except Exception:
        return []
    # Each label appears twice (same place); keep one per position.
    unique, seen = [], set()
    for c in sorted(items, key=lambda c: (rect_of(c)[1], rect_of(c)[0])):
        key = ((c.element_info.name or "").strip().lower(), rect_of(c)[1] // 4)
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def wait_tree_item(edge_win, name: str, below=None, timeout: float = TREE_TIMEOUT):
    """Wait for a tree label `name` (lower case), optionally below another item."""
    min_top = rect_of(below)[1] + 1 if below is not None else -10**9
    end = time.time() + timeout
    while time.time() < end:
        close_error_dialogs()
        for item in tree_items(edge_win):
            label = (item.element_info.name or "").strip().lower()
            if label == name and rect_of(item)[1] >= min_top:
                return item
        time.sleep(1)
    log_tree(edge_win, f"'{name}' not found")
    raise TimeoutError(f"Tree item {name!r} did not appear within {timeout} s")


def log_tree(edge_win, label: str, debug_only: bool = False) -> None:
    if debug_only and not DEBUG_MODE:
        return
    log.debug("=" * 70)
    log.debug("TREE: %s", label)
    for item in tree_items(edge_win):
        left, top, _, _ = rect_of(item)
        log.debug("  x=%4d y=%4d  %r", left, top, item.element_info.name)


def children_of(edge_win, parent) -> list:
    """Tree items directly under `parent`: lower down and indented further,
    until the first item that is not indented further."""
    p_left, p_top, _, _ = rect_of(parent)
    result = []
    child_left = None
    for item in tree_items(edge_win):
        left, top, _, _ = rect_of(item)
        if top <= p_top:
            continue
        if left <= p_left:
            break                     # back at the parent's level: done
        if child_left is None:
            child_left = left
        if left == child_left:
            result.append(item)       # direct child (skip deeper levels)
    return result


def open_components(edge_win, order_no: str):
    """Search Results > order > General > Components. Returns Components item."""
    log.info("Step 4: opening the order in the tree")
    results = wait_tree_item(edge_win, SEARCH_RESULTS_NODE)
    order = wait_tree_item(edge_win, order_no.strip().lower(), below=results)
    click(edge_win, order)

    node = order
    for name in TREE_PATH_AFTER_ORDER:
        node = wait_tree_item(edge_win, name, below=node)
        click(edge_win, node)
    log.info("Components opened")
    return node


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


# ======================================================= step 5: dispensing ===
# Generic helpers -------------------------------------------------------------
def name_of(ctrl) -> str:
    try:
        return (ctrl.element_info.name or "").strip()
    except Exception:
        return ""


def ctype(ctrl) -> str:
    try:
        return ctrl.element_info.control_type
    except Exception:
        return ""


def safe_descendants(win) -> list:
    try:
        return win.descendants()
    except Exception:
        return []


def find_by_name(controls, text: str, types=None, exact: bool = False):
    want = text.lower()
    for c in controls:
        try:
            if types and ctype(c) not in types:
                continue
            if not is_shown(c):
                continue
            n = name_of(c).lower()
            if (n == want) if exact else (want in n):
                return c
        except Exception:
            continue
    return None


def has_text(win, text: str) -> bool:
    return find_by_name(safe_descendants(win), text) is not None


def field_by_label(controls, label: str, types):
    """A field whose own name contains `label`, or the nearest field to the
    right of (or just below) a text label containing `label`."""
    direct = find_by_name(controls, label, types=types)
    if direct is not None:
        return direct
    want = label.lower()
    # The same text can appear several times (e.g. a section title AND the
    # field's label), so try every matching label and keep the closest field.
    labels = [c for c in controls
              if ctype(c) == "Text" and is_shown(c) and want in name_of(c).lower()]
    fields = [f for f in controls if ctype(f) in types and is_shown(f)]
    best, best_d = None, 10**9
    for lab in labels:
        lx, ly, lr, lb = rect_of(lab)
        lmid = (ly + lb) / 2
        for f in fields:
            try:
                fl, ft, fr, fb = rect_of(f)
                if fl >= lr - 5 and abs((ft + fb) / 2 - lmid) <= 15:
                    d = fl - lr                  # same row, to the right
                elif ft >= lb - 5 and abs(fl - lx) <= 60:
                    d = 1000 + (ft - lb)         # just below
                else:
                    continue
                if d < best_d:
                    best, best_d = f, d
            except Exception:
                continue
    return best


def wait_for(get_controls, finder, desc: str, timeout: float = STEP_TIMEOUT):
    """Call finder(controls) until it returns something."""
    end = time.time() + timeout
    while time.time() < end:
        close_error_dialogs()
        result = finder(get_controls())
        if result is not None:
            return result
        time.sleep(0.3)
    raise TimeoutError(f"{desc} not found within {timeout} s")


def window_stable(win, timeout: float = 30, checks: int = 2) -> None:
    """Wait until a popup's content stops changing (view finished loading)."""
    end = time.time() + timeout
    last, stable = -1, 0
    while time.time() < end:
        n = len(safe_descendants(win))
        if n == last and n > 0:
            stable += 1
            if stable >= checks:
                return
        else:
            stable = 0
        last = n
        time.sleep(0.4)


def edits_of(win) -> list:
    return [e for e in safe_descendants(win) if ctype(e) == "Edit" and is_shown(e)]


def wait_popup(before: set, predicate, desc: str, timeout: float = STEP_TIMEOUT):
    """Wait for a new popup window for which predicate(window) is true."""
    log.info("Waiting for popup: %s", desc)
    end = time.time() + timeout
    while time.time() < end:
        close_error_dialogs()
        for win in new_dialogs(before):
            try:
                if (win.element_info.class_name in POPUP_CLASSES
                        and win.is_visible() and not is_error_dialog(win)
                        and predicate(win)):
                    log.info("  found: %s", describe_window(win))
                    return win
            except Exception:
                continue
        time.sleep(0.5)
    log.warning("Popup '%s' not found; dumping every new window", desc)
    for win in new_dialogs(before):
        try:
            if win.element_info.process_id and process_name(
                    win.element_info.process_id).lower() in ("iexplore.exe", "msedge.exe"):
                dump_window(win, f"while waiting for {desc}")
        except Exception:
            pass
    raise TimeoutError(f"Popup '{desc}' did not appear within {timeout} s")


def wait_closed(win, desc: str, timeout: float = STEP_TIMEOUT) -> None:
    end = time.time() + timeout
    while window_alive(win) and time.time() < end:
        time.sleep(0.5)
    if window_alive(win):
        dump_window(win, f"{desc} still open")
        raise TimeoutError(f"{desc} did not close within {timeout} s")
    log.info("  %s closed", desc)


def press_button(win, names, desc: str = "") -> None:
    """Click the first visible button whose name starts with one of `names`."""
    names = [n.lower() for n in names]
    buttons = [b for b in safe_descendants(win)
               if ctype(b) == "Button" and is_shown(b)]
    for b in buttons:
        n = name_of(b).lower()
        if any(n.startswith(x) for x in names):
            click(win, b)
            return
    log.debug("Buttons available: %s", [name_of(b) for b in buttons])
    raise LookupError(f"Button {names} not found {desc}")


def type_into(win, edit, text: str, tab_after: bool = True) -> None:
    """Real keystrokes (fires the page's change events), then Tab to leave."""
    log.info("Typing %r into %r", text, name_of(edit) or edit.element_info.automation_id)
    log_control(edit, "  field: ")
    # The page can still be busy for a moment, or another window can be in
    # front: try a few times (bring Edge forward, focus, click) before giving up.
    focused = False
    try:
        reported_disabled = not edit.is_enabled()
    except Exception:
        reported_disabled = False
    if reported_disabled:
        # IE mode reports Tare/Net Wt as disabled although they work: don't
        # waste time retrying, go straight to the double-click below.
        log.debug("  field reports disabled; using double-click + typing")
    for attempt in range(1, 1 if reported_disabled else 6):
        try:
            win.set_focus()
        except Exception:
            pass
        try:
            edit.set_focus()
        except Exception:
            pass
        time.sleep(0.3)
        if edit.has_keyboard_focus():
            focused = True
            break
        try:
            edit.click_input()
        except Exception as exc:
            log.debug("  click failed: %s", exc)
        time.sleep(0.5 * attempt)
        if edit.has_keyboard_focus():
            focused = True
            break
        log.debug("  field has no focus yet (attempt %d of 5)", attempt)
    if not focused:
        # IE mode sometimes reports a field as disabled / unfocused even though
        # a real double-click works (seen on Tare Wt). Do what a person does:
        # double-click the field, then type. This is safe because no Backspace
        # is sent; the value is checked afterwards.
        try:
            log.debug("  field enabled=%s, foreground window=%r", edit.is_enabled(),
                      user32.GetForegroundWindow())
        except Exception:
            pass
        log.info("  field doesn't report focus; double-clicking it and typing anyway")
        try:
            win.set_focus()
        except Exception:
            pass
        edit.click_input(double=True)
        time.sleep(0.4)
    # No BACKSPACE: if focus were lost, Backspace means "go back" in IE and
    # tries to leave the page. Ctrl+A then typing replaces the old value.
    keys = "^a" + escape_keys(text) + ("{TAB}" if tab_after else "")
    if focused:
        edit.type_keys(keys, with_spaces=True, pause=0.03, set_foreground=False)
    else:
        # The element claims to be disabled, so pywinauto refuses to type "into"
        # it. Send the keys to whatever has focus (the field we double-clicked).
        # No Ctrl+A here: the double-click already selected the old value (as
        # it does by hand), and if the click did NOT land in the field, Ctrl+A
        # would select the whole page.
        from pywinauto import keyboard
        keyboard.send_keys(escape_keys(text) + ("{TAB}" if tab_after else ""),
                           with_spaces=True, pause=0.03)


def read_value(edit) -> str:
    for getter in (lambda: edit.get_value(),
                   lambda: edit.iface_value.CurrentValue,
                   lambda: edit.window_text()):
        try:
            value = getter()
            if value is not None:
                return str(value).strip()
        except Exception:
            continue
    return ""


def _dropdown_items(win, combo) -> list:
    """Find the entries of an open dropdown.

    In IE mode the open list is often NOT inside the ComboBox: it is a
    separate popup window. So look in the combo, the dialog and every
    top-level window of the same process.
    """
    items = [i for i in safe_descendants(combo) if ctype(i) == "ListItem"]
    if items:
        return items
    items = [i for i in safe_descendants(win) if ctype(i) == "ListItem"]
    if items:
        return items
    try:
        pid = win.element_info.process_id
        for w in Desktop(backend="uia").windows():
            try:
                if w.element_info.process_id == pid and w.handle != win.handle:
                    items += [i for i in safe_descendants(w) if ctype(i) == "ListItem"]
            except Exception:
                continue
    except Exception:
        pass
    return items


def _value_matches(combo, want: str) -> bool:
    value = (read_value(combo) or name_of(combo)).strip().lower()
    return bool(value) and (value == want or want in value)


def select_option(win, combo, option: str) -> None:
    """Pick an entry in a dropdown, like a user would (open + click).

    If the entries can't be seen through UI Automation (IE-mode HTML
    dropdowns), fall back to the keyboard: type the entry's name, which jumps
    to it, then check what the dropdown shows.
    """
    want = option.lower()
    log.info("Selecting %r in dropdown %r", option, name_of(combo) or combo.element_info.automation_id)
    try:
        combo.set_focus()            # also scrolls it into view
    except Exception:
        pass
    try:
        combo.expand()
    except Exception as exc:
        log.debug("  expand() failed: %s", exc)

    target, items = None, []
    end = time.time() + 3
    while time.time() < end and target is None:
        time.sleep(0.5)
        items = _dropdown_items(win, combo)
        target = (next((i for i in items if name_of(i).strip().lower() == want), None)
                  or next((i for i in items if want in name_of(i).lower()), None))
    log.debug("  options seen: %s", [name_of(i) for i in items])

    if target is not None:
        try:
            if is_shown(target):
                target.click_input()          # real click fires the page's events
            else:
                target.select()
        except Exception as exc:
            log.debug("  click failed (%s); using select()", exc)
            target.select()
        time.sleep(0.5)
        try:
            combo.collapse()
        except Exception:
            pass
        log.info("  dropdown now shows %r", read_value(combo) or name_of(combo))
        return

    # --- keyboard fallback ------------------------------------------------
    log.info("  entries not visible to the script; selecting with the keyboard")
    try:
        combo.collapse()
    except Exception:
        combo.type_keys("{ESC}", set_foreground=False)
    time.sleep(0.3)
    try:
        combo.set_focus()
    except Exception:
        pass
    # Typing the text quickly jumps straight to the matching entry.
    combo.type_keys(escape_keys(option), with_spaces=True, pause=0.01,
                    set_foreground=False)
    time.sleep(0.5)
    if not _value_matches(combo, want):
        # Step through the list from the top until it matches.
        combo.type_keys("{HOME}", set_foreground=False)
        time.sleep(0.2)
        last = None
        for _ in range(300):
            if _value_matches(combo, want):
                break
            value = read_value(combo) or name_of(combo)
            if value == last:
                break                      # end of the list
            last = value
            combo.type_keys("{DOWN}", set_foreground=False)
            time.sleep(0.1)
    shown = read_value(combo) or name_of(combo)
    log.info("  dropdown now shows %r", shown)
    if not shown:
        log.warning("  can't read the dropdown's value; assuming %r was selected "
                    "by typing it - check the screen", option)
        return
    if not _value_matches(combo, want):
        dump_window(win, f"option '{option}' not selected")
        raise LookupError(f"Could not select {option!r}; dropdown shows {shown!r}")


def confirm(step: str) -> None:
    if not CONFIRM_STEPS:
        log.info("--- %s", step)
        return
    answer = input(f"\n>>> Next: {step}. Press Enter to run it, or type s to stop: ")
    if answer.strip().lower() == "s":
        raise KeyboardInterrupt("Stopped by user")
    log.info("--- %s", step)


# Signature popups --------------------------------------------------------------
def has_password(win) -> bool:
    return any(is_password_field(e) for e in edits_of(win))


def sign(before: set, fields: list, desc: str):
    """
    Fill an electronic-signature popup.
    `fields` is a list of ("password" | "text", value) in tab order, starting
    at the first password field (the one that has focus).
    """
    win = wait_popup(before, has_password, desc)
    window_stable(win, timeout=10)
    edits = edits_of(win)
    start = next(i for i, e in enumerate(edits) if is_password_field(e))
    if fields[0][0] == "text":
        # Signature starting with a Logon ID: the text field before the password
        start = max(0, start - 1)
    targets = edits[start:start + len(fields)]
    if len(targets) < len(fields):
        dump_window(win, desc)
        raise LookupError(f"{desc}: expected {len(fields)} fields, found {len(targets)}")
    for (kind, value), edit in zip(fields, targets):
        fill(win, edit, value, f"{desc} {kind}")
    before_ok = current_window_handles()
    try:
        press_button(win, ["ok", "sign", "submit"], desc)
    except LookupError:
        targets[-1].type_keys("{ENTER}", set_foreground=False)
    return win, before_ok


# The dispensing flow for one component --------------------------------------
def tree_components(edge_win, order_no: str):
    """Make sure order > General > Components is open; return the node."""
    for item in tree_items(edge_win):
        if name_of(item).lower() == "components":
            return item
    return open_components(edge_win, order_no)


def context_menu(edge_win, item, entry_name: str, before: set) -> None:
    """Right-click a tree item and click the menu entry `entry_name`."""
    log.info("Right-clicking component %r", name_of(item))
    edge_win.set_focus()
    item.click_input(button="right")
    time.sleep(0.5)

    def menu_entry(_):
        hit = find_by_name(page_controls(edge_win), entry_name)
        if hit is not None:
            return hit
        for win in new_windows(before):          # menu as its own window
            hit = find_by_name(safe_descendants(win), entry_name)
            if hit is not None:
                return hit
        return None

    entry = wait_for(lambda: None, menu_entry, f"context menu entry '{entry_name}'",
                     timeout=10)
    log.info("Clicking menu entry %r", name_of(entry))
    entry.click_input()


def start_dispense(edge_win, item) -> object:
    """Right-click the component, choose 'Dispense Component', return wizard."""
    before = current_window_handles()
    context_menu(edge_win, item, CONTEXT_MENU_ITEM, before)
    return wait_popup(before, lambda w: has_text(w, "select module"), "Setup Wizard")


DROPDOWN_TYPES = ("ComboBox", "Edit")
OPTION_TYPES = ("ListItem", "Text", "DataItem", "MenuItem", "Hyperlink", "TreeItem")


def wizard_select(wizard, label: str, option: str) -> None:
    try:
        field = wait_for(lambda: safe_descendants(wizard),
                         lambda cs: field_by_label(cs, label, DROPDOWN_TYPES),
                         f"dropdown '{label}'", timeout=30)
    except TimeoutError:
        dump_window(wizard, f"dropdown '{label}' not found")
        raise
    log_control(field, f"  field for '{label}': ")
    if ctype(field) == "ComboBox":
        select_option(wizard, field, option)
    else:
        select_custom_dropdown(wizard, field, option)


def select_custom_dropdown(win, field, option: str) -> None:
    """Dropdowns built by the web page itself (a text box + arrow + a list
    that appears). Open it, then click the entry whose text matches."""
    want = option.lower()
    log.info("Selecting %r in custom dropdown %r", option, name_of(field))
    controls = safe_descendants(win)

    # Arrow/icon just right of the field, if there is one; otherwise the field.
    _, f_top, f_right, f_bottom = rect_of(field)
    f_mid = (f_top + f_bottom) / 2
    arrows = [c for c in controls
              if ctype(c) in ("Image", "Button") and is_shown(c)
              and 0 <= rect_of(c)[0] - f_right <= 30
              and abs((rect_of(c)[1] + rect_of(c)[3]) / 2 - f_mid) <= 12]
    opener = sorted(arrows, key=lambda c: rect_of(c)[0])[0] if arrows else field
    log_control(opener, "  opening with: ")
    before = current_window_handles()
    win.set_focus()
    opener.click_input()
    time.sleep(0.5)

    def option_ctrl(_):
        places = [safe_descendants(win)] + [safe_descendants(w)
                                            for w in new_windows(before)]
        for cs in places:
            for c in cs:
                try:
                    if (ctype(c) in OPTION_TYPES and is_shown(c)
                            and name_of(c).lower() == want
                            and rect_of(c)[1] >= f_top):     # in the list, not a label above
                        return c
                except Exception:
                    continue
        return None

    try:
        entry = wait_for(lambda: None, option_ctrl, f"option '{option}'", timeout=10)
    except TimeoutError:
        dump_window(win, f"list for '{option}' (after opening)")
        raise
    log_control(entry, "  clicking option: ")
    entry.click_input()
    time.sleep(0.5)
    log.info("  field now shows %r", read_value(field) or name_of(field))


def run_wizard(wizard, password: str) -> None:
    window_stable(wizard, timeout=20)
    dump_window(wizard, "Setup Wizard opened", debug_only=True)
    wizard_select(wizard, "select module", WIZARD_MODULE)
    press_button(wizard, ["next"], "in Setup Wizard")

    # View 2: container type + printer
    wait_for(lambda: safe_descendants(wizard),
             lambda cs: find_by_name(cs, "container type"), "'Container Type' view")
    window_stable(wizard, timeout=20)
    wizard_select(wizard, "container type", WIZARD_CONTAINER_TYPE)
    wizard_select(wizard, "printer", WIZARD_PRINTER)

    before = current_window_handles()
    press_button(wizard, ["next"], "in Setup Wizard")
    comments = wait_popup(before,
                          lambda w: not has_password(w) and edits_of(w)
                          and (has_text(w, "enter comments") or has_text(w, "comment")),
                          "Comments")
    window_stable(comments, timeout=10)
    def area(e):
        left, top, right, bottom = rect_of(e)
        return (right - left) * (bottom - top)
    big = max(edits_of(comments), key=area)      # the big comment box
    fill(comments, big, COMMENT_TEXT, "comment")
    before = current_window_handles()
    press_button(comments, ["ok"], "in Comments")
    esig, _ = sign(before, [("password", password)], "Electronic Signature")
    wait_closed(esig, "Electronic Signature")
    if window_alive(comments):
        wait_closed(comments, "Comments")

    # View 3: just press Next once it has loaded
    window_stable(wizard, timeout=30)
    press_button(wizard, ["next"], "in Setup Wizard")

    # View 4: six checklist dropdowns
    def six_combos(cs):
        combos = [c for c in cs if ctype(c) == "ComboBox"]
        return combos if len(combos) >= len(CHECKLIST_ANSWERS) else None
    combos = wait_for(lambda: safe_descendants(wizard), six_combos, "checklist dropdowns")
    window_stable(wizard, timeout=20)
    combos = sorted(six_combos(safe_descendants(wizard)), key=lambda c: rect_of(c)[1])
    for combo, answer in zip(combos, CHECKLIST_ANSWERS):
        if answer:
            select_option(wizard, combo, answer)
    press_button(wizard, ["next"], "in Setup Wizard")

    # Optional 'hygroscopic' view, then the wizard closes.
    end = time.time() + STEP_TIMEOUT
    while window_alive(wizard) and time.time() < end:
        if has_text(wizard, "hygroscopic"):
            log.info("Hygroscopic view shown - pressing Next")
            window_stable(wizard, timeout=10)
            press_button(wizard, ["next"], "on hygroscopic view")
            time.sleep(1)
        time.sleep(0.5)
    wait_closed(wizard, "Setup Wizard", timeout=5)


def _tree_labels(win) -> list:
    """Visible node labels (Text) of a small tree in a popup."""
    result = []
    for c in safe_descendants(win):
        try:
            name = name_of(c).replace("\xa0", " ").strip()
            if ctype(c) == "Text" and is_shown(c) and name and name not in ("+", "-"):
                result.append(c)
        except Exception:
            continue
    return result


def expand_popup_node(win, node, desc: str, timeout: float = 8) -> list:
    """Click a tree node in a popup and return its children (the new labels
    that appear under it, indented further), top to bottom."""
    nl, nt, nr, nb = rect_of(node)
    buttons = [b for b in safe_descendants(win) if ctype(b) == "Button" and is_shown(b)]
    bottom = min([rect_of(b)[1] for b in buttons if rect_of(b)[1] > nb] or [10**9])

    def key(c):
        return (name_of(c), rect_of(c))
    known = {key(c) for c in _tree_labels(win)}

    def children():
        indented, other = [], []
        for c in _tree_labels(win):
            l, t, r, b = rect_of(c)
            if key(c) in known or t < nb - 2 or t >= bottom:
                continue
            (indented if l > nl + 3 else other).append(c)
        # Prefer real children (indented); otherwise any new list below it.
        kids = indented or other
        return sorted(kids, key=lambda c: (rect_of(c)[1], rect_of(c)[0])) or None

    # Try: click the label; then the '+' in front of it; then double-click.
    plus = None
    for c in safe_descendants(win):
        try:
            if (ctype(c) == "Text" and name_of(c).strip() == "+"
                    and rect_of(c)[2] <= nl and abs(rect_of(c)[1] - nt) <= 8):
                plus = c
        except Exception:
            continue
    attempts = [("click the label", lambda: node.click_input())]
    if plus is not None:
        attempts.append(("click the '+'", lambda: plus.click_input()))
    attempts.append(("double-click the label", lambda: node.click_input(double=True)))

    for how, action in attempts:
        log.info("Opening %r in the popup tree (%s)", desc, how)
        action()
        try:
            kids = wait_for(lambda: None, lambda _: children(),
                            f"items under {desc!r}", timeout=timeout)
            log.info("  %d item(s) under %r: %s", len(kids), desc,
                     [name_of(k) for k in kids[:10]])
            return kids
        except TimeoutError:
            continue
    dump_window(win, f"nothing appeared under {desc!r}")
    raise LookupError(f"No items appeared under {desc!r} in the popup")


def select_source(edge_win, password: str, verifier_id: str, verifier_pw: str) -> None:
    btn = wait_for(lambda: page_controls(edge_win),
                   lambda cs: find_by_name(cs, "select source", types=("Button",)),
                   "'Select Source' button")
    before = current_window_handles()
    click(edge_win, btn)
    esig, before_ok = sign(before, [("password", password), ("text", verifier_id),
                                    ("password", verifier_pw)],
                           "Select Source signature")

    src = wait_popup(before_ok, lambda w: has_text(w, "available"),
                     "Select Source Container")
    window_stable(src, timeout=15)

    # The popup holds a small tree ("+ Allocations", "+ Available"), like the
    # Orders tree: every node is its own Text label, so click the label itself.
    available = wait_for(lambda: safe_descendants(src),
                         lambda cs: find_by_name(cs, "available", types=("Text",),
                                                 exact=True),
                         "'Available' node", timeout=15)
    level1 = expand_popup_node(src, available, "Available")
    log.info("Clicking first item under 'Available': %r", name_of(level1[0]))
    level2 = expand_popup_node(src, level1[0], name_of(level1[0]))
    log.info("Clicking first item of the new list: %r", name_of(level2[0]))
    level2[0].click_input()
    time.sleep(0.5)
    window_stable(src, timeout=10)
    dump_window(src, "Select Source Container before OK", debug_only=True)
    press_button(src, ["ok"], "in Select Source Container")
    wait_closed(src, "Select Source Container")

    lot = field_by_label(page_controls(edge_win), "lot", ("Edit",))
    log.info("Lot field now: %r", read_value(lot) if lot else "<not found>")


def destination_field(edge_win, label: str):
    """The Edit to the right of `label` inside the 'Destination Container'
    group (Tare Wt / Net Wt)."""
    controls = page_controls(edge_win)
    auto_id = DEST_FIELD_IDS.get(label.lower())
    for c in controls:
        try:
            if (auto_id and ctype(c) == "Edit"
                    and c.element_info.automation_id == auto_id and is_shown(c)):
                log_control(c, f"  '{label}' field (by ID): ")
                return c
        except Exception:
            continue
    log.warning("No field with ID %r; looking next to the label instead", auto_id)
    group = find_by_name(controls, "destination container", types=("Text",))
    gtop = rect_of(group)[1] if group is not None else -10**9
    # The group's left edge: labels left of it belong to Source Container.
    gleft = rect_of(group)[0] - 60 if group is not None else -10**9
    if group is None:
        log.warning("'Destination Container' group not found; searching the whole page")
    want = label.lower()
    labels = [c for c in controls
              if ctype(c) == "Text" and is_shown(c) and rect_of(c)[1] > gtop
              and rect_of(c)[0] >= gleft
              and name_of(c).replace("\xa0", " ").strip().lower().startswith(want)]
    edits = [e for e in controls if ctype(e) == "Edit" and is_shown(e)
             and rect_of(e)[1] > gtop and rect_of(e)[0] >= gleft]
    best, best_d = None, 10**9
    for lab in labels:
        lx, ly, lr, lb = rect_of(lab)
        lmid = (ly + lb) / 2
        for e in edits:
            el, et, er, eb = rect_of(e)
            if el >= lr - 5 and abs((et + eb) / 2 - lmid) <= 15 and el - lr < best_d:
                best, best_d = e, el - lr
    if best is None:
        dump_page(edge_win, f"'{label}' field not found")
        raise LookupError(f"'{label}' field not found in 'Destination Container'")
    log_control(best, f"  '{label}' field: ")
    return best


def enter_weights(edge_win) -> None:
    dump_page(edge_win, "dispensing page before weights", debug_only=True)
    controls = page_controls(edge_win)
    qty_field = field_by_label(controls, "required qty", ("Edit",))
    if qty_field is None:
        raise LookupError("'Required Qty' field not found")
    qty = read_value(qty_field)
    log.info("Required Qty = %r", qty)
    if not qty:
        raise ValueError("Required Qty is empty")

    if PAUSE_AFTER_QTY:
        log.info("PAUSED after Required Qty - you can take over in Edge now.")
        answer = input("\n>>> Paused. Type 'c' + Enter to let the script continue "
                       "with Tare/Net Wt, or just Enter to stop the script: ")
        if answer.strip().lower() != "c":
            log.info("Stopped by the user after Required Qty (manual takeover).")
            raise KeyboardInterrupt
        log.info("Continuing with Tare/Net Wt")

    def message_shown(text):
        return find_by_name(page_controls(edge_win), text) is not None

    def wait_message(text, present: bool, timeout: float) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if message_shown(text) == present:
                return True
            time.sleep(0.4)
        return False

    # Syncade is still processing the Select Source choice for a moment; the
    # weights are only accepted once it asks to "Tare the dispensing container".
    wait_for_page_stable(edge_win, PAGE_TIMEOUT)
    if wait_message(TARE_MESSAGE, True, 20):
        log.info("Page asks to tare the container - entering weights")
    else:
        log.warning("'%s' prompt not seen; entering weights anyway", TARE_MESSAGE)

    def enter(label, value):
        field = destination_field(edge_win, label)
        before = current_window_handles()
        type_into(edge_win, field, value)
        time.sleep(0.7)
        shown = read_value(field)
        log.info("  %s now shows %r", label, shown)
        try:
            if shown and float(shown.replace(",", "")) != float(value.replace(",", "")):
                raise RuntimeError(f"{label!r} shows {shown!r} instead of {value!r} - stopped")
        except ValueError:
            pass
        popups = [w for w in new_dialogs(before)
                  if w.element_info.class_name in POPUP_CLASSES and w.is_visible()]
        if popups:
            for w in popups:
                dump_window(w, f"unexpected popup after typing {label}")
            raise RuntimeError(f"A popup opened after typing into {label!r} - "
                               "stopped (see the dump in the log)")

    # Tare: accepted when the "Tare the dispensing container" prompt goes away.
    for attempt in (1, 2):
        enter("tare wt", TARE_WEIGHT)
        if wait_message(TARE_MESSAGE, False, 8):
            break
        log.warning("Tare prompt still shown after typing Tare Wt (attempt %d)", attempt)
    # Net: accepted when the "Press 'Complete'" message appears.
    for attempt in (1, 2):
        enter("net wt", qty)
        if wait_message(COMPLETE_MESSAGE, True, 10):
            break
        log.warning("'Press Complete' not shown after typing Net Wt (attempt %d)", attempt)

    try:
        wait_for(lambda: page_controls(edge_win),
                 lambda cs: find_by_name(cs, COMPLETE_MESSAGE),
                 "'Press Complete' message", timeout=15)
        log.info("'Press Complete' message is shown")
    except TimeoutError:
        log.warning("'Press Complete' message not seen - check the weights!")
        raise


def complete(edge_win, password: str, verifier_id: str, verifier_pw: str) -> None:
    btn = wait_for(lambda: page_controls(edge_win),
                   lambda cs: find_by_name(cs, "complete", types=("Button",), exact=True),
                   "'Complete' button")
    before = current_window_handles()
    click(edge_win, btn)
    comments = wait_popup(before, lambda w: has_text(w, "return to inv"), "Comments")
    window_stable(comments, timeout=10)
    before = current_window_handles()
    press_button(comments, ["return to inv"], "in Comments")

    esig1, before_ok = sign(before, [("password", password)], "Electronic Signature")
    esig2, _ = sign(before_ok | {esig1.handle},
                    [("text", verifier_id), ("password", verifier_pw)],
                    "Electronic Signature (verifier)")
    wait_closed(esig2, "Verifier signature")


def find_component(edge_win, order_no: str, item_name: str):
    """The component's node in the tree. After a dispense the tree may have
    been reloaded or collapsed: if needed, click Components again and wait."""
    item = None
    end = time.time() + TREE_TIMEOUT
    while item is None and time.time() < end:
        components = tree_components(edge_win, order_no)
        item = next((c for c in children_of(edge_win, components)
                     if name_of(c) == item_name), None)
        if item is None:
            log.info("  %r not visible under Components; clicking Components", item_name)
            click(edge_win, components)
            time.sleep(1.5)
            wait_for_page_stable(edge_win, PAGE_TIMEOUT)
    if item is None:
        log_tree(edge_win, f"{item_name} not found")
        raise LookupError(f"Component {item_name!r} not found under Components")
    return item


def pick_from_list(win, text: str, timeout: float = 30):
    """Find an entry called `text` in a (long) list in a popup and click it."""
    want = text.lower()
    controls = safe_descendants(win)
    # If the popup has a filter/search box, use it to shorten the list.
    flt = next((e for e in controls if ctype(e) == "Edit" and is_shown(e)
                and "filter" in (e.element_info.automation_id or "").lower()), None)
    if flt is not None:
        log.info("  typing %r into the filter box", text)
        fill(win, flt, text, "filter")
        time.sleep(1.5)

    entry_types = ("ListItem", "DataItem", "TreeItem", "Text", "Hyperlink", "Custom")

    def find(cs):
        hits = [c for c in cs if ctype(c) in entry_types
                and name_of(c).replace("\xa0", " ").strip().lower() == want]
        return hits[0] if hits else None

    try:
        entry = wait_for(lambda: safe_descendants(win), find, f"list entry {text!r}",
                         timeout=timeout)
    except TimeoutError:
        dump_window(win, f"entry {text!r} not found")
        raise
    log_control(entry, "  entry: ")
    try:
        entry.iface_scroll_item.ScrollIntoView()     # long list: scroll to it
        time.sleep(0.5)
    except Exception:
        pass
    try:
        if is_shown(entry):
            entry.click_input()
        else:
            raise RuntimeError("not on screen")
    except Exception as exc:
        log.debug("  click failed (%s); trying select()/invoke()", exc)
        try:
            entry.select()
        except Exception:
            entry.invoke()
    time.sleep(1)


def pick_tree_node(win, text: str, max_scrolls: int = 80) -> None:
    """Select a node in a long tree inside a popup (e.g. Select Location).

    The filter box doesn't work there, and nodes that are scrolled out of view
    have no position (0x0). So scroll the tree with the mouse wheel until the
    node is visible, then click its label.
    """
    from pywinauto import mouse
    want = text.lower()

    def node():
        for c in safe_descendants(win):
            try:
                if (ctype(c) == "Text"
                        and name_of(c).replace("\xa0", " ").strip().lower() == want):
                    return c
            except Exception:
                continue
        return None

    target = wait_for(lambda: None, lambda _: node(), f"tree node {text!r}", timeout=20)

    # Visible tree area: the scrolling box that holds the nodes (the DataItem
    # whose name is all the node names glued together, '+NODE1+NODE2...').
    controls = safe_descendants(win)
    boxes = [c for c in controls if ctype(c) == "DataItem" and is_shown(c)
             and name_of(c).startswith("+") and name_of(c).count("+") > 3]
    if boxes:
        left, top, right, bottom = rect_of(max(boxes, key=lambda c: len(name_of(c))))
    else:
        ok = find_by_name(controls, "ok", types=("Button",), exact=True)
        l, t, r, b = rect_of(win)
        left, top, right = l + 10, t + 120, r - 10
        bottom = rect_of(ok)[1] - 5 if ok is not None else b - 60
    log.info("Looking for %r in the tree (box x %d-%d, y %d-%d)",
             text, left, right, top, bottom)
    # A blank spot inside the box: right side (labels are short), but left of
    # the scrollbar.
    blank = (right - 45, int((top + bottom) / 2))

    def visible(c):
        l, t, r, b = rect_of(c)
        return r > l and b > t and t >= top and b <= bottom

    def first_label_pos():
        for c in safe_descendants(win):
            if (ctype(c) == "Text" and name_of(c).strip() not in ("+", "", "\xa0")
                    and is_shown(c) and top <= rect_of(c)[1] <= bottom):
                return name_of(c), rect_of(c)[1]
        return None

    # Wheel messages go to the window that has focus: click a blank spot in
    # the tree box first so the dialog (and the box) gets it.
    try:
        win.set_focus()
    except Exception:
        pass
    mouse.click(coords=blank)
    time.sleep(0.3)
    # Known position: it is always LOCATION_SCROLLS wheel scrolls down.
    if not visible(node() or target):
        for _ in range(LOCATION_SCROLLS):
            mouse.scroll(coords=blank, wheel_dist=-3)
            time.sleep(0.15)
        time.sleep(0.3)

    methods = ["wheel", "pagedown", "uia"]
    method, stuck = methods[0], 0
    for i in range(max_scrolls):
        target = node() or target
        if visible(target):
            break
        t = rect_of(target)[1]
        down = not (is_shown(target) and t < top)
        before_pos = first_label_pos()
        try:
            if method == "wheel":
                mouse.scroll(coords=blank, wheel_dist=-3 if down else 3)
            elif method == "pagedown":
                win.type_keys("{PGDN}" if down else "{PGUP}", set_foreground=False)
            else:
                for c in [win] + safe_descendants(win):
                    try:
                        c.iface_scroll.Scroll(0, 3 if down else 1)  # vertical: large step
                        break
                    except Exception:
                        continue
        except Exception as exc:
            log.debug("  scroll by %s failed: %s", method, exc)
        time.sleep(0.4)
        if first_label_pos() == before_pos:
            stuck += 1
            if stuck >= 3 and methods.index(method) < len(methods) - 1:
                method = methods[methods.index(method) + 1]
                log.info("  the tree didn't move; trying to scroll with %s", method)
                stuck = 0
        else:
            stuck = 0
    else:
        dump_window(win, f"tree node {text!r} never became visible")
        raise LookupError(f"Could not scroll {text!r} into view")

    log_control(target, "  node: ")
    target.click_input()
    time.sleep(0.5)


def check_in(edge_win, order_no: str, item_name: str, password: str) -> None:
    """Right-click > Check In > Select Location > location > OK > OK > e-sign."""
    log.info("--- Check-in for %s", item_name)
    item = find_component(edge_win, order_no, item_name)
    before = current_window_handles()
    context_menu(edge_win, item, CHECK_IN_MENU_ITEM, before)
    popup = wait_popup(before, lambda w: has_text(w, "check-in dispense containers")
                       or has_text(w, "select location"), "Check In")
    window_stable(popup, timeout=15)
    dump_window(popup, "Check In opened", debug_only=True)

    before_loc = current_window_handles()
    # "Select Location." is a link-like text with an icon, not a button.
    link = wait_for(lambda: safe_descendants(popup),
                    lambda cs: find_by_name(cs, "select location", types=("Text", "Hyperlink")),
                    "'Select Location' link", timeout=15)
    log.info("Clicking %r", name_of(link))
    link.click_input()
    # The list normally opens as its own popup; in case it opens inside the
    # Check In popup instead, accept that too.
    log.info("Waiting for the location list")
    loc, end = None, time.time() + STEP_TIMEOUT
    while loc is None and time.time() < end:
        close_error_dialogs()
        for w in new_dialogs(before_loc):
            try:
                if (w.element_info.class_name in POPUP_CLASSES and w.is_visible()
                        and not is_error_dialog(w) and len(safe_descendants(w)) > 5):
                    loc = w
                    break
            except Exception:
                continue
        if loc is None and has_text(popup, CHECK_IN_LOCATION):
            loc = popup
        if loc is None:
            time.sleep(0.5)
    if loc is None:
        dump_window(popup, "location list did not appear")
        raise TimeoutError("The location list did not appear")
    log.info("  location list: %s", describe_window(loc))
    window_stable(loc, timeout=20)
    dump_window(loc, "location list", debug_only=True)
    pick_tree_node(loc, CHECK_IN_LOCATION)
    if loc is not popup:
        press_button(loc, ["ok"], "in the location list")
        wait_closed(loc, "location list")

    window_stable(popup, timeout=15)
    dump_window(popup, "Check In after choosing location", debug_only=True)
    if not has_text(popup, CHECK_IN_LOCATION):
        log.warning("Check In popup doesn't show %r - check the screen", CHECK_IN_LOCATION)
    before_sig = current_window_handles()
    press_button(popup, ["ok"], "in Check In")
    esig, _ = sign(before_sig, [("password", password)], "Check-in signature")
    wait_closed(esig, "Check-in signature")
    if window_alive(popup):
        wait_closed(popup, "Check In")
    wait_for_page_stable(edge_win, PAGE_TIMEOUT)
    log.info("Check-in for %s done", item_name)


def dispense_component(edge_win, order_no: str, item_name: str,
                       password: str, verifier_id: str, verifier_pw: str,
                       skip_dispense: bool = False) -> None:
    log.info("=" * 70)
    log.info("COMPONENT %s", item_name)
    started = time.time()
    if skip_dispense:
        log.info("Skipping dispensing of %s (SKIP_FIRST_DISPENSE) - check-in only",
                 item_name)
        if DO_CHECK_IN:
            check_in(edge_win, order_no, item_name, password)
        log.info("COMPONENT %s done", item_name)
        return
    item = find_component(edge_win, order_no, item_name)

    confirm(f"open Setup Wizard for {item_name}")
    wizard = start_dispense(edge_win, item)
    confirm("fill in the Setup Wizard")
    run_wizard(wizard, password)

    wait_for_page_stable(edge_win, PAGE_TIMEOUT)
    confirm("Select Source (lot)")
    select_source(edge_win, password, verifier_id, verifier_pw)
    confirm("enter Tare and Net weight")
    enter_weights(edge_win)
    confirm("press Complete and sign")
    complete(edge_win, password, verifier_id, verifier_pw)

    wait_for_page_stable(edge_win, PAGE_TIMEOUT)
    log.info("COMPONENT %s dispensed", item_name)
    if DO_CHECK_IN:
        check_in(edge_win, order_no, item_name, password)
    log.info("COMPONENT %s done in %.0f s", item_name, time.time() - started)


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
    verifier_id = globals().get("VERIFIER_ID") or input("Verifier Logon ID: ")
    verifier_pw = globals().get("VERIFIER_PASSWORD") or getpass("Verifier password: ")
    order_no = str(ORDER or "").strip()
    while not order_no:
        order_no = input("Order number: ").strip()
    log.info("Order number: %s", order_no)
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
    dump_page(edge_win, "Orders page loaded", debug_only=True)

    # ---- Step 3: Quick Search for the order -------------------------------
    quick_search(edge_win, order_no)

    # ---- Step 4: Search Results > order > General > Components ------------
    components = open_components(edge_win, order_no)

    # ---- Step 5: dispense every component ---------------------------------
    time.sleep(1)
    wait_for_page_stable(edge_win, PAGE_TIMEOUT)
    log_tree(edge_win, "after opening Components", debug_only=True)
    components = tree_components(edge_win, order_no)
    names = [name_of(c) for c in children_of(edge_win, components)]
    log.info("Components has %d item(s): %s", len(names), names)
    if MAX_ITEMS is not None:
        names = names[:MAX_ITEMS]
        log.info("Processing %d of them (MAX_ITEMS = %s)", len(names), MAX_ITEMS)

    for i, item_name in enumerate(names, 1):
        log.info("Component %d of %d: %s", i, len(names), item_name)
        dispense_component(edge_win, order_no, item_name,
                           password, verifier_id, verifier_pw,
                           skip_dispense=(SKIP_FIRST_DISPENSE and i == 1))
    log.info("All done: %d component(s) processed.", len(names))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.warning("Stopped by the user.")
    except Exception:
        log.exception("The script stopped with an error:")
    finally:
        # Keep the console open so the messages can be read.
        input("\nPress Enter to close...")
