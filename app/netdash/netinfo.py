"""Read-only network information for Linux, macOS, Windows and Android (Termux)."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from pathlib import Path
from typing import Any

from .sysutil import IS_ANDROID, IS_MACOS, IS_WINDOWS, have, ip_cmd, run


def _clean(value: str | None) -> str:
    return (value or "").strip().strip('"').strip()


# --------------------------------------------------------------------------- #
# Linux
# --------------------------------------------------------------------------- #

def _linux_default_route() -> tuple[str, str]:
    """Return (device, gateway) for the default IPv4 route."""
    result = run(["ip", "-j", "route", "show", "default"])
    if result.ok:
        try:
            routes = json.loads(result.out or "[]")
            for route in routes:
                if route.get("dst") == "default":
                    return route.get("dev", ""), route.get("gateway", "")
        except json.JSONDecodeError:
            pass
    result = run(["ip", "route", "show", "default"])
    match = re.search(r"default via (\S+) dev (\S+)", result.out)
    if match:
        return match.group(2), match.group(1)
    return "", ""


def _linux_link(dev: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    result = run(["ip", "-j", "addr", "show", "dev", dev])
    if result.ok:
        try:
            data = json.loads(result.out or "[]")
            if data:
                link = data[0]
                info["mac"] = link.get("address", "")
                info["mtu"] = link.get("mtu")
                info["state"] = link.get("operstate", "")
                for addr in link.get("addr_info", []) or []:
                    if addr.get("family") == "inet" and not info.get("ip"):
                        info["ip"] = addr.get("local", "")
                        info["prefix"] = addr.get("prefixlen")
        except json.JSONDecodeError:
            pass
    return info


def _nmcli_split(line: str) -> list[str]:
    """Split nmcli's `-t` output, honouring backslash-escaped colons."""
    fields: list[str] = []
    buffer: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            buffer.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(buffer))
            buffer = []
        else:
            buffer.append(char)
    fields.append("".join(buffer))
    return fields


def _channel_to_mhz(channel: int) -> float | None:
    if 1 <= channel <= 14:
        return 2407 + channel * 5
    if 32 <= channel <= 177:
        return 5000 + channel * 5
    return None


def _linux_wifi(dev: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if have("nmcli"):
        r = run(["nmcli", "-t", "-f", "IN-USE,SSID,SIGNAL,RATE,CHAN,SECURITY", "dev", "wifi"])
        for line in (r.out or "").splitlines():
            parts = _nmcli_split(line)
            if len(parts) < 6 or parts[0].strip() != "*":
                continue
            out["ssid"] = parts[1].strip()
            try:
                out["signal"] = int(parts[2])
            except ValueError:
                pass
            match = re.search(r"([\d.]+)", parts[3])
            if match:
                out["link_mbps"] = float(match.group(1))
            try:
                channel = int(parts[4])
                out["channel"] = channel
                frequency = _channel_to_mhz(channel)
                if frequency:
                    out["frequency_mhz"] = frequency
            except ValueError:
                pass
            out["security"] = parts[5].strip()
            return out
    if have("iw"):
        r = run(["iw", "dev", dev, "link"])
        if r.ok and "Connected to" in r.out:
            m = re.search(r"SSID:\s*(.+)", r.out)
            if m:
                out["ssid"] = _clean(m.group(1))
            m = re.search(r"signal:\s*(-?\d+)\s*dBm", r.out)
            if m:
                out["signal_dbm"] = int(m.group(1))
            m = re.search(r"bitrate:\s*([\d.]+)\s*MBit/s", r.out)
            if m:
                out["link_mbps"] = float(m.group(1))
            m = re.search(r"freq:\s*([\d.]+)", r.out)
            if m:
                out["frequency_mhz"] = float(m.group(1))
    return out


def _linux_connection(dev: str) -> dict[str, Any]:
    out: dict[str, Any] = {"dns": []}
    if not have("nmcli"):
        return out
    r = run(["nmcli", "-t", "-f", "GENERAL.CONNECTION", "dev", "show", dev])
    if r.ok:
        out["connection"] = _clean(r.out.split(":", 1)[-1])
    if out.get("connection"):
        r = run(["nmcli", "-t", "-f", "ipv4.ignore-auto-dns", "con", "show", out["connection"]])
        if r.ok:
            out["auto_dns"] = r.out.strip().endswith(":no")
    r = run(["nmcli", "-t", "-f", "IP4.DNS,IP4.GATEWAY", "dev", "show", dev])
    for line in (r.out or "").splitlines():
        if line.startswith("IP4.DNS["):
            value = line.split(":", 1)[-1].strip()
            if value:
                out["dns"].append(value)
    return out


def _linux_counters(dev: str) -> dict[str, Any]:
    base = Path("/sys/class/net") / dev
    out: dict[str, Any] = {}
    try:
        out["rx_bytes"] = int((base / "statistics" / "rx_bytes").read_text().strip())
        out["tx_bytes"] = int((base / "statistics" / "tx_bytes").read_text().strip())
    except (OSError, ValueError):
        pass
    try:
        out["link_speed_mbps"] = int((base / "speed").read_text().strip())
    except (OSError, ValueError):
        pass
    return out


# --------------------------------------------------------------------------- #
# macOS
# --------------------------------------------------------------------------- #

def _mac_default_route() -> tuple[str, str]:
    """Return (device, gateway) for the default IPv4 route."""
    r = run(["route", "-n", "get", "default"])
    dev = gateway = ""
    for line in (r.out or "").splitlines():
        key, _, value = line.strip().partition(":")
        if key == "interface":
            dev = value.strip()
        elif key == "gateway":
            gateway = value.strip()
    if gateway and not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", gateway):
        gateway = ""  # a link-level gateway (e.g. a VPN tunnel) is not a host
    return dev, gateway


def mac_service_for(dev: str) -> str:
    """Map a BSD device (en0) to its network service name ("Wi-Fi")."""
    r = run(["networksetup", "-listnetworkserviceorder"])
    service = ""
    for line in (r.out or "").splitlines():
        head = re.match(r"^\((?:\d+|\*)\)\s+(.+)$", line.strip())
        if head:
            service = head.group(1).strip()
            continue
        port = re.search(r"Device:\s*([^)\s]+)\)", line)
        if port and port.group(1) == dev and service:
            return service
    return ""


def _mac_link(dev: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    r = run(["ifconfig", dev])
    if not r.ok:
        return info
    text = r.out
    m = re.search(r"\bmtu (\d+)", text)
    if m:
        info["mtu"] = int(m.group(1))
    m = re.search(r"^\s*ether ([0-9a-fA-F:]{17})", text, re.MULTILINE)
    if m:
        info["mac"] = m.group(1).lower()
    m = re.search(r"^\s*inet (\d{1,3}(?:\.\d{1,3}){3}) netmask (0x[0-9a-fA-F]{8})", text, re.MULTILINE)
    if m:
        info["ip"] = m.group(1)
        info["prefix"] = bin(int(m.group(2), 16)).count("1")
    m = re.search(r"^\s*status: (\S+)", text, re.MULTILINE)
    if m:
        info["state"] = "UP" if m.group(1) == "active" else m.group(1).upper()
    m = re.search(r"media:.*?\((\d+)(G?)base", text)
    if m:
        info["link_speed_mbps"] = int(m.group(1)) * (1000 if m.group(2) else 1)
    return info


_MAC_SECURITY = {
    "none": "Open",
    "wep": "WEP",
    "wpa_personal": "WPA",
    "wpa_personal_mixed": "WPA/WPA2",
    "wpa2_personal": "WPA2",
    "wpa2_wpa3_personal": "WPA2/WPA3",
    "wpa3_personal": "WPA3",
    "wpa_enterprise": "WPA Enterprise",
    "wpa_enterprise_mixed": "WPA/WPA2 Enterprise",
    "wpa2_enterprise": "WPA2 Enterprise",
    "wpa3_enterprise": "WPA3 Enterprise",
}


def _mac_ssid(value: str) -> str:
    # macOS 14.4+ redacts the SSID unless the calling app has Location access.
    value = _clean(value)
    return "" if not value or value.lower() == "<redacted>" else value


_MAC_WIFI_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MAC_WIFI_TTL = 20.0


def _mac_wifi(dev: str) -> dict[str, Any]:
    # system_profiler takes 1-4 s, far longer than every other probe, so its
    # result is kept longer than the snapshot TTL.
    cached = _MAC_WIFI_CACHE.get(dev)
    if cached and time.time() - cached[0] < _MAC_WIFI_TTL:
        return dict(cached[1])
    out = _mac_wifi_probe(dev)
    _MAC_WIFI_CACHE[dev] = (time.time(), out)
    return dict(out)


def _mac_wifi_probe(dev: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    r = run(["system_profiler", "SPAirPortDataType", "-json"], timeout=15)
    if not r.ok:
        return out
    try:
        data = json.loads(r.out or "{}")
    except json.JSONDecodeError:
        return out
    current: dict[str, Any] | None = None
    for block in data.get("SPAirPortDataType") or []:
        for iface in block.get("spairport_airport_interfaces") or []:
            if iface.get("_name") == dev:
                current = iface.get("spairport_current_network_information")
    if not current:
        return out
    ssid = _mac_ssid(current.get("_name", ""))
    if not ssid:
        r = run(["networksetup", "-getairportnetwork", dev])
        m = re.search(r"Current Wi-Fi Network:\s*(.+)", r.out or "")
        if m:
            ssid = _mac_ssid(m.group(1))
    if ssid:
        out["ssid"] = ssid
    m = re.match(r"\s*(-?\d+)\s*dBm", str(current.get("spairport_signal_noise", "")))
    if m:
        out["signal_dbm"] = int(m.group(1))
    try:
        out["link_mbps"] = float(current.get("spairport_network_rate"))
    except (TypeError, ValueError):
        pass
    m = re.match(r"\s*(\d+)\s*(?:\((\d+)GHz)?", str(current.get("spairport_network_channel", "")))
    if m:
        channel = int(m.group(1))
        out["channel"] = channel
        band = m.group(2)
        if band == "6":
            out["frequency_mhz"] = 5950 + channel * 5
        else:
            frequency = _channel_to_mhz(channel)
            if frequency:
                out["frequency_mhz"] = frequency
    mode = str(current.get("spairport_security_mode", "")).replace("spairport_security_mode_", "")
    if mode:
        out["security"] = _MAC_SECURITY.get(mode, mode.replace("_", " ").upper())
    if current.get("spairport_network_phymode"):
        out["radio_type"] = current["spairport_network_phymode"]
    return out


def mac_manual_dns(service: str) -> list[str] | None:
    """Manually configured DNS servers for a service, or None when automatic."""
    r = run(["networksetup", "-getdnsservers", service])
    if not r.ok or "aren't any" in r.out.lower():
        return None
    servers = [line.strip() for line in r.out.splitlines()
               if re.match(r"^[0-9a-fA-F:.]+$", line.strip())]
    return servers or None


def _mac_resolver_dns(dev: str) -> list[str]:
    """Nameservers of the primary resolver, preferring the one bound to dev."""
    r = run(["scutil", "--dns"])
    text = (r.out or "").split("DNS configuration (for scoped queries)")[0]
    first: list[str] = []
    for block in re.split(r"\nresolver #\d+", text)[1:]:
        if "domain   :" in block:
            continue  # per-domain resolvers (mdns, VPN split DNS)
        servers = re.findall(r"nameserver\[\d+\]\s*:\s*(\S+)", block)
        if not servers:
            continue
        if re.search(rf"if_index\s*:\s*\d+\s*\({re.escape(dev)}\)", block):
            return servers
        first = first or servers
    return first


def _mac_connection(dev: str) -> dict[str, Any]:
    out: dict[str, Any] = {"dns": []}
    service = mac_service_for(dev)
    if service:
        out["connection"] = service
        manual = mac_manual_dns(service)
        out["auto_dns"] = manual is None
        if manual:
            out["dns"] = manual
            return out
    out["dns"] = _mac_resolver_dns(dev)
    return out


def _mac_counters(dev: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    r = run(["netstat", "-ibn", "-I", dev])
    lines = (r.out or "").splitlines()
    if not lines:
        return out
    header = lines[0].split()
    for line in lines[1:]:
        parts = line.split()
        if len(parts) == len(header) and parts[2].startswith("<Link#"):
            try:
                out["rx_bytes"] = int(parts[header.index("Ibytes")])
                out["tx_bytes"] = int(parts[header.index("Obytes")])
            except (ValueError, IndexError):
                pass
            break
    return out


# --------------------------------------------------------------------------- #
# Android (Termux, no root)
# --------------------------------------------------------------------------- #
# Android uses policy routing, so the main table has no default route; Android
# 10+ hides every MAC address (ours reads as 02:00:00:00:00:00) and the
# neighbour table; apps that target newer SDKs cannot open netlink at all.

_MASKED_MAC = "02:00:00:00:00:00"
_IPV4 = r"\d{1,3}(?:\.\d{1,3}){3}"


def _is_private(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    # 100.64/10 (carrier-grade NAT) is not a LAN even though it is not public.
    return addr.is_private and addr not in ipaddress.ip_network("100.64.0.0/10")


def _android_route() -> dict[str, str]:
    """`ip route get` resolves through the policy tables: {dev, via, src}."""
    r = run([ip_cmd(), "route", "get", "1.1.1.1"])
    out: dict[str, str] = {}
    if not r.ok:
        return out
    for key in ("dev", "via", "src"):
        m = re.search(rf"\b{key} (\S+)", r.out)
        if m:
            out[key] = m.group(1)
    if not re.fullmatch(_IPV4, out.get("src", "")):
        return {}
    if out.get("via") and not re.fullmatch(_IPV4, out["via"]):
        out.pop("via")
    return out


def _android_addr(dev: str, ip: str) -> dict[str, Any]:
    info: dict[str, Any] = {}
    r = run([ip_cmd(), "addr", "show", "dev", dev])
    if not r.ok:
        return info
    m = re.search(rf"inet ({_IPV4})/(\d+)", r.out)
    if m and m.group(1) == ip:
        info["prefix"] = int(m.group(2))
    m = re.search(r"link/ether ([0-9a-fA-F:]{17})", r.out)
    if m and m.group(1).lower() != _MASKED_MAC:
        info["mac"] = m.group(1).lower()
    m = re.search(r"\bmtu (\d+)", r.out)
    if m:
        info["mtu"] = int(m.group(1))
    return info


def _udp_local_ip() -> str:
    """Our outbound IPv4 address. connect() on UDP sends no packet."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("1.1.1.1", 80))
        return sock.getsockname()[0]
    except OSError:
        return ""
    finally:
        sock.close()


_TERMUX_WIFI: tuple[float, dict[str, Any]] = (0.0, {})
_TERMUX_WIFI_TTL = 10.0
_TERMUX_WIFI_FAIL_TTL = 60.0


def _termux_wifi() -> dict[str, Any]:
    """Wi-Fi details from Termux:API (optional add-on). Cached, including failure:
    with the termux-api package but no Termux:API app the command never returns."""
    global _TERMUX_WIFI
    at, cached = _TERMUX_WIFI
    ttl = _TERMUX_WIFI_FAIL_TTL if cached.get("_failed") else _TERMUX_WIFI_TTL
    if at and time.time() - at < ttl:
        return cached
    out: dict[str, Any] = {}
    if not have("termux-wifi-connectioninfo"):
        out["_failed"] = True
    else:
        r = run(["termux-wifi-connectioninfo"], timeout=4)
        try:
            data = json.loads(r.out) if r.ok else None
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            out["_failed"] = True
        elif data.get("supplicant_state") == "COMPLETED":
            ip = str(data.get("ip") or "")
            if re.fullmatch(_IPV4, ip) and ip != "0.0.0.0":
                out["ip"] = ip
            ssid = _clean(str(data.get("ssid") or ""))
            if ssid and ssid != "<unknown ssid>":
                out["ssid"] = ssid
            rssi, speed, freq = data.get("rssi"), data.get("link_speed_mbps"), data.get("frequency_mhz")
            if isinstance(rssi, int) and -127 < rssi < 0:
                out["signal_dbm"] = rssi
            if isinstance(speed, (int, float)) and speed > 0:
                out["link_mbps"] = float(speed)
            if isinstance(freq, int) and freq > 0:
                out["frequency_mhz"] = freq
                if 2412 <= freq <= 2484:
                    out["channel"] = 14 if freq == 2484 else (freq - 2407) // 5
                elif 5160 <= freq <= 5885:
                    out["channel"] = (freq - 5000) // 5
    _TERMUX_WIFI = (time.time(), out)
    return out


def _ping_once(ip: str) -> bool:
    return run(["ping", "-c", "1", "-W", "1", ip], timeout=3).ok


def _android_info() -> dict[str, Any]:
    wifi = _termux_wifi()
    route = _android_route()
    data: dict[str, Any] = {"dns": []}
    if route:
        dev, ip = route.get("dev", ""), route["src"]
        data.update(interface=dev, ip=ip)
        data.update(_android_addr(dev, ip))
        via = route.get("via", "")
        if via and _is_private(via) and _is_private(ip):
            data["gateway"] = via
            data.setdefault("prefix", 24)
        else:
            data["gateway"] = ""  # mobile data or a VPN: no LAN to show
        if dev:
            data.update(_linux_counters(dev))
    else:
        # netlink denied: find our address without it, and only treat the
        # network as a LAN when Termux:API confirms Wi-Fi holds that address.
        ip = _udp_local_ip()
        data.update(interface="", ip=ip, gateway="")
        if ip and wifi.get("ip") == ip and _is_private(ip):
            data.update(interface="wlan0", prefix=24)
            guess = ".".join(ip.split(".")[:3] + ["1"])
            if guess != ip and _ping_once(guess):
                data["gateway"] = guess
                data["gateway_guessed"] = True
    on_wifi = bool(wifi.get("ip")) and wifi.get("ip") == data.get("ip")
    if on_wifi:
        data.update({k: v for k, v in wifi.items() if k not in ("ip", "_failed")})
        if not data.get("ssid"):
            data["connection"] = "Wi-Fi"
    return data


# --------------------------------------------------------------------------- #
# Windows
# --------------------------------------------------------------------------- #

def _windows_ipconfig() -> str:
    r = run(["ipconfig", "/all"], timeout=12)
    return r.out or ""


def _windows_adapter_blocks(text: str) -> list[tuple[str, list[str]]]:
    """Split `ipconfig /all` into (adapter title, lines) blocks."""
    blocks: list[tuple[str, list[str]]] = []
    title = ""
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if line and not line.startswith(" ") and line.endswith(":"):
            if title:
                blocks.append((title, lines))
            title = line[:-1]
            lines = []
        elif title:
            lines.append(line)
    if title:
        blocks.append((title, lines))
    return blocks


def _mask_to_prefix(mask: str) -> int | None:
    try:
        return sum(bin(int(part)).count("1") for part in mask.split("."))
    except ValueError:
        return None


def _win_value(lines: list[str], label: str) -> str:
    pattern = re.compile(rf"^\s*{re.escape(label)}[\s.]*:\s*(.+)$", re.IGNORECASE)
    for line in lines:
        match = pattern.match(line)
        if match:
            return _clean(match.group(1))
    return ""


def _windows_info() -> dict[str, Any]:
    text = _windows_ipconfig()
    info: dict[str, Any] = {"dns": [], "interface": ""}
    for title, lines in _windows_adapter_blocks(text):
        gateway = _win_value(lines, "Default Gateway")
        if not gateway:
            continue
        first_gw = gateway.split()[0]
        if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", first_gw):
            continue
        # ipconfig titles look like "Wireless LAN adapter Wi-Fi"; netsh wants
        # the connection name ("Wi-Fi") on its own.
        title_match = re.match(r"^.*?\badapter\s+(.+)$", title, re.IGNORECASE)
        info["interface"] = title_match.group(1).strip() if title_match else title
        info["adapter_title"] = title
        info["description"] = _win_value(lines, "Description")
        ipv4 = _win_value(lines, "IPv4 Address")
        info["ip"] = ipv4.split("(")[0].strip()
        info["gateway"] = first_gw
        info["mac"] = _win_value(lines, "Physical Address").replace("-", ":").lower()
        subnet = _win_value(lines, "Subnet Mask")
        info["subnet_mask"] = subnet
        info["prefix"] = _mask_to_prefix(subnet)
        # DNS servers are printed as a header followed by indented addresses.
        collecting = False
        for line in lines:
            if re.match(r"^\s*DNS Servers[\s.]*:", line, re.IGNORECASE):
                value = line.split(":", 1)[-1].strip()
                if value:
                    info["dns"].append(value)
                collecting = True
                continue
            if collecting:
                value = line.strip()
                if re.match(r"^[0-9a-fA-F:.]+$", value) and len(value) < 46:
                    info["dns"].append(value)
                else:
                    collecting = False
        break
    # Wi-Fi details.
    if have("netsh"):
        r = run(["netsh", "wlan", "show", "interfaces"], timeout=8)
        if r.ok:
            for line in r.out.splitlines():
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                key = key.strip().lower()
                value = _clean(value)
                if key == "ssid" and "bssid" not in line.lower():
                    info["ssid"] = value
                elif key == "signal":
                    match = re.search(r"(\d+)", value)
                    if match:
                        info["signal"] = int(match.group(1))
                elif key.startswith("radio type"):
                    info["radio_type"] = value
                elif key.startswith("receive rate"):
                    match = re.search(r"([\d.]+)", value)
                    if match:
                        info["link_mbps"] = float(match.group(1))
    # Per-interface counters via PowerShell (available on Win10/11).
    if info.get("interface") and have("powershell"):
        safe = info["interface"].replace("'", "''")
        cmd = (
            "$s=Get-NetAdapterStatistics -Name '" + safe + "' -ErrorAction SilentlyContinue;"
            "if($s){$o=Get-NetAdapter -Name '" + safe + "';"
            "$s|Select-Object ReceivedBytes,SentBytes|ConvertTo-Json -Compress}"
        )
        r = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd], timeout=12)
        if r.ok and r.out.strip():
            try:
                stats = json.loads(r.out)
                info["rx_bytes"] = int(stats.get("ReceivedBytes") or 0)
                info["tx_bytes"] = int(stats.get("SentBytes") or 0)
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
    return info


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #

class NetworkInfo:
    """Caches a snapshot for a couple of seconds to keep the UI snappy."""

    def __init__(self, ttl: float = 3.0):
        self.ttl = ttl
        self._at = 0.0
        self._data: dict[str, Any] = {}

    def snapshot(self, force: bool = False) -> dict[str, Any]:
        if not force and self._data and (time.time() - self._at) < self.ttl:
            return self._data
        data = self._collect()
        self._data = data
        self._at = time.time()
        return data

    def _collect(self) -> dict[str, Any]:
        if IS_WINDOWS:
            data = _windows_info()
        elif IS_ANDROID:
            data = _android_info()
        elif IS_MACOS:
            dev, gateway = _mac_default_route()
            data = {"interface": dev, "gateway": gateway}
            if dev:
                data.update(_mac_link(dev))
                data.update(_mac_wifi(dev))
                data.update(_mac_connection(dev))
                data.update(_mac_counters(dev))
        else:
            dev, gateway = _linux_default_route()
            data = {"interface": dev, "gateway": gateway}
            if dev:
                data.update(_linux_link(dev))
                data.update(_linux_wifi(dev))
                data.update(_linux_connection(dev))
                data.update(_linux_counters(dev))
        data.setdefault("dns", [])
        data["platform"] = (
            "windows" if IS_WINDOWS
            else "android" if IS_ANDROID
            else "macos" if IS_MACOS
            else "linux"
        )
        data["hostname"] = _hostname()
        return data


def _hostname() -> str:
    import socket

    if IS_ANDROID:
        r = run(["getprop", "ro.product.model"])
        if r.ok and r.out.strip():
            return r.out.strip()
    if IS_MACOS:
        # gethostname() on macOS often returns the DHCP-assigned name or an IP.
        r = run(["scutil", "--get", "ComputerName"])
        if r.ok and r.out.strip():
            return r.out.strip()
    try:
        return socket.gethostname()
    except OSError:
        return ""


def default_gateway() -> str:
    if IS_WINDOWS:
        return _windows_info().get("gateway", "")
    if IS_ANDROID:
        # A guessed gateway is fine to display and scan, but never a target
        # for the saved router password.
        info = _android_info()
        return "" if info.get("gateway_guessed") else info.get("gateway", "")
    if IS_MACOS:
        return _mac_default_route()[1]
    return _linux_default_route()[1]
