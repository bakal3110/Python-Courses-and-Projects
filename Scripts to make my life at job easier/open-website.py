"""
Open Microsoft Edge on a URL, wait for the login popup, and sign in.

Works without admin rights. Uses pywinauto's UI Automation backend, which can
read Edge's own "Sign in to access this site" dialog and the Windows Security
credential dialog.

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
#   Chrome_WidgetWin_1           -> Edge's own sign-in dialog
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


def launch_edge(url: str) -> None:
    # Edge opens a new window in the normal user context: no elevation needed.
    subprocess.Popen([find_edge(), "--new-window", url])


def escape_keys(text: str) -> str:
    """Escape characters that pywinauto's type_keys treats as commands."""
    special = set("+^%~(){}[]")
    return "".join("{" + c + "}" if c in special else c for c in text)


def find_login_fields():
    """Return (username_edit, password_edit, window) or None if not visible yet."""
    desktop = Desktop(backend="uia")
    for win in desktop.windows():
        try:
            if win.element_info.class_name not in POPUP_CLASSES:
                continue
            edits = win.descendants(control_type="Edit")
        except Exception:
            continue  # window closed or not accessible right now

        user_edit = pass_edit = None
        for edit in edits:
            name = (edit.element_info.name or "").strip().lower()
            if name in PASSWORD_NAMES or getattr(edit.element_info, "is_password", False):
                pass_edit = edit
            elif name in USERNAME_NAMES:
                user_edit = edit

        # Fallback: dialog with exactly two fields -> first is user, second is password
        if pass_edit is None and len(edits) == 2:
            user_edit, pass_edit = edits

        if pass_edit is not None:
            return user_edit, pass_edit, win
    return None


def wait_for_login_fields(timeout: float):
    end = time.time() + timeout
    while time.time() < end:
        found = find_login_fields()
        if found:
            return found
        time.sleep(0.5)
    raise PwaTimeoutError(f"Login popup did not appear within {timeout} s")


def fill(edit, text: str) -> None:
    edit.set_focus()
    edit.click_input()
    edit.type_keys("^a{BACKSPACE}", set_foreground=True)  # clear existing text
    edit.type_keys(escape_keys(text), with_spaces=True, pause=0.02)


def submit(win, pass_edit) -> None:
    """Click the sign-in button if there is one, otherwise press Enter."""
    for title in ("Sign in", "Log ind", "OK"):
        try:
            btn = win.child_window(title=title, control_type="Button")
            if btn.exists(timeout=0.5):
                btn.click_input()
                return
        except Exception:
            pass
    pass_edit.type_keys("{ENTER}")


# -------------------------------------------------------------------- main ---
def main() -> None:
    username = os.environ.get("SITE_USER") or input("Username: ")
    password = os.environ.get("SITE_PASS") or getpass("Password: ")

    launch_edge(URL)
    print("Edge started, waiting for the login popup...")

    user_edit, pass_edit, win = wait_for_login_fields(LOGIN_TIMEOUT)
    print(f"Login popup found in window: {win.window_text()!r}")

    if user_edit is not None:
        fill(user_edit, username)
    fill(pass_edit, password)
    submit(win, pass_edit)
    print("Credentials submitted.")


if __name__ == "__main__":
    main()
