"""Switch the system DNS resolver between well-known profiles."""

from __future__ import annotations

import shlex
from typing import Any

from .netinfo import NetworkInfo, mac_service_for
from .sysutil import IS_ANDROID, IS_MACOS, IS_WINDOWS, have, is_admin, run

PROFILES: dict[str, dict[str, Any]] = {
    "none": {
        "label": "Automatic",
        "hint": "Use the DNS servers handed out by your router (DHCP)",
        "servers": [],
        "private_dns": "",
    },
    "google": {
        "label": "Google",
        "hint": "8.8.8.8 - fast, no filtering",
        "servers": ["8.8.8.8", "8.8.4.4"],
        # DNS-over-TLS hostname for Android's Private DNS setting.
        "private_dns": "dns.google",
    },
    "familyshield": {
        "label": "FamilyShield",
        "hint": "OpenDNS FamilyShield - blocks adult content",
        "servers": ["208.67.222.123", "208.67.220.123"],
        "private_dns": "familyshield.opendns.com",
    },
    "adguard": {
        "label": "AdGuard",
        "hint": "AdGuard DNS - blocks ads and trackers",
        "servers": ["94.140.14.14", "94.140.15.15"],
        "private_dns": "dns.adguard-dns.com",
    },
    "cloudflare-malware": {
        "label": "Cloudflare Malware",
        "hint": "1.1.1.2 - blocks malware and phishing",
        "servers": ["1.1.1.2", "1.0.0.2"],
        "private_dns": "security.cloudflare-dns.com",
    },
    "cloudflare-family": {
        "label": "Cloudflare Family",
        "hint": "1.1.1.3 - blocks malware and adult content",
        "servers": ["1.1.1.3", "1.0.0.3"],
        "private_dns": "family.cloudflare-dns.com",
    },
}


def detect_profile(snapshot: dict[str, Any]) -> str:
    """Best guess at the configured profile from a network snapshot."""
    servers = list(snapshot.get("dns") or [])
    if snapshot.get("auto_dns") is True:
        return "none"
    return _match(servers)


def _match(servers: list[str]) -> str:
    normalized = {s.strip() for s in servers if s.strip()}
    if not normalized:
        return "none"
    for key, profile in PROFILES.items():
        if profile["servers"] and set(profile["servers"]) == normalized:
            return key
    for key, profile in PROFILES.items():
        if profile["servers"] and normalized & set(profile["servers"]):
            return key
    return "custom"


def _linux_connection(iface: str) -> str:
    r = run(["nmcli", "-t", "-f", "GENERAL.CONNECTION", "dev", "show", iface])
    if r.ok and ":" in r.out:
        return r.out.strip().split(":", 1)[1].strip()
    return ""


def _linux_apply(iface: str, servers: list[str]) -> dict[str, Any]:
    if not have("nmcli"):
        return {
            "ok": False,
            "error": "NetworkManager (nmcli) was not found.",
            "hint": "Install NetworkManager or switch DNS from your desktop settings.",
        }
    connection = _linux_connection(iface)
    if not connection:
        return {
            "ok": False,
            "error": f"Could not find the NetworkManager connection for {iface}.",
            "hint": "Make sure the interface is connected through NetworkManager.",
        }

    if servers:
        mod = run(
            ["nmcli", "con", "mod", connection, "ipv4.dns", " ".join(servers),
             "ipv4.ignore-auto-dns", "yes"],
            timeout=15,
        )
    else:
        mod = run(
            ["nmcli", "con", "mod", connection, "ipv4.dns", "",
             "ipv4.ignore-auto-dns", "no"],
            timeout=15,
        )
    if not mod.ok:
        message = (mod.err or mod.out or "nmcli failed").strip()
        return {
            "ok": False,
            "error": message.splitlines()[-1] if message else "nmcli failed",
            "hint": "This needs administrator rights. Start NetDash with sudo, "
                    "or approve the PolicyKit prompt when it appears.",
        }

    up = run(["nmcli", "con", "up", connection], timeout=30)
    if not up.ok:
        reapply = run(["nmcli", "dev", "reapply", iface], timeout=30)
        if not reapply.ok:
            message = (up.err or up.out or "could not reactivate connection").strip()
            return {"ok": False, "error": message.splitlines()[-1]}
    if have("resolvectl"):
        run(["resolvectl", "flush-caches"], timeout=8)
    return {"ok": True}


def _windows_apply(iface: str, servers: list[str]) -> dict[str, Any]:
    if not iface:
        return {"ok": False, "error": "No active network adapter was found."}
    if not servers:
        r = run(["netsh", "interface", "ipv4", "set", "dnsservers",
                 f"name={iface}", "source=dhcp"], timeout=15)
    else:
        r = run(["netsh", "interface", "ipv4", "set", "dnsservers",
                 f"name={iface}", "source=static", f"address={servers[0]}",
                 "register=primary", "validate=no"], timeout=15)
        if r.ok:
            for index, server in enumerate(servers[1:], start=2):
                r = run(["netsh", "interface", "ipv4", "add", "dnsservers",
                         f"name={iface}", f"address={server}", f"index={index}",
                         "validate=no"], timeout=15)
                if not r.ok:
                    break
    if not r.ok:
        return {
            "ok": False,
            "error": (r.err or r.out or "netsh failed").strip().splitlines()[-1],
            "hint": "Run NetDash as Administrator to change DNS settings.",
        }
    run(["ipconfig", "/flushdns"], timeout=10)
    return {"ok": True}


def _mac_apply(iface: str, servers: list[str]) -> dict[str, Any]:
    service = mac_service_for(iface) if iface else ""
    if not service:
        return {
            "ok": False,
            "error": f"Could not find the network service for {iface or 'the active interface'}.",
            "hint": "Check System Settings > Network.",
        }
    setdns = ["networksetup", "-setdnsservers", service, *(servers or ["Empty"])]
    # Admin-group users may change DNS directly; networksetup reports errors
    # on stdout and can still exit 0, so check the text too.
    r = run(setdns, timeout=15)
    if not r.ok or "error" in r.out.lower():
        # Same role as PolicyKit on Linux: macOS shows its own password prompt.
        script = shlex.join(setdns)
        escaped = script.replace("\\", "\\\\").replace('"', '\\"')
        r = run(
            ["osascript", "-e", f'do shell script "{escaped}" with administrator privileges'],
            timeout=120,
        )
        if not r.ok or "error" in r.out.lower():
            message = (r.err or r.out or "").strip()
            if "-128" in message:
                message = "The administrator prompt was cancelled."
            return {
                "ok": False,
                "error": message.splitlines()[-1] if message else "networksetup failed",
                "hint": "Changing DNS needs an administrator account. "
                        "Approve the macOS prompt, or start NetDash with sudo.",
            }
    run(["dscacheutil", "-flushcache"], timeout=8)
    if is_admin():
        run(["killall", "-HUP", "mDNSResponder"], timeout=8)
    return {"ok": True}


ANDROID_NOTE = (
    "Android does not let apps read or change the system DNS. "
    "Set it in Settings > Network & internet > Private DNS, "
    "using the hostname shown on a profile."
)


def _android_hint(profile: dict[str, Any]) -> str:
    host = profile.get("private_dns")
    if not host:
        return "Open Settings > Network & internet > Private DNS and choose Automatic."
    return (
        "Open Settings > Network & internet > Private DNS, choose "
        f"\"Private DNS provider hostname\" and enter {host}."
    )


class DnsManager:
    def __init__(self, netinfo: NetworkInfo):
        self.netinfo = netinfo

    def state(self, iface: str = "") -> dict[str, Any]:
        snap = self.netinfo.snapshot()
        iface = iface or snap.get("interface", "")
        servers = list(snap.get("dns") or [])
        if IS_ANDROID:
            return {
                "servers": [],
                "profile": "unknown",
                "profiles": PROFILES,
                "interface": iface,
                "admin": False,
                "supported": False,
                "note": ANDROID_NOTE,
            }
        active = detect_profile(snap)
        return {
            "supported": True,
            "servers": servers,
            "profile": active,
            "profiles": PROFILES,
            "interface": iface,
            "admin": is_admin(),
        }

    def apply(self, profile_key: str) -> dict[str, Any]:
        profile = PROFILES.get(profile_key)
        if not profile:
            return {"ok": False, "error": f"Unknown DNS profile: {profile_key}"}

        if IS_ANDROID:
            return {
                "ok": False,
                "error": "Android apps cannot change the system DNS.",
                "hint": _android_hint(profile),
                "profile": profile_key,
            }
        snap = self.netinfo.snapshot(force=True)
        iface = snap.get("interface", "")
        if IS_WINDOWS:
            result = _windows_apply(iface, profile["servers"])
        elif IS_MACOS:
            result = _mac_apply(iface, profile["servers"])
        else:
            result = _linux_apply(iface, profile["servers"])

        if not result.get("ok"):
            return {**result, "profile": profile_key}

        # Give the resolver a moment, then report what actually took effect.
        latest = self.netinfo.snapshot(force=True)
        result["servers"] = latest.get("dns", [])
        result["profile"] = profile_key
        result["effective"] = detect_profile(latest)
        return result
