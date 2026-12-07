"""
Open Microsoft Edge on a URL, wait for the login popup, and sign in.

Works without admin rights. Uses pywinauto's UI Automation backend, which can
read Edge's own "Sign in to access this site" dialog and the Windows Security
credential dialog.

Safe with other Edge windows open: the script remembers which windows existed
before it started Edge and only ever touches windows that appeared afterwards.

Install once (per user, no admin):
    python -m pip install --user pywinauto

Credentials:
    Set the environment variables SITE_USER and SITE_PASS, or the script asks
    for them when it starts. Avoid writing the password into this file.
"""

import os
import subprocess
import time
from getpass import getpass

from pywinauto import Desktop
from pywinauto.timings import TimeoutError as PwaTimeoutError

# ---------------------------------------------------------------- settings ---
URL = "https://your-site-here"          # <- change this
LOGIN_TIMEOUT = 60                       # seconds to wait for the popup

EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

# Window classes that can host the login fields:
#   Chrome_WidgetWin_1           -> Edge windows and Edge's own sign-in dialog
#   Credential Dialog Xaml Host  -> Windows Security credential prompt
POPUP_CLASSES = {"Chrome_WidgetWin_1", "Credential Dialog Xaml Host"}

USERNAME_NAMES = {"username", "user name", "user", "email", "brugernavn"}
PASSWORD_NAMES = {"password", "adgangskode"}


# ----------------------------------------------------------------- helpers ---
def find_edge() -> str:
    for path in EDGE_PATHS:
        if os.path.exists(path):
            return path
    return "msedge"  # fall back to whatever is on PATH / App Paths


def current_window_handles() -> set:
    """Handles of all candidate windows that exist right now."""
    handles = set()
    for win in Desktop(backend="uia").windows():
        try:
            if win.element_info.class_name in POPUP_CLASSES:
                handles.add(win.handle)
        except Exception:
            pass
    return handles


def launch_edge(url: str) -> None:
    # Edge opens a new window in the normal user context: no elevation needed.
    subprocess.Popen([find_edge(), "--new-window", url])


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


def find_login_fields(ignore_handles: set):
    """
    Look only in windows that did NOT exist before Edge was started.
    Return (username_edit, password_edit, window) or None if not visible yet.
    """
    for win in Desktop(backend="uia").windows():
        try:
            if win.handle in ignore_handles:
                continue  # one of the user's existing windows: never touch it
            if win.element_info.class_name not in POPUP_CLASSES:
                continue
            edits = win.descendants(control_type="Edit")
        except Exception:
            continue  # window closed or not accessible right now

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


def wait_for_login_fields(ignore_handles: set, timeout: float):
    end = time.time() + timeout
    while time.time() < end:
        found = find_login_fields(ignore_handles)
        if found:
            return found
        time.sleep(0.5)
    raise PwaTimeoutError(f"Login popup did not appear within {timeout} s")


def fill(win, edit, text: str) -> None:
    """Put text into a field without ever typing into another window."""
    win.set_focus()

    # 1) Preferred: set the value directly through UI Automation.
    #    No keystrokes are sent, so nothing can land in another window.
    try:
        edit.set_edit_text(text)
        return
    except Exception:
        pass

    # 2) Fallback: type, but only after confirming the field has focus.
    edit.set_focus()
    time.sleep(0.2)
    if not edit.has_keyboard_focus():
        raise RuntimeError(
            "Login field did not get keyboard focus - stopping instead of "
            "typing into the wrong window."
        )
    edit.type_keys("^a{BACKSPACE}", set_foreground=False)
    edit.type_keys(escape_keys(text), with_spaces=True, pause=0.02,
                   set_foreground=False)


def submit(win, pass_edit) -> None:
    """Click the sign-in button if there is one, otherwise press Enter."""
    for title in ("Sign in", "Log ind", "OK"):
        try:
            btn = win.child_window(title=title, control_type="Button")
            if btn.exists(timeout=0.5):
                btn.invoke()
                return
        except Exception:
            pass
    pass_edit.set_focus()
    if pass_edit.has_keyboard_focus():
        pass_edit.type_keys("{ENTER}", set_foreground=False)


# -------------------------------------------------------------------- main ---
def main() -> None:
    username = os.environ.get("SITE_USER") or input("Username: ")
    password = os.environ.get("SITE_PASS") or getpass("Password: ")

    existing = current_window_handles()   # remember the user's open windows
    launch_edge(URL)
    print("Edge started, waiting for the login popup...")

    user_edit, pass_edit, win = wait_for_login_fields(existing, LOGIN_TIMEOUT)
    print(f"Login popup found in window: {win.window_text()!r}")

    if user_edit is not None:
        fill(win, user_edit, username)
    fill(win, pass_edit, password)
    submit(win, pass_edit)
    print("Credentials submitted.")


if __name__ == "__main__":
    main()
