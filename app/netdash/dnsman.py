"""Switch the system DNS resolver between well-known profiles."""

from __future__ import annotations

import shlex
import time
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
    """Report the profile that matches what the resolver is really using.

    The answer comes from the resolver, never from the saved config. DHCP
    counts as ``none`` even when the router hands out addresses that look like
    a built-in profile, because nothing was pinned manually. A partial match is
    not a profile: mixed servers are ``custom``, so the UI never highlights a
    profile that is not actually applied.
    """
    servers = [str(s).strip() for s in (snapshot.get("dns") or []) if str(s).strip()]
    if not servers:
        return "none"
    if snapshot.get("auto_dns") is True:
        return "none"
    return _match(servers)


def _ipv4_servers(servers: list[str]) -> set[str]:
    # The built-in profiles are IPv4. An additional IPv6 resolver should not
    # hide the fact that the IPv4 servers match a profile.
    return {str(s).strip() for s in servers if str(s).strip() and ":" not in str(s)}


def _match(servers: list[str]) -> str:
    normalized = _ipv4_servers(servers)
    if not normalized:
        return "custom"
    for key, profile in PROFILES.items():
        if profile["servers"] and set(profile["servers"]) == normalized:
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
        # Force a fresh resolver read: the selected card must be the DNS that
        # is in effect now, not a cached reading from before an external change.
        snap = self.netinfo.snapshot(force=True)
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
            "auto_dns": bool(snap.get("auto_dns")),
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

        # Re-applying the connection can take a moment. Give the resolver a
        # short, bounded window to show the requested servers, then report what
        # is truly in effect.
        latest = self.netinfo.snapshot(force=True)
        if profile_key != "none":
            expected = set(profile["servers"])
            for _ in range(8):
                actual = _ipv4_servers(latest.get("dns") or [])
                if actual == expected:
                    break
                time.sleep(0.25)
                latest = self.netinfo.snapshot(force=True)

            actual_servers = list(latest.get("dns") or [])
            effective = detect_profile(latest)
            if _ipv4_servers(actual_servers) != expected:
                actual_text = ", ".join(actual_servers) or "no DNS servers"
                return {
                    "ok": False,
                    "error": f"DNS did not change: the system still reports {actual_text}.",
                    "hint": "A VPN, systemd-resolved, or another connection may be overriding it.",
                    "servers": actual_servers,
                    "profile": effective,
                    "effective": effective,
                }
            result["servers"] = actual_servers
            result["profile"] = profile_key
            result["effective"] = effective
            result["auto_dns"] = bool(latest.get("auto_dns"))
            return result

        # Automatic: NetworkManager must be back on DHCP-provided servers.
        # When the platform reports that state, wait for it instead of
        # assuming the switch worked.
        for _ in range(8):
            if latest.get("auto_dns") is not False:
                break
            time.sleep(0.25)
            latest = self.netinfo.snapshot(force=True)

        actual_servers = list(latest.get("dns") or [])
        effective = detect_profile(latest)
        if latest.get("auto_dns") is False:
            return {
                "ok": False,
                "error": "DNS is still set manually: the system reports "
                         f"{', '.join(actual_servers) or 'no DNS servers'}.",
                "hint": "Another connection profile or a VPN may be pinning DNS.",
                "servers": actual_servers,
                "profile": effective,
                "effective": effective,
                "auto_dns": False,
            }
        result["servers"] = actual_servers
        result["profile"] = profile_key
        result["effective"] = effective
        result["auto_dns"] = latest.get("auto_dns") is True
        return result
