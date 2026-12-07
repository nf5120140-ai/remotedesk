"""
Files and clipboard between the two computers.

- places()/list_dir(): what the viewer sees when choosing where to save a file
  or browsing the remote computer to download from it.
- FileSender: streams a file over the encrypted channel (both directions).
- ClipboardSync: copy on one computer, paste on the other (text).
"""
import os
import string
import sys
import threading
import time
from pathlib import Path

IS_WIN = sys.platform == "win32"
MAX_CLIP = 1024 * 1024          # 1 MB of text
LIST_LIMIT = 3000


# --------------------------------------------------------------------------
# Folders of the person sitting at this computer
# --------------------------------------------------------------------------
def _console_user_sid():
    """When running as SYSTEM (the service agent): the logged-on user's SID."""
    import win32security
    import win32ts
    sess = win32ts.WTSGetActiveConsoleSessionId()
    user = win32ts.WTSQuerySessionInformation(None, sess, win32ts.WTSUserName)
    domain = win32ts.WTSQuerySessionInformation(None, sess, win32ts.WTSDomainName)
    if not user:
        return None
    sid, _, _ = win32security.LookupAccountName(None, f"{domain}\\{user}" if domain else user)
    return win32security.ConvertSidToStringSid(sid)


def _shell_folders_for(sid):
    """Desktop / Documents / Downloads from the user's registry (handles OneDrive redirection)."""
    import winreg
    out = {}
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            rf"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\{sid}") as k:
            profile = os.path.expandvars(winreg.QueryValueEx(k, "ProfileImagePath")[0])
    except OSError:
        return out
    names = {"Desktop": "Desktop", "Personal": "Documents",
             "{374DE290-123F-4565-9164-39C4925E467B}": "Downloads"}
    try:
        with winreg.OpenKey(winreg.HKEY_USERS,
                            rf"{sid}\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            for value, key in names.items():
                try:
                    raw = winreg.QueryValueEx(k, value)[0]
                    out[key] = raw.replace("%USERPROFILE%", profile).replace("%userprofile%", profile)
                except OSError:
                    pass
    except OSError:
        pass
    for key in ("Desktop", "Documents", "Downloads"):
        out.setdefault(key, os.path.join(profile, key))
    out["Profile"] = profile
    return out


def _my_folders():
    home = Path.home()
    out = {"Profile": str(home)}
    for key in ("Desktop", "Documents", "Downloads"):
        out[key] = str(home / key)
    if IS_WIN:
        try:
            import ctypes
            from ctypes import wintypes
            buf = ctypes.create_unicode_buffer(260)
            for key, csidl in (("Desktop", 0x10), ("Documents", 0x05)):
                if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0:
                    out[key] = buf.value
        except Exception:
            pass
    return out


def user_folders():
    if IS_WIN and os.environ.get("USERNAME", "").upper() in ("SYSTEM",) or \
            (IS_WIN and os.environ.get("USERNAME", "").endswith("$")):
        try:
            sid = _console_user_sid()
            if sid:
                f = _shell_folders_for(sid)
                if f:
                    return f
        except Exception:
            pass
    return _my_folders()


def places():
    f = user_folders()
    items = []
    for key, label in (("Desktop", "שולחן העבודה"), ("Downloads", "הורדות"), ("Documents", "מסמכים")):
        p = f.get(key)
        if p and os.path.isdir(p):
            items.append({"name": label, "path": p})
    if IS_WIN:
        pub = os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "Desktop")
        if os.path.isdir(pub):
            items.append({"name": "שולחן עבודה משותף", "path": pub})
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if os.path.exists(root):
                items.append({"name": f"כונן {letter}:", "path": root})
    else:
        items.append({"name": "/", "path": "/"})
    return items


def list_dir(path):
    p = Path(path)
    entries = []
    with os.scandir(p) as it:
        for e in it:
            if e.name.startswith("$") or e.name in ("desktop.ini", "thumbs.db", "Thumbs.db"):
                continue
            try:
                is_dir = e.is_dir()
                st = e.stat()
                entries.append({"name": e.name, "dir": is_dir,
                                "size": 0 if is_dir else st.st_size, "mtime": int(st.st_mtime)})
            except OSError:
                continue
            if len(entries) >= LIST_LIMIT:
                break
    entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    parent = str(p.parent) if p.parent != p else None
    return {"path": str(p), "parent": parent, "entries": entries}


def default_folder():
    f = user_folders()
    return f.get("Desktop") or str(Path.home())


# --------------------------------------------------------------------------
# Sending a file over the channel
# --------------------------------------------------------------------------
def send_file(chan, path, msg_file_kind, chunk=256 * 1024, extra=None, progress=None, cancelled=lambda: False):
    """file_begin -> chunks -> file_end. Works host->viewer and viewer->host."""
    path = Path(path)
    total = path.stat().st_size
    begin = {"type": "file_begin", "name": path.name, "size": total}
    if extra:
        begin.update(extra)
    chan.send_json(**begin)
    sent = 0
    with open(path, "rb") as f:
        while not cancelled():
            data = f.read(chunk)
            if not data:
                break
            chan.send(msg_file_kind, data)
            sent += len(data)
            if progress:
                progress(sent, total)
    chan.send_json(type="file_end")


# --------------------------------------------------------------------------
# Clipboard (text) - Windows
# --------------------------------------------------------------------------
class Clipboard:
    def __init__(self):
        self.ok = False
        self.ignore_seq = None
        if IS_WIN:
            try:
                import win32clipboard  # noqa: F401
                self.ok = True
            except Exception:
                pass

    def _open(self):
        import win32clipboard
        for _ in range(10):
            try:
                win32clipboard.OpenClipboard(0)
                return True
            except Exception:
                time.sleep(0.05)
        return False

    def seq(self):
        import win32clipboard
        return win32clipboard.GetClipboardSequenceNumber()

    def get_text(self):
        import win32clipboard
        import win32con
        if not self._open():
            return None
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                return win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            return None
        finally:
            win32clipboard.CloseClipboard()

    def set_text(self, text):
        import win32clipboard
        import win32con
        if not self._open():
            return
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()
        self.ignore_seq = self.seq()      # don't send our own change back


class ClipboardSync(threading.Thread):
    """Watches this computer's clipboard; send(text) on every new copy."""

    def __init__(self, send, clip=None):
        super().__init__(daemon=True)
        self.clip = clip or Clipboard()
        self.send = send
        self.stop_flag = threading.Event()

    def stop(self):
        self.stop_flag.set()

    def receive(self, text):
        if self.clip.ok and isinstance(text, str) and len(text) <= MAX_CLIP:
            try:
                self.clip.set_text(text)
            except Exception:
                pass

    def run(self):
        if not self.clip.ok:
            return
        try:
            last = self.clip.seq()
        except Exception:
            return
        while not self.stop_flag.wait(0.5):
            try:
                s = self.clip.seq()
                if s == last:
                    continue
                last = s
                if s == self.clip.ignore_seq:
                    continue
                t = self.clip.get_text()
                if t and len(t) <= MAX_CLIP:
                    self.send(t)
            except Exception:
                pass
