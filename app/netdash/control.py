"""Agentless control of other devices on the LAN.

Nothing has to be installed on a target machine: everything here uses
facilities the operating system already ships with.

* **Wake-on-LAN** - a magic packet powers on a PC whose NIC and firmware
  are configured for it. The packet is a plain broadcast UDP datagram, so
  it works for any device regardless of what runs on it.
* **Remote power** - the built-in ``shutdown.exe`` stops or restarts
  another Windows machine using this computer's own credentials, and
  PowerShell's built-in WMI client does the same with another account's
  credentials.
* **Remote message** - the built-in ``msg.exe`` shows a message box in
  another Windows session.

Windows only: there is no cross-platform, agentless equivalent of remote
power control or messaging. iOS and Android expose nothing usable from
the LAN either - their push channels run over the internet and belong to
the platform vendors - so mobile devices are out of scope here.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
from typing import Any

from .sysutil import IS_WINDOWS

DEFAULT_DELAY = 60
MAX_DELAY = 3600
MAX_MESSAGE = 480
DEFAULT_MESSAGE_SECONDS = 60

# Target names reach the command line verbatim, so keep them boring.
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")

# Win32Shutdown flag bits used by the credential path.
_FLAG_SHUTDOWN = 1
_FLAG_REBOOT = 2
_FLAG_FORCE = 4

_POWERSHELL = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"),
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe",
)

# Credentials travel in the child's environment instead of on its command
# line, so they never show up in a process listing.
_PS_WMI = r"""
$ErrorActionPreference = 'Stop'
$sec = ConvertTo-SecureString -String $env:NETDASH_PASSWORD -AsPlainText -Force
$cred = New-Object System.Management.Automation.PSCredential ($env:NETDASH_USERNAME, $sec)
try {
  $r = Invoke-WmiMethod -ComputerName '__HOST__' -Credential $cred `
        -Class Win32_OperatingSystem -Name Win32Shutdown `
        -ArgumentList __FLAGS__, __TIMEOUT__ -ErrorAction Stop
} catch {
  Write-Output ('ERR:' + $_.Exception.Message)
  exit 3
}
if ($r.ReturnValue -ne 0) {
  Write-Output ('ERR:Win32Shutdown returned ' + $r.ReturnValue)
  exit 4
}
Write-Output 'OK'
"""


class ControlError(Exception):
    def __init__(self, message: str, hint: str = "", status: int = 400, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.status = status
        self.detail = detail


# --------------------------------------------------------------------- helpers
def normalize_mac(value: str) -> str:
    raw = re.sub(r"[^0-9a-fA-F]", "", value or "")
    if len(raw) != 12:
        return ""
    return ":".join(raw[i : i + 2] for i in range(0, 12, 2)).lower()


def validate_host(value: str) -> str:
    host = str(value or "").strip().strip("\\")
    if not host:
        raise ControlError("The device address is required.", "Pick a device from the scan first.")
    if not _HOST_RE.match(host):
        raise ControlError("That does not look like a valid address or host name.")
    return host


def validate_delay(value: Any, default: int = DEFAULT_DELAY) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = default
    return max(0, min(MAX_DELAY, seconds))


def _run(argv: list[str], timeout: float = 25.0) -> tuple[int, str, str]:
    """Run a command, never raising for a non-zero status."""
    kwargs: dict[str, Any] = {}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", "command not found"
    except subprocess.TimeoutExpired:
        return 124, "", "the command timed out"
    except OSError as exc:
        return 1, "", str(exc)


def _require_windows(action: str) -> None:
    if IS_WINDOWS:
        return
    raise ControlError(
        f"Remote {action} is a Windows-only feature.",
        "NetDash drives the Windows remote shutdown and message tools; "
        "there is no standard, agentless equivalent for Linux or mobile targets.",
        501,
    )


# ---------------------------------------------------------------- Wake-on-LAN
def magic_packet(mac: str) -> bytes:
    raw = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(raw) != 12:
        raise ControlError("A valid device MAC address is required.")
    return b"\xff" * 6 + bytes.fromhex(raw) * 16


def broadcasts(ip: str = "", prefix: Any = None) -> list[str]:
    """Broadcast addresses for this computer's subnet, best effort."""
    targets = ["255.255.255.255"]
    if ip and prefix is not None:
        try:
            mask = (0xFFFFFFFF << (32 - int(prefix))) & 0xFFFFFFFF
            raw = sum(int(octet) << (8 * (3 - i)) for i, octet in enumerate(ip.split(".")))
            if 0 <= mask <= 0xFFFFFFFF:
                address = f"{(raw & mask | ~mask & 0xFFFFFFFF) & 0xFFFFFFFF}"
                dotted = ".".join(str((int(address) >> (8 * (3 - i))) & 0xFF) for i in range(4))
                if dotted not in targets:
                    targets.insert(0, dotted)
        except (ValueError, TypeError, AttributeError):
            pass
    return targets


def wake(mac: str, targets: list[str] | None = None, ports: tuple[int, ...] = (9, 7)) -> dict[str, Any]:
    """Send a Wake-on-LAN magic packet for *mac*."""
    packet = magic_packet(mac)
    destinations = [t for t in (targets or broadcasts()) if t]
    if not destinations:
        raise ControlError("No broadcast address is available for this network.")

    sent: list[str] = []
    errors: list[str] = []
    for host in destinations:
        for port in ports:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    sock.settimeout(2.0)
                    sock.sendto(packet, (host, port))
                sent.append(f"{host}:{port}")
            except OSError as exc:
                errors.append(f"{host}:{port} ({exc})")
    if not sent:
        raise ControlError(
            "The magic packet could not be sent.",
            " ".join(errors[:3]) or "Check that this computer is on the same network.",
            500,
        )
    return {
        "ok": True,
        "mac": normalize_mac(mac),
        "packets": len(sent),
        "targets": sent,
        "note": (
            "Packet sent. The target only wakes if Wake-on-LAN is enabled in its "
            "BIOS/UEFI and the network card is set to wake on this packet."
        ),
    }


# ---------------------------------------------------------------- remote power
def power_argv(action: str, host: str, delay: int) -> list[str]:
    switch = "/r" if action == "restart" else "/s"
    argv = ["shutdown", "/m", f"\\\\{host}", switch, "/t", str(int(delay))]
    if delay > 0:
        argv += ["/c", "NetDash"]
    return argv


def cancel_argv(host: str) -> list[str]:
    return ["shutdown", "/m", f"\\\\{host}", "/a"]


def _local_hint(output: str) -> str:
    lowered = output.lower()
    if "access is denied" in lowered or "5" == output.strip():
        return (
            "Windows answered \"Access is denied\": this account is not an administrator "
            "on the target, or the target blocks remote shutdown. Enter the target's own "
            "administrator credentials instead."
        )
    if "network path was not found" in lowered or "not found" in lowered:
        return "The target could not be reached. Is it online, and on this network?"
    if "timed out" in lowered:
        return "The target did not answer. Its firewall probably blocks inbound SMB/RPC."
    return ""


def power(action: str, host: str, delay: int, username: str = "", password: str = "") -> dict[str, Any]:
    """Schedule a remote shutdown or restart on a Windows machine."""
    _require_windows("power control")
    if action not in ("shutdown", "restart"):
        raise ControlError("Unknown power action.")
    host = validate_host(host)
    delay = validate_delay(delay)

    if username and password:
        return _power_with_credentials(action, host, delay, username, password)

    code, out, err = _run(power_argv(action, host, delay))
    detail = (out or err).strip()
    if code == 0:
        verb = "Restart" if action == "restart" else "Shutdown"
        return {
            "ok": True,
            "action": action,
            "host": host,
            "delay": delay,
            "message": f"{verb} scheduled on {host} in {delay}s.",
        }
    if code == 124:
        raise ControlError(
            f"{host} did not answer the shutdown command.",
            "The target's firewall probably blocks inbound SMB/RPC (ports 135 and 445).",
            502,
            detail=detail,
        )
    raise ControlError(
        f"Windows refused to {action} {host}.",
        _local_hint(detail) or "No administrator session to the target is available.",
        502,
        detail=detail,
    )


def _power_with_credentials(
    action: str, host: str, delay: int, username: str, password: str
) -> dict[str, Any]:
    flags = _FLAG_FORCE | (_FLAG_REBOOT if action == "restart" else _FLAG_SHUTDOWN)
    script = (
        _PS_WMI.replace("__HOST__", host)
        .replace("__FLAGS__", str(flags))
        .replace("__TIMEOUT__", str(int(delay)))
    )
    env = dict(os.environ)
    env["NETDASH_USERNAME"] = username
    env["NETDASH_PASSWORD"] = password
    code, out, err = _run_wmi(script, env)
    detail = (out or err).strip()
    if code == 0 and "OK" in out:
        verb = "Restart" if action == "restart" else "Shutdown"
        return {
            "ok": True,
            "action": action,
            "host": host,
            "delay": delay,
            "message": f"{verb} scheduled on {host} in {delay}s.",
        }
    if code == 124:
        raise ControlError(
            f"{host} did not answer the WMI request.",
            "Enable the inbound \"Windows Management Instrumentation (WMI)\" firewall "
            "rules on the target, or leave the credentials empty to use this "
            "computer's own account.",
            502,
        )
    if code == 3:
        message = detail.split("ERR:", 1)[-1].strip()
        if "logon failure" in message.lower() or "user name or password" in message.lower():
            hint = "The supplied credentials were rejected by the target."
        elif "rpc server is unavailable" in message.lower():
            hint = ("The target blocked WMI. Enable the inbound \"Windows Management "
                     "Instrumentation (WMI)\" firewall rules on the target.")
        else:
            hint = ""
        raise ControlError("The target refused the command.", hint, 502, detail=message)
    raise ControlError(
        f"Windows refused to {action} {host}.",
        _local_hint(detail) or "",
        502,
        detail=detail,
    )


def _run_wmi(script: str, env: dict[str, str]) -> tuple[int, str, str]:
    argv = [
        _POWERSHELL if os.path.isfile(_POWERSHELL) else "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        script,
    ]
    kwargs: dict[str, Any] = {"env": env, "timeout": 40.0}
    return _run_with(**kwargs, argv=argv)  # type: ignore[misc]


def _run_with(*, argv: list[str], env: dict[str, str], timeout: float) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {"env": env}
    if IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", "command not found"
    except subprocess.TimeoutExpired:
        return 124, "", "the command timed out"
    except OSError as exc:
        return 1, "", str(exc)


def cancel_pending(host: str) -> dict[str, Any]:
    """Abort a pending shutdown on another Windows machine."""
    _require_windows("power control")
    host = validate_host(host)
    code, out, err = _run(cancel_argv(host))
    detail = (out or err).strip()
    if code == 0:
        return {"ok": True, "action": "cancel", "host": host, "message": f"Shutdown on {host} cancelled."}
    raise ControlError(
        f"No pending shutdown was cancelled on {host}.",
        _local_hint(detail) or "Either nothing is pending, or this account may not cancel it.",
        502,
        detail=detail,
    )


# -------------------------------------------------------------- remote message
def message_argv(host: str, text: str, seconds: int) -> list[str]:
    return ["msg", "*", f"/server:{host}", f"/time:{int(seconds)}", text]


def send_message(host: str, text: str, seconds: int = DEFAULT_MESSAGE_SECONDS) -> dict[str, Any]:
    """Show a message box on another Windows machine."""
    _require_windows("messaging")
    host = validate_host(host)
    clean = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    if not clean:
        raise ControlError("The message is empty.")
    if len(clean) > MAX_MESSAGE:
        clean = clean[:MAX_MESSAGE]
    seconds = max(5, min(MAX_MESSAGE, int(seconds or DEFAULT_MESSAGE_SECONDS)))

    code, out, err = _run(message_argv(host, clean, seconds))
    detail = (out or err).strip()
    if code == 0:
        return {"ok": True, "host": host, "message": f"Message sent to {host}."}
    if code == 127:
        raise ControlError(
            "msg.exe is not available on this computer.",
            "Windows editions without Remote Desktop Services cannot send messages.",
            501,
        )
    if code == 124:
        raise ControlError(
            f"{host} did not answer the message.",
            "The target must allow inbound Remote Desktop Services traffic, and it must "
            "recognise this computer's account.",
            502,
        )
    raise ControlError(
        f"{host} refused the message.",
        "Remote messaging needs the target's Remote Desktop Services running and its "
        "firewall to allow inbound RPC, plus an account it recognises. It is often "
        "disabled by default.",
        502,
        detail=detail,
    )
