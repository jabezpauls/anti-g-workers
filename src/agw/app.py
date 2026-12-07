"""`agw` / `agw ui`: make sure the server is up, then open the app in its own window."""
from __future__ import annotations

import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

from agw import __version__, registry, server
from agw.gitops import GitError, repo_info

# Chromium browsers can open a page as a standalone window (no tabs or address bar).
_BROWSERS = ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "brave", "brave-browser",
             "microsoft-edge-stable", "microsoft-edge", "msedge", "chrome")
_WINDOWS_PATHS = (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                  r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe")


class AppError(Exception):
    pass


def token() -> str:
    """The secret shared by this user's launcher and server, created once and readable only by them."""
    path = registry.state_dir() / "ui-token.json"
    value = registry.read_json(path, {}).get("token")
    if not value:
        value = secrets.token_urlsafe(32)
        registry.write_private(path, {"token": value})
    return value


def _call(port: int, path: str, body: dict | None = None, timeout: float = 3.0) -> dict:
    request = urllib.request.Request(f"http://{server.HOST}:{port}{path}",
                                     data=None if body is None else json.dumps(body).encode())
    if body is not None:
        request.add_header("Content-Type", "application/json")
        request.add_header("X-AGW-Token", token())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # never via an HTTP proxy
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read())


def probe(port: int) -> str:
    """"" if nothing listens, the version if our own server does. Raises if something else holds the port."""
    nonce = secrets.token_hex(8)
    try:
        reply = _call(port, f"/api/ping?nonce={nonce}")
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return ""
        raise AppError(f"port {port} is in use by something else; try `agw ui --port 7778`") from exc
    except (OSError, ValueError) as exc:
        raise AppError(f"port {port} is in use by something else; try `agw ui --port 7778`") from exc
    if reply.get("app") != "agw" or reply.get("proof") != server.proof(token(), nonce):
        raise AppError(f"port {port} is held by a program that is not your agw; try `agw ui --port 7778`")
    return str(reply.get("version", "?"))


def stop(port: int) -> bool:
    if not probe(port):
        return False
    _call(port, "/api/shutdown", {})
    for _ in range(50):
        try:
            if not probe(port):
                return True
        except AppError:                        # a half-closed server resets instead of refusing: keep waiting
            pass
        time.sleep(0.1)
    raise AppError("the server did not stop")


def server_env(env: dict[str, str]) -> dict[str, str]:
    """The long-lived server must not keep the session ids and tokens of whichever shell started it."""
    return {k: v for k, v in env.items()
            if k == "CODEX_HOME" or not k.startswith(("CLAUDE", "CODEX_", "AI_AGENT", "AGW_ORIGIN"))}


def start(port: int) -> None:
    """Start the server in the background unless the right version already runs."""
    running = probe(port)
    if running == __version__:
        return
    if running:                                            # left over from before an update
        stop(port)
    log = registry.private_dir(registry.state_dir()) / "ui.log"
    with open(log, "ab") as out:
        subprocess.Popen([sys.executable, str(server.BIN), "ui", "--foreground", "--port", str(port)],
                         cwd=os.path.expanduser("~"), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                         env=server_env(dict(os.environ)), start_new_session=True)
    for _ in range(100):
        time.sleep(0.1)
        if probe(port):
            return
    raise AppError(f"the server did not start; see {log}")


def serve(port: int) -> None:
    """Run the server here until stopped."""
    local = os.path.expanduser("~/.local/bin")             # a desktop launcher's PATH often lacks agy and codex
    if local not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = local + os.pathsep + os.environ.get("PATH", "")
    try:
        httpd = server.make_server(token(), port)
    except OSError as exc:
        raise AppError(f"cannot listen on port {port}: {exc.strerror or exc}") from exc
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def find_browser() -> str:
    for name in _BROWSERS:
        found = shutil.which(name)
        if found:
            return found
    for candidate in _WINDOWS_PATHS:
        path = os.path.expandvars(candidate)
        if os.path.isfile(path):
            return path
    return ""


def open_window(port: int) -> str:
    """Open the app and return the URL used (it holds a single-use ticket)."""
    ticket = _call(port, "/api/ticket", {})["ticket"]
    url = f"http://{server.HOST}:{port}/#ticket={ticket}"
    browser = find_browser()
    if browser:
        subprocess.Popen([browser, f"--app={url}", "--class=agw"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    else:
        webbrowser.open(url)
    return url


def register_cwd() -> None:
    """Opening the app inside a project makes that project show up."""
    try:
        registry.register_repo(repo_info(os.getcwd()).main_root)
    except (GitError, OSError):
        pass


def install_launcher() -> pathlib.Path:
    """Add agw to the desktop's app menu (Linux)."""
    if not sys.platform.startswith("linux"):
        raise AppError("--install writes a Linux app-menu entry; on this system run `agw` from a terminal")
    data = pathlib.Path(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"))
    entry = data / "applications" / "agw.desktop"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("[Desktop Entry]\nType=Application\nName=agw\nComment=Gemini and Codex agents\n"
                     f'Exec="{server.BIN}" ui\nIcon={server.WEB / "icon.svg"}\nTerminal=false\n'
                     "Categories=Development;\n", encoding="utf-8")
    return entry
