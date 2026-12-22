"""WE (my.te.eg) account card: capture signed requests and replay them.

The self-care portal signs every API request with per-request headers
(`reqBodySign`, `reqHeaderSign`, ...) that only its own JavaScript can
produce, so NetDash does not reimplement the signing. It captures the three
signed dashboard requests from its own Chrome window (quota, balance and
the subscribed offer), then replays them verbatim.

Captured request material is stored in the same owner-only config file as
the router password. Optional saved my.te.eg credentials are only used to
fill the portal's login form in the dedicated Chrome window; the captcha
is always solved by the user.
"""

from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.request
import zlib
from typing import Any

from . import config

# The three dashboard requests, identified by a fragment of the request URL.
ENDPOINTS: dict[str, str] = {
    "quota": "/cz/cbs/bb/queryFreeUnit",
    "balance": "/cbs/ar/queryBalance",
    "offer": "/cz/v1/auth/getSubscribedOfferings",
}

_HOST = "my.te.eg"

# Set by the HTTP stack itself; the captured values would conflict.
_SKIP_HEADERS = {"content-length", "transfer-encoding", "expect"}

_TIMEOUT = 12.0
_MAX_HEADERS_BYTES = 32_000
_MAX_BODY_BYTES = 8_192

# The portal returns amounts as integers scaled by 10,000
# (5800000 -> 580.00 EGP/month, 680733 -> 68.07 EGP of credit) — confirmed
# against the portal display.
AMOUNT_SCALE = 10_000.0


class WeError(Exception):
    """A problem with the import itself (bad file, missing requests)."""


# --------------------------------------------------------------------- storage
def _load_block() -> dict[str, Any]:
    cfg = config.load()
    block = cfg.get("we")
    return block if isinstance(block, dict) else {}


def _save_block(block: dict[str, Any]) -> None:
    cfg = config.load()
    cfg["we"] = block
    config.save(cfg)


# ---------------------------------------------------------------------- import
def _normalize_request(key: str, item: Any) -> dict[str, Any]:
    fragment = ENDPOINTS[key]
    if not isinstance(item, dict):
        raise WeError(f"The capture has no {key} request.")
    url = str(item.get("url") or "")
    body = str(item.get("body") or "")
    headers = item.get("headers")
    if not url.startswith(f"https://{_HOST}/") or fragment not in url:
        raise WeError(f"The {key} request does not look like a my.te.eg call.")
    if not isinstance(headers, list) or not body:
        raise WeError(f"The {key} request is missing its headers or body.")
    if len(body.encode("utf-8")) > _MAX_BODY_BYTES:
        raise WeError(f"The {key} request body is too large.")

    normalized: list[list[str]] = []
    size = 0
    for pair in headers:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        name, value = str(pair[0]), str(pair[1])
        if name.startswith(":") or name.lower() in _SKIP_HEADERS:
            continue
        size += len(name) + len(value)
        if size > _MAX_HEADERS_BYTES:
            raise WeError(f"The {key} request has too many headers.")
        normalized.append([name, value])
    if not any(name.lower() == "cookie" for name, _ in normalized):
        raise WeError(f"The {key} request is missing its session cookie.")
    return {"url": url, "headers": normalized, "body": body}


def import_requests(requests: Any) -> dict[str, Any]:
    """Validate and store the three captured dashboard requests."""
    if not isinstance(requests, dict):
        raise WeError("No captured requests were found.")
    stored: dict[str, Any] = {}
    missing: list[str] = []
    for key in ENDPOINTS:
        if key not in requests:
            missing.append(key)
            continue
        stored[key] = _normalize_request(key, requests[key])
    if missing:
        raise WeError(
            "The capture is missing: " + ", ".join(missing) + ". "
            "Log in to my.te.eg, let the dashboard fully load, then try again."
        )
    block = _load_block()
    block["requests"] = stored
    block["imported_at"] = int(time.time())
    block["session_expired"] = False
    block["last_errors"] = []
    _save_block(block)
    return status()


# ---------------------------------------------------------------------- replay
def _replay(item: dict[str, Any]) -> dict[str, Any]:
    url = str(item["url"])
    body = str(item.get("body") or "").encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    # Assign straight into the header dict so the captured casing survives
    # (Request.add_header() would rewrite "reqBodySign" to "Reqbodysign").
    for name, value in item.get("headers") or []:
        request.headers[str(name)] = str(value)

    context = ssl.create_default_context()
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT, context=context) as response:
            raw = response.read()
            encoding = (response.headers.get("Content-Encoding") or "").lower()
    except urllib.error.HTTPError as exc:
        raise WeError(f"my.te.eg answered HTTP {exc.code}.") from exc
    except urllib.error.URLError as exc:
        raise WeError(f"Could not reach my.te.eg ({getattr(exc, 'reason', exc)}).") from exc
    except (TimeoutError, OSError) as exc:
        raise WeError("my.te.eg did not answer in time.") from exc

    if "gzip" in encoding:
        raw = zlib.decompress(raw, 16 + zlib.MAX_WBITS)
    elif "deflate" in encoding:
        raw = zlib.decompress(raw)
    elif "br" in encoding or "zstd" in encoding:
        raise WeError("my.te.eg replied in a compression this app cannot read.")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WeError("my.te.eg replied with something that is not JSON.") from exc
    if not isinstance(payload, dict):
        raise WeError("my.te.eg replied with an unexpected payload.")
    return payload


def _ret_code(payload: dict[str, Any]) -> tuple[str, str]:
    header = payload.get("header")
    header = header if isinstance(header, dict) else {}
    code = str(header.get("retCode", ""))
    message = str(header.get("errorMsg") or header.get("errorNo") or "")
    return code, message


# ----------------------------------------------------------------------- parse
def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ms(value: Any) -> int | None:
    number = _num(value)
    if number is None or number <= 0:
        return None
    return int(number)


def _parse_quota(payload: dict[str, Any]) -> dict[str, Any]:
    body = payload.get("body")
    entry: dict[str, Any] | None = None
    if isinstance(body, list):
        for candidate in body:
            if isinstance(candidate, dict) and candidate.get("freeUnitTypeId") == "C_TED_Primary_Fixed_Data":
                entry = candidate
                break
        if entry is None:
            entry = next((c for c in body if isinstance(c, dict)), None)
    elif isinstance(body, dict):
        entry = body
    if entry is None:
        raise WeError("The quota response contained no data.")

    days_left = None
    for detail in entry.get("freeUnitBeanDetailList") or []:
        if isinstance(detail, dict) and isinstance(detail.get("remainingDaysForRenewal"), (int, float)):
            days_left = int(detail["remainingDaysForRenewal"])
            break
    return {
        "offer": str(entry.get("offerName") or ""),
        "total": _num(entry.get("total")),
        "used": _num(entry.get("used")),
        "remain": _num(entry.get("remain")),
        "expire_ms": _ms(entry.get("expireTime")),
        "days_left": days_left,
    }


def _parse_balance(payload: dict[str, Any]) -> dict[str, Any]:
    body = payload.get("body")
    body = body if isinstance(body, dict) else {}
    infos = [i for i in body.get("balanceInfo") or [] if isinstance(i, dict)]
    main = next((i for i in infos if i.get("balanceType") == "C_MAIN_ACCOUNT"), infos[0] if infos else None)
    amount = _num((main or {}).get("totalAmount")) or 0.0
    credits = [c for c in body.get("creditInfo") or [] if isinstance(c, dict)]
    credit = _num((credits[0] if credits else {}).get("totalCreditAmount")) or 0.0
    return {
        "egp": round(amount / AMOUNT_SCALE, 2),
        "credit_egp": round(credit / AMOUNT_SCALE, 2),
    }


def _parse_offer(payload: dict[str, Any]) -> dict[str, Any]:
    body = payload.get("body")
    body = body if isinstance(body, dict) else {}
    offers = [o for o in body.get("offeringList") or [] if isinstance(o, dict)]
    main = next((o for o in offers if o.get("main")), None)
    if main is None:
        main = next((o for o in offers if _num(o.get("price"))), None)
    if main is None:
        raise WeError("The offer response contained no data.")
    price = _num(main.get("price")) or 0.0
    days = main.get("remainingDaysForRenewal")
    return {
        "name": str(main.get("offerEnName") or ""),
        "price_egp": round(price / AMOUNT_SCALE, 2),
        "renew_ms": _ms(main.get("renewalDate")),
        "expiry_ms": _ms(main.get("expiryDate")),
        "days_left": int(days) if isinstance(days, (int, float)) else None,
    }


_PARSERS = {
    "quota": _parse_quota,
    "balance": _parse_balance,
    "offer": _parse_offer,
}


# --------------------------------------------------------------------- refresh
def status() -> dict[str, Any]:
    """The stored state; never touches the network."""
    block = _load_block()
    stored = block.get("requests")
    last = block.get("last") if isinstance(block.get("last"), dict) else {}
    return {
        "configured": isinstance(stored, dict) and bool(stored),
        "imported_at": int(block.get("imported_at") or 0),
        "checked_at": int(last.get("checked_at") or 0),
        "session_expired": bool(block.get("session_expired")),
        "errors": list(block.get("last_errors") or []),
        "quota": last.get("quota"),
        "balance": last.get("balance"),
        "offer": last.get("offer"),
    }


def refresh() -> dict[str, Any]:
    """Replay all three stored requests and cache what comes back."""
    block = _load_block()
    stored = block.get("requests")
    if not isinstance(stored, dict) or not stored:
        raise WeError("No WE capture imported yet.")

    errors: list[str] = []
    expired = False
    sections: dict[str, Any] = {}
    for key in ENDPOINTS:
        item = stored.get(key)
        if not isinstance(item, dict):
            errors.append(f"{key}: not imported")
            continue
        try:
            payload = _replay(item)
        except WeError as exc:
            errors.append(f"{key}: {exc}")
            continue
        code, message = _ret_code(payload)
        if code == "1010":
            expired = True
            errors.append(f"{key}: session expired")
            continue
        if code != "0":
            detail = message or ("error " + (code or "?"))
            errors.append(f"{key}: {detail}")
            continue
        try:
            sections[key] = _PARSERS[key](payload)
        except WeError as exc:
            errors.append(f"{key}: {exc}")
        except Exception:
            errors.append(f"{key}: unexpected response")

    block["session_expired"] = expired
    block["last_errors"] = errors
    if sections:
        previous = block.get("last") if isinstance(block.get("last"), dict) else {}
        merged = dict(previous)
        merged.update(sections)
        merged["checked_at"] = int(time.time())
        block["last"] = merged
    _save_block(block)
    return status()


# ---------------------------------------------------------------- credentials
def _block() -> dict[str, Any]:
    block = config.load().get("we")
    return block if isinstance(block, dict) else {}


def credentials_status() -> dict[str, Any]:
    creds = _block().get("credentials")
    creds = creds if isinstance(creds, dict) else {}
    username = str(creds.get("username") or "")
    return {"saved": bool(username), "username": username or None}


def credentials_save(username: str, password: str) -> dict[str, Any]:
    username = str(username or "").strip()
    password = str(password or "")
    if not username or not password:
        raise WeError("Username and password are both required.")
    if len(username) > 128 or len(password) > 256:
        raise WeError("Credentials are too long.")
    block = _block()
    block["credentials"] = {"username": username, "password": password}
    cfg = config.load()
    cfg["we"] = block
    config.save(cfg)
    return credentials_status()


def credentials_clear() -> dict[str, Any]:
    block = _block()
    block.pop("credentials", None)
    cfg = config.load()
    cfg["we"] = block
    config.save(cfg)
    return credentials_status()


def _credentials() -> tuple[str | None, str | None]:
    creds = _block().get("credentials")
    if not isinstance(creds, dict):
        return None, None
    return creds.get("username"), creds.get("password")


def capture_now() -> dict[str, Any]:
    """Drive Chrome to (re)capture the three signed requests."""
    username, password = _credentials()
    try:
        from . import capture as _capture
        return _capture.capture(username, password)
    except Exception as exc:
        if isinstance(exc, WeError):
            raise
        raise WeError(str(exc) or "capture failed") from exc
