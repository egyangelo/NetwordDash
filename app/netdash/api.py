"""Application state and the JSON API used by the browser UI."""

from __future__ import annotations

import re
import threading
import time
from typing import Any

from . import __version__, config, control, we
from .dnsman import DnsManager
from .netinfo import NetworkInfo, default_gateway
from .router import RouterError, RouterManager, Unsupported
from .scanner import DeviceScanner, device_type, type_from_name, vendor_for
from .speedtest import SpeedTest
from .sysutil import IS_WINDOWS, is_admin


def _normalize_mac(value: str) -> str:
    raw = re.sub(r"[^0-9a-fA-F]", "", value)
    if len(raw) != 12:
        return ""
    return ":".join(raw[i : i + 2] for i in range(0, 12, 2)).lower()


# A user label can refine a guess, but it should not replace a more specific
# hostname hint (for example "Gaming Console" must not turn an Xbox into a
# generic console).
_TYPE_RANK = {
    "other": 0,
    "iot": 1,
    "console": 2,
    "router": 4,
}

_DEVICE_TYPES = {
    "phone", "tablet", "computer", "laptop", "tv", "camera", "light",
    "speaker", "xbox", "playstation", "console", "printer", "iot",
    "router", "other",
}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.status = status
        self.hint = hint


class App:
    def __init__(self):
        self.cfg = config.load()
        self.netinfo = NetworkInfo()
        self.scanner = DeviceScanner(
            ping_timeout_ms=int((self.cfg.get("scan") or {}).get("ping_timeout_ms", 900))
        )
        self.dns = DnsManager(self.netinfo)
        self.router = RouterManager()
        self.speedtest = SpeedTest()
        self._scan_lock = threading.Lock()
        self._scan_error = ""
        self._last_scan = 0.0
        self._auto_router_tried = False
        self._ensure_router()

    # -- helpers -----------------------------------------------------------
    def _snapshot(self, force: bool = False) -> dict[str, Any]:
        return self.netinfo.snapshot(force=force)

    def _ensure_router(self) -> None:
        """Try the saved router credentials once, in the background."""
        if self._auto_router_tried:
            return
        self._auto_router_tried = True
        host, username, password = config.get_router_credentials()
        if not password:
            return

        def worker() -> None:
            try:
                self.router.connect(host or default_gateway(), username, password)
            except Exception:
                pass

        threading.Thread(target=worker, name="router-autologin", daemon=True).start()

    def _merge_router_devices(self, devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        adapter = self.router.adapter()
        if adapter is None or not adapter.caps.devices:
            return devices
        try:
            remote = adapter.devices()
        except Exception:
            return devices

        by_mac = {d["mac"]: d for d in devices if d.get("mac")}
        # Android scans find IPs only; the router knows their MACs.
        by_ip_no_mac = {d["ip"]: d for d in devices if not d.get("mac") and d.get("ip")}
        merged = list(devices)
        for item in remote:
            mac = item.get("mac")
            if not mac:
                continue
            existing = by_mac.get(mac)
            if not existing and item.get("ip") in by_ip_no_mac:
                existing = by_ip_no_mac.pop(item["ip"])
                existing["mac"] = mac
                existing["vendor"] = existing.get("vendor") or vendor_for(mac)
                by_mac[mac] = existing
            if existing:
                if not existing.get("name") and item.get("name"):
                    existing["name"] = item["name"]
                existing["type"] = device_type(
                    existing.get("vendor") or vendor_for(mac), mac, existing.get("name", "")
                )
                existing["source"] = "lan+router"
                existing["connection"] = item.get("connection", existing.get("connection", ""))
                existing["blocked"] = bool(item.get("blocked"))
                existing["wifi_blocked"] = bool(item.get("wifi_blocked"))
                if item.get("ssid"):
                    existing["ssid"] = item["ssid"]
            else:
                vendor = vendor_for(mac)
                name = item.get("name", "")
                merged.append(
                    {
                        "ip": item.get("ip", ""),
                        "mac": mac,
                        "name": name,
                        "vendor": vendor,
                        "type": device_type(vendor, mac, name),
                        "online": True,
                        "responded": None,
                        "state": "router",
                        "is_self": False,
                        "is_gateway": False,
                        "random_mac": False,
                        "ssid": item.get("ssid", ""),
                        "connection": item.get("connection", ""),
                        "blocked": bool(item.get("blocked")),
                        "wifi_blocked": bool(item.get("wifi_blocked")),
                        "source": "router",
                        "last_seen": int(time.time()),
                    }
                )
        return merged

    # -- API ---------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        snap = self._snapshot()
        dns_state = self.dns.state(snap.get("interface", ""))
        router_state = self.router.status()
        if router_state.get("connected") and not router_state.get("capabilities", {}).get("block"):
            # A probe can fail while the router settles (or another admin
            # session is active). Retry quietly in the background.
            self.router.reprobe_async()
        return {
            "version": __version__,
            "platform": snap.get("platform", ""),
            "hostname": snap.get("hostname", ""),
            "admin": is_admin(),
            "network": {
                "interface": snap.get("interface", ""),
                "connection": snap.get("connection", ""),
                "ssid": snap.get("ssid", ""),
                "signal": snap.get("signal"),
                "signal_dbm": snap.get("signal_dbm"),
                "security": snap.get("security", ""),
                "ip": snap.get("ip", ""),
                "prefix": snap.get("prefix"),
                "mac": snap.get("mac", ""),
                "gateway": snap.get("gateway", ""),
                "gateway_guessed": bool(snap.get("gateway_guessed")),
                "link_mbps": snap.get("link_mbps"),
                "frequency_mhz": snap.get("frequency_mhz"),
                "rx_bytes": snap.get("rx_bytes"),
                "tx_bytes": snap.get("tx_bytes"),
            },
            "dns": dns_state,
            "router": router_state,
            "scan": {
                "last_scan": int(self._last_scan),
                "scanning": self.scanner.scanning,
                "error": self._scan_error,
                "autorefresh_seconds": int((self.cfg.get("scan") or {}).get("autorefresh_seconds", 45)),
            },
        }

    def devices(self, refresh: bool = False) -> dict[str, Any]:
        snap = self._snapshot(force=refresh)
        ip = snap.get("ip", "")
        prefix = snap.get("prefix")
        gateway = snap.get("gateway", "")
        iface = snap.get("interface", "")

        cached = self.scanner.cached()
        stale = (time.time() - self._last_scan) > 20
        if (refresh or not cached) and ip:
            if not self.scanner.scanning:
                with self._scan_lock:
                    if not self.scanner.scanning:
                        try:
                            self.scanner.scan(ip, prefix, gateway, iface, snap.get("mac", ""))
                            self._scan_error = ""
                        except Exception as exc:  # keep the API alive
                            self._scan_error = str(exc)
                        self._last_scan = time.time()
            elif not cached:
                # A scan is already running; report what we have.
                pass

        devices = self._apply_labels(self._merge_router_devices(self.scanner.cached()))
        return {
            "devices": devices,
            "scanned_at": int(self._last_scan),
            "scanning": self.scanner.scanning,
            "stale": stale,
            "error": self._scan_error,
            "subnet": f"{ip}/{prefix}" if ip and prefix is not None else "",
        }

    def _apply_labels(self, devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        cfg = config.load()
        labels = cfg.get("labels") or {}
        type_overrides = cfg.get("types") or {}
        for device in devices:
            mac = str(device.get("mac") or "").lower()
            device["label"] = labels.get(mac, "") if mac else ""
            hinted = type_from_name(device["label"])
            if hinted and not device.get("is_gateway"):
                current = device.get("type") or "other"
                if _TYPE_RANK.get(hinted, 3) >= _TYPE_RANK.get(current, 3):
                    device["type"] = hinted

            # The auto-detected type is what "Auto" restores. A manual choice
            # stored under the MAC wins over both vendor and label guesses.
            device["auto_type"] = device.get("type") or "other"
            override = str(type_overrides.get(mac, "")).strip().lower() if mac else ""
            if not device.get("is_gateway") and override in _DEVICE_TYPES:
                device["type"] = override
                device["type_override"] = override
            else:
                device["type_override"] = ""
        return devices

    def _find_device(self, mac: str = "", host: str = "") -> dict[str, Any] | None:
        mac = _normalize_mac(mac)
        host = str(host or "").strip()
        for device in self._merge_router_devices(self.scanner.cached()):
            if mac and _normalize_mac(str(device.get("mac") or "")) == mac:
                return device
            if host and str(device.get("ip") or "") == host:
                return device
        return None

    def _guard_control_target(self, mac: str = "", host: str = "") -> dict[str, Any] | None:
        device = self._find_device(mac=mac, host=host)
        if device and (device.get("is_self") or device.get("is_gateway")):
            raise ApiError(
                "Refusing to control this computer or the router itself.",
                400,
                "Pick another device from the list.",
            )
        return device

    def set_device_label(self, body: dict[str, Any]) -> dict[str, Any]:
        mac = _normalize_mac(str(body.get("mac") or ""))
        if not mac:
            raise ApiError("A valid device MAC address is required.")
        label = re.sub(r"[\x00-\x1f\x7f]+", " ", str(body.get("label") or ""))
        label = re.sub(r"\s+", " ", label).strip()[:48]

        cfg = config.load()
        labels = dict(cfg.get("labels") or {})
        if label:
            labels[mac] = label
        else:
            labels.pop(mac, None)
        cfg["labels"] = labels
        config.save(cfg)
        self.cfg = cfg
        return {"ok": True, "mac": mac, "label": label}

    def set_device_type(self, body: dict[str, Any]) -> dict[str, Any]:
        mac = _normalize_mac(str(body.get("mac") or ""))
        if not mac:
            raise ApiError("A valid device MAC address is required.")
        requested = str(body.get("type") or "auto").strip().lower()
        if requested in ("", "auto"):
            requested = ""
        elif requested not in _DEVICE_TYPES:
            raise ApiError("Unknown device type.")

        cfg = config.load()
        overrides = dict(cfg.get("types") or {})
        if requested:
            overrides[mac] = requested
        else:
            overrides.pop(mac, None)
        cfg["types"] = overrides
        config.save(cfg)
        self.cfg = cfg
        return {"ok": True, "mac": mac, "type": requested, "auto": not requested}

    def scan(self) -> dict[str, Any]:
        # Force a fresh sweep from the UI button.
        self._last_scan = 0.0
        return self.devices(refresh=True)

    def start_speedtest(self) -> dict[str, Any]:
        return self.speedtest.start()

    def speedtest_status(self) -> dict[str, Any]:
        return self.speedtest.status()

    def set_dns(self, profile: str) -> dict[str, Any]:
        result = self.dns.apply(profile)
        if result.get("ok"):
            cfg = config.load()
            cfg["dns_profile"] = profile
            config.save(cfg)
            self.cfg = cfg
        return result

    # -- WE (my.te.eg) account card ---------------------------------------
    def we_status(self) -> dict[str, Any]:
        return we.status()

    def we_refresh(self) -> dict[str, Any]:
        try:
            return we.refresh()
        except we.WeError as exc:
            raise ApiError(str(exc), 400, "Click refresh on the WE card to capture fresh data.") from exc

    # -- WE credentials (optional, for browser auto-fill) -------------------
    def we_credentials_status(self) -> dict[str, Any]:
        return we.credentials_status()

    def we_credentials_save(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return we.credentials_save(body.get("username"), body.get("password"))
        except we.WeError as exc:
            raise ApiError(str(exc), 400) from exc

    def we_credentials_clear(self) -> dict[str, Any]:
        return we.credentials_clear()

    def we_capture(self) -> dict[str, Any]:
        try:
            return we.capture_now()
        except we.WeError as exc:
            raise ApiError(str(exc), 400, "Log in and solve the captcha in the Chrome window, then retry.") from exc

    def router_login(self, body: dict[str, Any]) -> dict[str, Any]:
        host = str(body.get("host") or "").strip() or default_gateway()
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        if not password:
            # "Reconnect" can reuse the password saved on this computer.
            saved_host, saved_user, saved_password = config.get_router_credentials()
            if saved_password:
                host = host or saved_host
                username = username or saved_user
                password = saved_password
        if not username or not password:
            raise ApiError("Router username and password are required.")
        try:
            info = self.router.connect(host, username, password)
        except RouterError as exc:
            raise ApiError(str(exc), 400, "Check the router address and credentials.") from exc
        remember = bool(body.get("remember", True))
        cfg = config.load()
        cfg["router"] = {
            "host": host,
            "username": username,
            "password": password if remember else "",
            "remember": remember,
        }
        config.save(cfg)
        self.cfg = cfg
        return info

    def router_selftest(self) -> dict[str, Any]:
        try:
            return self.router.selftest()
        except RouterError as exc:
            raise ApiError(str(exc), 400) from exc

    def router_diagnostics(self) -> dict[str, Any]:
        try:
            return self.router.diagnostics()
        except RouterError as exc:
            raise ApiError(str(exc), 400) from exc

    def router_logout(self) -> dict[str, Any]:
        self.router.disconnect()
        cfg = config.load()
        router = dict(cfg.get("router") or {})
        router["password"] = ""
        cfg["router"] = router
        config.save(cfg)
        self.cfg = cfg
        return {"ok": True}

    def set_device_access(self, body: dict[str, Any]) -> dict[str, Any]:
        mac = str(body.get("mac") or "").strip().lower()
        scope = str(body.get("scope") or "internet").strip().lower()
        allowed = bool(body.get("allowed"))
        if not mac:
            raise ApiError("A device MAC address is required.")

        self._guard_control_target(mac=mac)

        adapter = self.router.adapter()
        if adapter is None:
            raise ApiError(
                "Connect your router first to control device access.",
                409,
                "Open Settings and sign in to the router.",
            )
        try:
            return adapter.set_access(mac, scope, allowed)
        except Unsupported as exc:
            raise ApiError(str(exc), 501, "The router firmware does not expose this action.") from exc
        except RouterError as exc:
            raise ApiError(str(exc), 502) from exc

    # -- agentless device control ------------------------------------------
    def control_capabilities(self) -> dict[str, Any]:
        return {
            "platform": "windows" if IS_WINDOWS else "linux",
            "wake_on_lan": True,
            "remote_power": IS_WINDOWS,
            "remote_message": IS_WINDOWS,
            "note": (
                "Remote power and messaging use the Windows tools built into this computer. "
                "There is no agentless, cross-platform way to power off or message a phone, "
                "and iOS/Android cannot be powered back on remotely."
            ),
        }

    def wake_device(self, body: dict[str, Any]) -> dict[str, Any]:
        mac = control.normalize_mac(str(body.get("mac") or ""))
        device = self._find_device(mac=mac, host=str(body.get("host") or ""))
        if not mac and device:
            mac = control.normalize_mac(str(device.get("mac") or ""))
        if not mac:
            raise ApiError("A valid device MAC address is required for Wake-on-LAN.")
        self._guard_control_target(mac=mac)
        snap = self._snapshot()
        try:
            return control.wake(mac, targets=control.broadcasts(snap.get("ip", ""), snap.get("prefix")))
        except control.ControlError as exc:
            raise ApiError(exc.message, exc.status, exc.hint) from exc

    def control_power(self, body: dict[str, Any]) -> dict[str, Any]:
        action = str(body.get("action") or "shutdown").strip().lower()
        if action not in ("shutdown", "restart", "cancel"):
            raise ApiError("Action must be shutdown, restart, or cancel.")
        host = str(body.get("host") or body.get("ip") or "").strip()
        mac = control.normalize_mac(str(body.get("mac") or ""))
        device = self._guard_control_target(mac=mac, host=host)
        if not host and device:
            host = str(device.get("ip") or "")
        if not host:
            raise ApiError("A device address is required.", 400, "Scan the network first so NetDash knows the device IP.")
        try:
            if action == "cancel":
                return control.cancel_pending(host)
            delay = control.validate_delay(body.get("delay"), control.DEFAULT_DELAY)
            username = str(body.get("username") or "").strip()
            password = str(body.get("password") or "")
            if username and not password:
                raise ApiError("Enter the password for that account, or leave both blank.")
            return control.power(action, host, delay, username, password)
        except control.ControlError as exc:
            raise ApiError(exc.message, exc.status, exc.hint) from exc

    def control_message(self, body: dict[str, Any]) -> dict[str, Any]:
        host = str(body.get("host") or body.get("ip") or "").strip()
        mac = control.normalize_mac(str(body.get("mac") or ""))
        device = self._guard_control_target(mac=mac, host=host)
        if not host and device:
            host = str(device.get("ip") or "")
        if not host:
            raise ApiError("A device address is required.", 400, "Scan the network first so NetDash knows the device IP.")
        try:
            return control.send_message(
                host,
                str(body.get("message") or ""),
                int(body.get("seconds") or control.DEFAULT_MESSAGE_SECONDS),
            )
        except control.ControlError as exc:
            raise ApiError(exc.message, exc.status, exc.hint) from exc

    def settings(self) -> dict[str, Any]:
        cfg = config.load()
        router = dict(cfg.get("router") or {})
        router["password"] = ""  # never send it back to the browser
        return {
            "router": router,
            "scan": cfg.get("scan", {}),
            "dns_profile": cfg.get("dns_profile", "familyshield"),
            "config_path": str(config.config_path()),
        }

    def save_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg = config.load()
        if "scan" in body and isinstance(body["scan"], dict):
            scan = dict(cfg.get("scan") or {})
            try:
                scan["autorefresh_seconds"] = max(10, min(600, int(body["scan"].get("autorefresh_seconds", 45))))
            except (TypeError, ValueError):
                pass
            cfg["scan"] = scan
            self.scanner.ping_timeout_ms = int(scan.get("ping_timeout_ms", 900))
        if "router" in body and isinstance(body["router"], dict):
            incoming = body["router"]
            router = dict(cfg.get("router") or {})
            if "host" in incoming:
                router["host"] = str(incoming["host"] or "").strip()
            if "username" in incoming:
                router["username"] = str(incoming["username"] or "").strip()
            if incoming.get("password"):
                router["password"] = str(incoming["password"])
            router["remember"] = bool(incoming.get("remember", router.get("remember", True)))
            cfg["router"] = router
        config.save(cfg)
        self.cfg = cfg
        return {"ok": True}
