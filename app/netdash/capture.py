"""Browser-assisted capture of the my.te.eg signed dashboard requests.

TE's portal ships an anti-debug script (disabledDebug.js) that reacts when
the Chrome DevTools window is open, so we never open DevTools. On Windows
this module attaches to a dedicated Chrome profile over the DevTools
protocol and listens to the Network domain; on Linux it drives the existing
te-profile Chrome window and records its TLS traffic with tshark. The
portal's own JavaScript still signs the requests; NetDash only records them.

The Chrome profile is persistent, so a my.te.eg login survives between
captures as long as the portal session is still valid. When the session
expires the saved credentials are filled into the login form, Service Type
is set to Internet, and Login is clicked automatically; the user only has
to solve the captcha.

Linux requires: google-chrome, tshark, pkexec, xdotool, wmctrl, xprop.
Windows needs Google Chrome (or Edge as a fallback) and nothing else.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import we
from .sysutil import IS_WINDOWS

PROFILE_DIR = "/tmp/opencode/te-profile"
KEYLOG = "/tmp/opencode/te-keys.log"
CAPTURE_FILE = "/tmp/opencode/te-autocapture.pcapng"
FRAGMENTS = we.ENDPOINTS  # quota/balance/offer -> URI fragment
_WE_PORTAL = "https://my.te.eg/echannel/"
_WE_ORIGIN = "https://my.te.eg/"
_WINDOWS_TIMEOUT = 90.0
_CAPTURE_LOCK = threading.Lock()
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class CaptureError(Exception):
    pass


def _has(cmd: str) -> bool:
    return subprocess.run(["which", cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def _chrome_running() -> bool:
    return subprocess.run(
        ["pgrep", "-f", f"user-data-dir={PROFILE_DIR}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def _launch_chrome() -> None:
    if _chrome_running():
        return
    env = dict(os.environ)
    env["SSLKEYLOGFILE"] = KEYLOG
    try:
        subprocess.Popen(
            [
                "google-chrome",
                f"--user-data-dir={PROFILE_DIR}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-quic",
                "https://my.te.eg/echannel/",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise CaptureError("google-chrome is not installed.") from exc
    for _ in range(30):
        time.sleep(1)
        if _chrome_running():
            return
    raise CaptureError("Chrome did not start in time.")


def _chrome_window_id() -> str | None:
    """Find the te-profile Chrome window id (X11)."""
    try:
        out = subprocess.run(
            ["wmctrl", "-l"], capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:
        return None
    # match by checking _NET_WM_PID of each window
    for line in out.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 1:
            continue
        wid = parts[0]
        try:
            pid_out = subprocess.run(
                ["xprop", "-id", wid, "_NET_WM_PID"],
                capture_output=True, text=True, timeout=3,
            ).stdout
        except Exception:
            continue
        pid = pid_out.split()[-1] if pid_out.split() else ""
        # check if that pid is the te-profile chrome
        try:
            cmdline = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\x00", b" ").decode("latin1")
        except OSError:
            continue
        if f"user-data-dir={PROFILE_DIR}" in cmdline:
            return wid
    return None


def _autofill(username: str | None, password: str | None) -> None:
    """Best-effort keyboard auto-fill of credentials into the login form."""
    if not username or not password:
        return
    wid = _chrome_window_id()
    if not wid:
        return
    try:
        subprocess.run(["xdotool", "windowactivate", "--sync", wid], timeout=5)
        time.sleep(1)
        # Tab into the form (best-effort) and type.
        subprocess.run(["xdotool", "key", "--window", wid, "Tab"], timeout=3)
        time.sleep(0.3)
        subprocess.run(["xdotool", "type", "--window", wid, "--delay", "30", username], timeout=10)
        time.sleep(0.3)
        subprocess.run(["xdotool", "key", "--window", wid, "Tab"], timeout=3)
        time.sleep(0.3)
        subprocess.run(["xdotool", "type", "--window", wid, "--delay", "30", password], timeout=10)
    except Exception:
        pass  # auto-fill is best-effort


def _start_capture() -> subprocess.Popen | None:
    if not _has("tshark") or not _has("pkexec"):
        raise CaptureError("tshark/pkexec not available.")
    try:
        os.remove(CAPTURE_FILE)
    except OSError:
        pass
    # pkexec tshark writing to stdout -> file (user shell opens the file)
    proc = subprocess.Popen(
        ["pkexec", "tshark", "-i", "any", "-f", "tcp port 443", "-w", "-", "-q"],
        stdout=open(CAPTURE_FILE, "wb"),
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    # give it a moment to start
    time.sleep(3)
    if proc.poll() is not None:
        raise CaptureError("tshark failed to start (pkexec auth?).")
    return proc


def _stop_capture(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        subprocess.run(["pkexec", "pkill", "-INT", "-x", "tshark"], timeout=10)
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _extract_requests() -> dict[str, dict[str, Any]]:
    if not os.path.exists(CAPTURE_FILE) or os.path.getsize(CAPTURE_FILE) == 0:
        raise CaptureError("no capture data.")
    # find POST frames per endpoint
    out = subprocess.run(
        [
            "tshark", "-o", f"tls.keylog_file:{KEYLOG}", "-r", CAPTURE_FILE,
            "-Y", "http.request.method == POST", "-T", "fields",
            "-e", "frame.number", "-e", "http.request.uri",
        ],
        capture_output=True, text=True,
    ).stdout
    frames: dict[str, int] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        number, uri = parts
        for key, frag in FRAGMENTS.items():
            if key not in frames and frag in uri:
                frames[key] = int(number)
    if not frames:
        raise CaptureError("no my.te.eg requests captured (session/page did not load?).")

    requests: dict[str, dict[str, Any]] = {}
    for key, frame in frames.items():
        res = subprocess.run(
            [
                "tshark", "-o", f"tls.keylog_file:{KEYLOG}", "-r", CAPTURE_FILE,
                "-Y", f"frame.number=={frame}", "-T", "fields",
                "-e", "http.request.line", "-e", "http.file_data", "-e", "http.request.full_uri",
            ],
            capture_output=True, text=True,
        ).stdout
        parts = res.rstrip("\n").split("\t")
        while len(parts) < 3:
            parts.append("")
        header_field, body_hex, uri = parts[0], parts[1], parts[2]
        # split headers
        s = header_field
        for crlf in ("\\r\\n,", "\r\n,", "\\r\n,", "\\r\\n", "\r\n", "\\r", "\r"):
            s = s.replace(crlf, "\n")
        headers = []
        for line in s.split("\n"):
            line = line.strip()
            if not line or ":" not in line:
                continue
            name, value = line.split(":", 1)
            headers.append([name.strip(), value.strip()])
        body = ""
        if body_hex:
            try:
                body = bytes.fromhex("".join(c for c in body_hex if c in "0123456789abcdefABCDEF")).decode("utf-8")
            except Exception:
                body = ""
        if not headers or not body:
            raise CaptureError(f"could not parse captured {key} request.")
        requests[key] = {"url": uri, "headers": headers, "body": body}
    missing = [k for k in FRAGMENTS if k not in requests]
    if missing:
        raise CaptureError("missing captured requests: " + ", ".join(missing))
    return requests


# ----------------------------------------------------------- Windows (CDP)
class _WsClient:
    """Minimal RFC 6455 client for Chrome's local DevTools socket."""

    def __init__(self, url: str, timeout: float = 10.0):
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as exc:
            raise CaptureError(f"Could not connect to Chrome ({exc}).") from exc
        self._sock = sock
        self._buffer = bytearray()
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        try:
            sock.sendall(request.encode("ascii"))
            response = b""
            while b"\r\n\r\n" not in response:
                chunk = sock.recv(4096)
                if not chunk:
                    raise CaptureError("Chrome closed the DevTools connection.")
                response += chunk
                if len(response) > 65536:
                    raise CaptureError("Chrome sent an invalid DevTools handshake.")
        except OSError as exc:
            sock.close()
            raise CaptureError(f"Could not open Chrome DevTools ({exc}).") from exc
        status, _, rest = response.partition(b"\r\n\r\n")
        if b" 101 " not in status.split(b"\r\n", 1)[0]:
            sock.close()
            raise CaptureError("Chrome refused the DevTools connection.")
        self._buffer.extend(rest)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _read_exact(self, size: int, deadline: float) -> bytes:
        while len(self._buffer) < size:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise socket.timeout
            self._sock.settimeout(min(remaining, 0.5))
            try:
                chunk = self._sock.recv(max(4096, size - len(self._buffer)))
            except socket.timeout:
                continue
            except OSError as exc:
                raise CaptureError(f"Chrome DevTools connection failed ({exc}).") from exc
            if not chunk:
                raise CaptureError("Chrome closed the DevTools connection.")
            self._buffer.extend(chunk)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        try:
            self._sock.sendall(bytes(header) + masked)
        except OSError as exc:
            raise CaptureError(f"Chrome DevTools write failed ({exc}).") from exc

    def send_json(self, payload: dict[str, Any]) -> None:
        self._send_frame(json.dumps(payload).encode("utf-8"))

    def recv_message(self, deadline: float) -> str:
        fragments = bytearray()
        while True:
            first = self._read_exact(2, deadline)
            fin = bool(first[0] & 0x80)
            opcode = first[0] & 0x0F
            masked = bool(first[1] & 0x80)
            length = first[1] & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8, deadline))[0]
            if length > 16_000_000:
                raise CaptureError("Chrome sent an oversized DevTools message.")
            mask = self._read_exact(4, deadline) if masked else None
            payload = self._read_exact(length, deadline)
            if mask:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(payload, 0xA)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise CaptureError("Chrome closed the DevTools connection.")
            if opcode in (0x0, 0x1, 0x2):
                fragments.extend(payload)
                if fin:
                    try:
                        return fragments.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise CaptureError("Chrome sent invalid DevTools data.") from exc


class _Cdp:
    def __init__(self, ws_url: str):
        self.ws = _WsClient(ws_url)
        self._next_id = 0

    def close(self) -> None:
        self.ws.close()

    def call(self, method: str, params: dict[str, Any] | None = None) -> int:
        self._next_id += 1
        self.ws.send_json({"id": self._next_id, "method": method, "params": params or {}})
        return self._next_id

    def next_message(self, deadline: float) -> dict[str, Any] | None:
        try:
            raw = self.ws.recv_message(deadline)
        except socket.timeout:
            return None
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return message if isinstance(message, dict) else None


def _windows_profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    path = Path(base) / "NetDash" / "chrome-profile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _windows_chrome_path() -> str:
    candidates: list[str] = []
    configured = os.environ.get("CHROME_PATH")
    if configured:
        candidates.append(configured)
    for env_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        root = os.environ.get(env_name)
        if not root:
            continue
        candidates.append(os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"))
        candidates.append(os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"))
    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise CaptureError("Google Chrome was not found. Install Chrome or set CHROME_PATH.")


def _cdp_json(port: int, path: str, timeout: float = 2.0) -> Any:
    try:
        with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return None


def _read_cdp_port(profile: Path) -> int | None:
    try:
        lines = (profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()
        port = int(lines[0].strip())
    except (OSError, ValueError, IndexError):
        return None
    info = _cdp_json(port, "/json/version", 1.5)
    if isinstance(info, dict) and info.get("webSocketDebuggerUrl"):
        return port
    return None


def _launch_windows_chrome(chrome: str, profile: Path) -> None:
    args = [
        chrome,
        f"--user-data-dir={profile}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-quic",
        "--disable-background-mode",
        "--window-size=1200,860",
        _WE_PORTAL,
    ]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    detached = getattr(subprocess, "DETACHED_PROCESS", 0)
    if detached:
        kwargs["creationflags"] = detached
    try:
        subprocess.Popen(args, **kwargs)
    except OSError as exc:
        raise CaptureError(f"Could not start Chrome ({exc}).") from exc


def _stop_profile_chrome(profile: Path) -> bool:
    if not IS_WINDOWS:
        return False
    needle = str(profile).replace("'", "''")
    script = (
        f"$needle = '{needle}'.ToLowerInvariant(); "
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        "Where-Object { $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($needle) } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode == 0
    except Exception:
        return False


def _wait_for_cdp_port(profile: Path, timeout: float) -> int | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        port = _read_cdp_port(profile)
        if port:
            return port
        time.sleep(0.25)
    return None


def _ensure_windows_chrome() -> tuple[Path, int]:
    profile = _windows_profile_dir()
    port = _read_cdp_port(profile)
    if port:
        return profile, port
    chrome = _windows_chrome_path()
    try:
        (profile / "DevToolsActivePort").unlink()
    except OSError:
        pass
    _launch_windows_chrome(chrome, profile)
    port = _wait_for_cdp_port(profile, 20.0)
    if port:
        return profile, port
    # A stale Chrome window may still hold the profile without a debugging
    # port; restart just that dedicated profile.
    if _stop_profile_chrome(profile):
        time.sleep(0.8)
        try:
            (profile / "DevToolsActivePort").unlink()
        except OSError:
            pass
        _launch_windows_chrome(chrome, profile)
        port = _wait_for_cdp_port(profile, 20.0)
        if port:
            return profile, port
    raise CaptureError("Could not start Chrome with remote debugging.")


def _wait_page_target(port: int, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        targets = _cdp_json(port, "/json/list", 2.0)
        if isinstance(targets, list):
            pages = [
                target
                for target in targets
                if isinstance(target, dict)
                and target.get("type") == "page"
                and target.get("webSocketDebuggerUrl")
            ]
            if pages:
                preferred = next(
                    (page for page in pages if str(page.get("url") or "").startswith(_WE_ORIGIN)),
                    None,
                )
                return preferred or pages[0]
        time.sleep(0.25)
    raise CaptureError("Chrome did not open a browser page.")


def _endpoint_key(url: str) -> str | None:
    if not url.startswith(_WE_ORIGIN):
        return None
    for key, fragment in FRAGMENTS.items():
        if fragment in url:
            return key
    return None


def _merge_headers(record: dict[str, Any], incoming: dict[str, Any]) -> None:
    headers: dict[str, tuple[str, str]] = record["headers"]
    for name, value in incoming.items():
        if not isinstance(name, str) or value is None:
            continue
        headers[name.lower()] = (name, str(value))


def _autofill_expression(username: str, password: str) -> str:
    template = (
        "(async function(){"
        "var sleep=function(ms){return new Promise(function(r){setTimeout(r,ms);});};"
        "var u=document.querySelector('#login_loginid_input_01')"
        "||document.querySelector('input[placeholder=\"Service number\"]');"
        "var p=document.querySelector('#login_password_input_01')"
        "||document.querySelector('input[type=\"password\"]');"
        "if(!u||!p)return false;"
        "function set(el,value){"
        "var setter=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;"
        "setter.call(el,value);"
        "el.dispatchEvent(new Event('input',{bubbles:true}));"
        "el.dispatchEvent(new Event('change',{bubbles:true}));"
        "}"
        "function isInternet(text){return /internet|\u0625\u0646\u062a\u0631\u0646\u062a|\u0627\u0646\u062a\u0631\u0646\u062a/i.test(text||'');}"
        "function findSelect(){"
        "var input=document.querySelector('#login_input_type_01');"
        "return input?input.closest('.ant-select'):null;"
        "}"
        "set(u,__USER__);"
        "await sleep(500);"
        "var select=findSelect();"
        "for(var i=0;i<10&&!select;i++){await sleep(100);select=findSelect();}"
        "if(select){"
        "var selected=function(){"
        "var el=select.querySelector('.ant-select-selection-item');"
        "return el?el.textContent.trim():'';"
        "};"
        "if(!isInternet(selected())){"
        "var trigger=select.querySelector('.ant-select-selector')||select;"
        "trigger.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,cancelable:true,view:window}));"
        "trigger.click();"
        "var option=null;"
        "for(var j=0;j<15&&!option;j++){"
        "await sleep(100);"
        "var options=Array.from(document.querySelectorAll('.ant-select-item-option,[role=option]'));"
        "option=options.find(function(o){"
        "return isInternet(o.getAttribute('label')||(o.innerText||'').trim());"
        "});"
        "}"
        "if(!option)return false;"
        "option.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,cancelable:true,view:window}));"
        "option.click();"
        "for(var j=0;j<10&&!isInternet(selected());j++){await sleep(100);}"
        "if(!isInternet(selected()))return false;"
        "}"
        "}"
        "await sleep(500);"
        "set(p,__PASS__);"
        "await sleep(500);"
        "var button=document.querySelector('#login-withecare')"
        "||Array.from(document.querySelectorAll('button')).find(function(b){"
        "return /^login$/i.test((b.innerText||'').trim());"
        "});"
        "if(!button)return false;"
        "for(var k=0;k<15&&button.disabled;k++){await sleep(100);}"
        "if(button.disabled)return false;"
        "button.click();"
        "await sleep(150);"
        "return true;"
        "})()"
    )
    return (
        template.replace("__USER__", json.dumps(username))
        .replace("__PASS__", json.dumps(password))
    )


def _capture_windows(username: str | None, password: str | None) -> dict[str, Any]:
    _profile, port = _ensure_windows_chrome()
    target = _wait_page_target(port)
    ws_url = str(target.get("webSocketDebuggerUrl") or "")
    if not ws_url:
        raise CaptureError("Chrome did not expose a DevTools page.")
    cdp = _Cdp(ws_url)
    try:
        cdp.call("Network.enable", {"maxPostDataSize": 200_000})
        cdp.call("Page.enable")
        cdp.call("Page.navigate", {"url": _WE_PORTAL})

        requests: dict[str, dict[str, Any]] = {}
        by_request: dict[str, dict[str, Any]] = {}
        extra_headers: dict[str, dict[str, Any]] = {}
        post_rpcs: dict[int, str] = {}

        def process(message: dict[str, Any]) -> None:
            if "id" in message:
                rpc_id = message.get("id")
                request_id = post_rpcs.pop(int(rpc_id), None) if isinstance(rpc_id, int) else None
                if request_id:
                    record = by_request.get(request_id)
                    result = message.get("result")
                    if record is not None and isinstance(result, dict):
                        post_data = result.get("postData")
                        if isinstance(post_data, str):
                            record["body"] = post_data
                return
            method = message.get("method")
            params = message.get("params")
            params = params if isinstance(params, dict) else {}
            if method == "Network.requestWillBeSent":
                request = params.get("request")
                request = request if isinstance(request, dict) else {}
                if str(request.get("method") or "").upper() != "POST":
                    return
                url = str(request.get("url") or "")
                key = _endpoint_key(url)
                if key is None:
                    return
                request_id = str(params.get("requestId") or "")
                record = requests.get(key)
                if record is None:
                    record = {
                        "url": url,
                        "headers": {},
                        "body": str(request.get("postData") or ""),
                        "extra": False,
                    }
                    requests[key] = record
                    if request_id:
                        by_request[request_id] = record
                if request_id and request_id in extra_headers:
                    _merge_headers(record, extra_headers[request_id])
                    record["extra"] = True
                raw_headers = request.get("headers")
                if isinstance(raw_headers, dict):
                    _merge_headers(record, raw_headers)
                if not record["body"] and request_id:
                    rpc_id = cdp.call("Network.getRequestPostData", {"requestId": request_id})
                    post_rpcs[rpc_id] = request_id
            elif method == "Network.requestWillBeSentExtraInfo":
                request_id = str(params.get("requestId") or "")
                if not request_id:
                    return
                raw_headers = params.get("headers")
                if not isinstance(raw_headers, dict):
                    return
                stored = extra_headers.setdefault(request_id, {})
                stored.update(raw_headers)
                record = by_request.get(request_id)
                if record is not None:
                    _merge_headers(record, raw_headers)
                    record["extra"] = True

        def evaluate(expression: str) -> Any:
            rpc_id = cdp.call(
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True, "awaitPromise": True},
            )
            local_deadline = time.time() + 8.0
            while time.time() < local_deadline:
                message = cdp.next_message(local_deadline)
                if message is None:
                    return None
                if message.get("id") == rpc_id:
                    result = message.get("result")
                    result = result if isinstance(result, dict) else {}
                    remote = result.get("result")
                    remote = remote if isinstance(remote, dict) else {}
                    return remote.get("value")
                process(message)
            return None

        def complete() -> bool:
            if len(requests) < len(FRAGMENTS):
                return False
            for record in requests.values():
                if not record.get("extra") or not record.get("body"):
                    return False
                if "cookie" not in record["headers"]:
                    return False
            return True

        started = time.time()
        deadline = started + _WINDOWS_TIMEOUT
        last_fill_attempt = 0.0
        filled = False
        while time.time() < deadline:
            now = time.time()
            if username and password and not filled and now - started >= 3.0 and now - last_fill_attempt >= 2.0:
                last_fill_attempt = now
                try:
                    filled = bool(evaluate(_autofill_expression(username, password)))
                except CaptureError:
                    raise
                except Exception:
                    filled = False
            message = cdp.next_message(min(deadline, now + 0.3))
            if message is not None:
                process(message)
            if complete():
                break

        missing = [key for key in FRAGMENTS if key not in requests]
        if missing:
            raise CaptureError(
                "No my.te.eg dashboard requests were captured. Log in and solve the "
                "captcha in the Chrome window, let the dashboard load, then retry."
            )
        captured: dict[str, dict[str, Any]] = {}
        for key in FRAGMENTS:
            record = requests[key]
            if not record.get("body"):
                raise CaptureError(f"Could not capture the {key} request body.")
            headers = [[name, value] for name, value in record["headers"].values()]
            if not any(name.lower() == "cookie" for name, _ in headers):
                raise CaptureError(f"The captured {key} request has no session cookie.")
            captured[key] = {"url": record["url"], "headers": headers, "body": record["body"]}
        we.import_requests(captured)
        return we.refresh()
    finally:
        cdp.close()


def capture(username: str | None = None, password: str | None = None) -> dict[str, Any]:
    if not _CAPTURE_LOCK.acquire(blocking=False):
        raise CaptureError("A WE capture is already running.")
    try:
        if IS_WINDOWS:
            return _capture_windows(username, password)
        return _capture_linux(username, password)
    finally:
        _CAPTURE_LOCK.release()


def _capture_linux(username: str | None = None, password: str | None = None) -> dict[str, Any]:
    proc = None
    try:
        # Start the packet capture BEFORE launching Chrome so the initial TLS
        # handshake (and its key material) is recorded. Otherwise Chrome's first
        # connection to my.te.eg cannot be decrypted and no requests are seen.
        proc = _start_capture()
        _launch_chrome()
        wid = _chrome_window_id()
        # give the portal time to load
        time.sleep(5)
        # reload the portal so it (re)issues the dashboard requests
        if wid:
            try:
                subprocess.run(["xdotool", "windowactivate", "--sync", wid], timeout=5)
                time.sleep(1)
                subprocess.run(["xdotool", "key", "--window", wid, "ctrl+r"], timeout=5)
            except Exception:
                pass
        # best-effort auto-fill of credentials (user still solves captcha)
        _autofill(username, password)
        # wait until all three dashboard requests have been captured (or timeout)
        deadline = time.time() + 90
        while time.time() < deadline:
            time.sleep(5)
            try:
                out = subprocess.run(
                    ["tshark", "-o", f"tls.keylog_file:{KEYLOG}", "-r", CAPTURE_FILE,
                     "-Y", "http.request.method == POST", "-T", "fields", "-e", "http.request.uri"],
                    capture_output=True, text=True,
                ).stdout
            except Exception:
                out = ""
            seen = set()
            for line in out.splitlines():
                for key, frag in FRAGMENTS.items():
                    if frag in line:
                        seen.add(key)
            if len(seen) >= 3:
                break
        _stop_capture(proc)
        proc = None
        requests = _extract_requests()
        we.import_requests(requests)
        return we.refresh()
    finally:
        _stop_capture(proc)
