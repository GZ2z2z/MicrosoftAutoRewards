# -*- coding: utf-8 -*-
"""
API-first Microsoft Rewards client, Windows DPAPI secret storage,
CDP web-cookie bridge, and zero-browser AccountSnapshot inspector.
"""

from __future__ import annotations

import base64
import ctypes
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import requests

from app.config import (
    atomic_write_json,
    get_mobile_oauth_file,
    get_snapshot_file,
    get_web_cookies_file,
    resolve_profile_dir,
)
from app.logger import logger
from app.models import (
    AccountSnapshot,
    CardTask,
    DailySnapshot,
    EdgeBrowseStatus,
    MobileCheckInStatus,
    SearchStatus,
)

GETUSERINFO_URL = "https://rewards.bing.com/api/getuserinfo?type=1&X-Requested-With=XMLHttpRequest"

DEFAULT_EDGE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0"
)

ALLOWED_COOKIE_DOMAINS: Tuple[str, ...] = ("bing.com", "microsoft.com", "live.com")

DPAPI_MAGIC = b"MAR_DPAPI_V1:"
_FALLBACK_MAGIC = b"MAR_B64_V1:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


# ---------------------------------------------------------------------------
# Windows DPAPI encryption helpers (with non-Windows graceful fallback)
# ---------------------------------------------------------------------------

def _init_win32_dpapi():
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [
                ("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char)),
            ]

        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(DATA_BLOB),
            wintypes.LPCWSTR,
            ctypes.POINTER(DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(DATA_BLOB),
        ]
        crypt32.CryptProtectData.restype = wintypes.BOOL

        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DATA_BLOB),
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(DATA_BLOB),
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(DATA_BLOB),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL

        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        return DATA_BLOB, crypt32, kernel32
    except Exception:
        return None


_WIN32_DPAPI = _init_win32_dpapi()


def dpapi_protect(data: bytes) -> bytes:
    """Encrypt raw bytes using Windows DPAPI (CurrentUser scope), with non-Windows fallback."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("dpapi_protect expects bytes")
    raw = bytes(data)

    if _WIN32_DPAPI is None:
        return _FALLBACK_MAGIC + base64.b64encode(raw)

    DATA_BLOB, crypt32, kernel32 = _WIN32_DPAPI
    buf = ctypes.create_string_buffer(raw, len(raw)) if raw else ctypes.create_string_buffer(1)
    in_blob = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError(f"CryptProtectData failed (error={ctypes.get_last_error()})")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(data: bytes) -> bytes:
    """Decrypt bytes previously protected by dpapi_protect."""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("dpapi_unprotect expects bytes")
    raw = bytes(data)

    if raw.startswith(_FALLBACK_MAGIC):
        return base64.b64decode(raw[len(_FALLBACK_MAGIC):])

    if _WIN32_DPAPI is None:
        raise RuntimeError("Windows DPAPI is unavailable on this platform")

    DATA_BLOB, crypt32, kernel32 = _WIN32_DPAPI
    buf = ctypes.create_string_buffer(raw, len(raw)) if raw else ctypes.create_string_buffer(1)
    in_blob = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise RuntimeError(f"CryptUnprotectData failed (error={ctypes.get_last_error()})")

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _atomic_write_bytes(path: Union[str, Path], payload: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())

        last_err: Optional[Exception] = None
        for attempt in range(4):
            try:
                os.replace(tmp_path, str(target))
                tmp_path = None
                return
            except PermissionError as e:
                last_err = e
                time.sleep(0.025 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def write_encrypted_json(path: Union[str, Path], data: Any) -> None:
    """Serialize JSON and write DPAPI-protected bytes atomically to disk."""
    raw = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    protected = DPAPI_MAGIC + dpapi_protect(raw)
    _atomic_write_bytes(path, protected)


def read_encrypted_json(
    path: Union[str, Path],
    migrate: bool = True,
    default: Any = None,
) -> Any:
    """
    Read DPAPI-encrypted JSON from disk.
    Transparently reads legacy plaintext JSON and migrates it to DPAPI in-place when migrate=True.
    """
    target = Path(path)
    if not target.exists():
        return default
    try:
        raw_bytes = target.read_bytes()
        if not raw_bytes:
            return default

        if raw_bytes.startswith(DPAPI_MAGIC):
            plain = dpapi_unprotect(raw_bytes[len(DPAPI_MAGIC):])
            return json.loads(plain.decode("utf-8"))

        # Legacy plaintext JSON fallback + transparent migration
        obj = json.loads(raw_bytes.decode("utf-8"))
        if migrate:
            try:
                write_encrypted_json(target, obj)
            except Exception as e:
                logger.warn(f"迁移加密文件 {target.name} 失败: {e}", "auth")
        return obj
    except Exception as e:
        logger.warn(f"读取加密 JSON 文件 {target.name} 失败: {e}", "auth")
        return default


# ---------------------------------------------------------------------------
# HTTP session factory (curl_cffi TLS impersonation + OS IPv4 resolve + requests fallback)
# ---------------------------------------------------------------------------

_MISSING = object()
_SYSTEM_DNS_FALLBACK_LOCK = threading.Lock()
_FORCE_SYSTEM_DNS_FALLBACK = False
_CURL_CONNECT_TIMEOUT_SEC = 6


def reset_http_fallback_state() -> None:
    """Reset the process-wide curl_cffi -> system DNS circuit breaker (for tests)."""
    global _FORCE_SYSTEM_DNS_FALLBACK
    with _SYSTEM_DNS_FALLBACK_LOCK:
        _FORCE_SYSTEM_DNS_FALLBACK = False


def _is_system_dns_fallback_forced() -> bool:
    with _SYSTEM_DNS_FALLBACK_LOCK:
        return _FORCE_SYSTEM_DNS_FALLBACK


def _trip_system_dns_fallback() -> bool:
    """
    Trip the process-wide circuit breaker so subsequent HTTP requests in this process
    go directly through OS native DNS (requests.Session).
    Returns True only on the initial False -> True transition.
    """
    global _FORCE_SYSTEM_DNS_FALLBACK
    with _SYSTEM_DNS_FALLBACK_LOCK:
        if _FORCE_SYSTEM_DNS_FALLBACK:
            return False
        _FORCE_SYSTEM_DNS_FALLBACK = True
        return True

_RESILIENT_TRANSPORT_ERROR_TOKENS = (
    "curl: (28)",
    "curl: (6)",
    "curl: (7)",
    "curl: (52)",
    "curl: (56)",
    "timed out",
    "timeout",
    "could not resolve",
    "resolve",
    "failed to connect",
    "connection reset",
    "empty reply",
    "recv failure",
    "name resolution",
)

_REQUESTS_SUPPORTED_KWARGS = frozenset(
    {
        "params",
        "data",
        "json",
        "headers",
        "cookies",
        "files",
        "auth",
        "timeout",
        "allow_redirects",
        "proxies",
        "verify",
        "cert",
        "stream",
    }
)


def _build_ipv4_resolve_entry(url: str) -> Optional[str]:
    """
    Pre-resolve `url`'s hostname to an IPv4 address using the OS native DNS stack
    (socket.getaddrinfo with AF_INET) and return a libcurl CURLOPT_RESOLVE entry
    formatted as 'host:port:ipv4'.
    This bypasses curl_cffi's bundled c-ares resolver when virtual NICs (e.g. Tailscale)
    advertise unroutable IPv6 placeholder DNS servers like fec0:0:0:ffff::1.
    Returns None safely for IP literals, non-HTTP URLs, or resolution failures.
    """
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            return None
        host = parsed.hostname
        if not host:
            return None
        try:
            ipaddress.ip_address(host)
            return None
        except ValueError:
            pass

        port = parsed.port or (443 if scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            ip_str = str(sockaddr[0]).strip()
            try:
                ipaddress.IPv4Address(ip_str)
                return f"{host}:{port}:{ip_str}"
            except ValueError:
                continue
    except Exception:
        return None
    return None


def _is_resilient_transport_error(exc: BaseException) -> bool:
    """Return True when `exc` represents a curl_cffi DNS/timeout/connect transport error."""
    if isinstance(exc, (TimeoutError, ConnectionError, requests.exceptions.RequestException)):
        return True
    try:
        from curl_cffi import CurlError
        from curl_cffi.requests.errors import RequestsError

        if isinstance(exc, (CurlError, RequestsError)):
            return True
    except Exception:
        pass
    msg = str(exc or "").lower()
    return any(tok in msg for tok in _RESILIENT_TRANSPORT_ERROR_TOKENS)


def _copy_cookies(src_cookies: Any, dst_cookies: Any) -> None:
    """Copy cookies safely across curl_cffi Cookies, RequestsCookieJar, CookieJar, or dict."""
    if src_cookies is None or dst_cookies is None:
        return
    jar = getattr(src_cookies, "jar", src_cookies)
    try:
        if isinstance(jar, dict):
            for k, v in jar.items():
                try:
                    dst_cookies.set(str(k), str(v))
                except Exception:
                    pass
            return
        for item in jar:
            if hasattr(item, "name") and hasattr(item, "value"):
                set_kwargs: Dict[str, Any] = {}
                if getattr(item, "domain", None):
                    set_kwargs["domain"] = item.domain
                if getattr(item, "path", None):
                    set_kwargs["path"] = item.path
                try:
                    dst_cookies.set(item.name, item.value, **set_kwargs)
                except Exception:
                    try:
                        dst_cookies.set(item.name, item.value)
                    except Exception:
                        pass
            elif isinstance(item, str):
                try:
                    val = src_cookies.get(item)
                    if val is not None:
                        dst_cookies.set(item, val)
                except Exception:
                    pass
    except Exception:
        pass


class _ResilientHttpSession:
    """
    Lightweight proxy around a curl_cffi Session providing two-layer DNS/timeout resilience:
    1. Layer 1: Pre-resolves IPv4 via OS native socket.getaddrinfo and injects
       CurlOpt.RESOLVE=['host:port:ipv4'] (alongside CurlOpt.IPRESOLVE=1) so curl_cffi
       keeps full Chrome TLS impersonation without hitting c-ares IPv6 DNS blackholes.
    2. Layer 2: If curl_cffi still raises a DNS/timeout/connection error, lazily creates a
       standard requests.Session with identical headers/cookies (never python-requests UA),
       transparently retries ONCE via OS DNS, and syncs response cookies back.
    """

    def __init__(
        self,
        primary_session: Any,
        *,
        curl_resolve_opt: Any = None,
        fallback_factory: Any = None,
    ):
        self._primary = primary_session
        self._curl_resolve_opt = curl_resolve_opt
        self._fallback_factory = fallback_factory or requests.Session
        self._fallback: Any = None
        self._use_fallback_directly: bool = False

    @property
    def headers(self):
        return self._primary.headers

    @headers.setter
    def headers(self, value):
        self._primary.headers = value

    @property
    def cookies(self):
        return self._primary.cookies

    @cookies.setter
    def cookies(self, value):
        self._primary.cookies = value

    def __getattr__(self, name: str) -> Any:
        return getattr(self._primary, name)

    def __enter__(self) -> "_ResilientHttpSession":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _get_or_create_fallback(self) -> Any:
        if self._fallback is None:
            self._fallback = self._fallback_factory()
        merged_headers = dict(getattr(self._primary, "headers", None) or {})
        ua = merged_headers.get("User-Agent") or merged_headers.get("user-agent") or ""
        if not ua or "python-requests" in str(ua).lower():
            merged_headers["User-Agent"] = DEFAULT_EDGE_UA
        try:
            self._fallback.headers.clear()
            self._fallback.headers.update(merged_headers)
        except Exception:
            pass
        _copy_cookies(getattr(self._primary, "cookies", None), getattr(self._fallback, "cookies", None))
        return self._fallback

    def _call_primary(self, method: str, url: str, **kwargs) -> Any:
        resolve_opt = self._curl_resolve_opt
        curl_opts = getattr(self._primary, "curl_options", None)
        injected = False
        prev_resolve = _MISSING
        if resolve_opt is not None and isinstance(curl_opts, dict):
            entry = _build_ipv4_resolve_entry(url)
            if entry:
                prev_resolve = curl_opts.get(resolve_opt, _MISSING)
                curl_opts[resolve_opt] = [entry]
                injected = True
        try:
            if hasattr(self._primary, "request"):
                return self._primary.request(method, url, **kwargs)
            return getattr(self._primary, method.lower())(url, **kwargs)
        finally:
            if injected and isinstance(curl_opts, dict):
                if prev_resolve is _MISSING:
                    curl_opts.pop(resolve_opt, None)
                else:
                    curl_opts[resolve_opt] = prev_resolve

    def _execute_fallback(self, method: str, url: str, **kwargs) -> Any:
        fb = self._get_or_create_fallback()
        req_kwargs: Dict[str, Any] = {
            k: v for k, v in kwargs.items() if k in _REQUESTS_SUPPORTED_KWARGS
        }
        if "proxies" not in req_kwargs and kwargs.get("proxy"):
            proxy_val = kwargs["proxy"]
            req_kwargs["proxies"] = {"http": proxy_val, "https": proxy_val}
        if hasattr(fb, "request"):
            resp = fb.request(method, url, **req_kwargs)
        else:
            resp = getattr(fb, method.lower())(url, **req_kwargs)

        # Write response/session cookies back to primary session so callers see updated state
        _copy_cookies(getattr(fb, "cookies", None), getattr(self._primary, "cookies", None))
        _copy_cookies(getattr(resp, "cookies", None), getattr(self._primary, "cookies", None))
        return resp

    def _call_fallback(self, method: str, url: str, orig_exc: BaseException, **kwargs) -> Any:
        try:
            resp = self._execute_fallback(method, url, **kwargs)
        except Exception as fb_exc:
            try:
                parsed = urllib.parse.urlsplit(str(url or ""))
                safe_target = f"{parsed.hostname or ''}{parsed.path or ''}" or "target"
            except Exception:
                safe_target = "target"
            logger.warn(
                f"curl_cffi ({orig_exc}) 与系统 DNS 回退重试均失败 ({fb_exc}): {safe_target}",
                "network",
            )
            raise

        self._use_fallback_directly = True
        if _trip_system_dns_fallback():
            logger.info(
                "检测到虚拟网卡或 DNS 解析超时，本进程后续 HTTP 请求已自动切换为系统原生 DNS 会话。",
                "network",
            )
        return resp

    def request(self, method: str, url: str, **kwargs) -> Any:
        if self._use_fallback_directly or _is_system_dns_fallback_forced():
            return self._execute_fallback(method, url, **kwargs)
        try:
            return self._call_primary(method, url, **kwargs)
        except Exception as exc:
            if not _is_resilient_transport_error(exc):
                raise
            return self._call_fallback(method, url, exc, **kwargs)

    def get(self, url: str, **kwargs) -> Any:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> Any:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs) -> Any:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs) -> Any:
        return self.request("DELETE", url, **kwargs)

    def head(self, url: str, **kwargs) -> Any:
        return self.request("HEAD", url, **kwargs)

    def patch(self, url: str, **kwargs) -> Any:
        return self.request("PATCH", url, **kwargs)

    def options(self, url: str, **kwargs) -> Any:
        return self.request("OPTIONS", url, **kwargs)

    def close(self) -> None:
        for sess in (self._primary, self._fallback):
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass


def create_http_session(
    impersonate: str = "chrome",
    headers: Optional[Dict[str, str]] = None,
):
    """
    Create an HTTP session using curl_cffi (Chrome/Edge TLS fingerprint) wrapped in
    _ResilientHttpSession (OS IPv4 pre-resolution + fast connect timeout + sticky process-wide
    requests.Session DNS circuit breaker), falling back gracefully to requests.Session with
    realistic Edge headers (never python-requests UA).
    """
    base_headers: Dict[str, str] = {
        "User-Agent": DEFAULT_EDGE_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if headers:
        base_headers.update(headers)

    # Guard against any accidental default python-requests User-Agent
    ua = base_headers.get("User-Agent", "")
    if not ua or "python-requests" in ua.lower():
        base_headers["User-Agent"] = DEFAULT_EDGE_UA

    # Sticky process-wide circuit breaker: once curl_cffi timed out and OS DNS succeeded,
    # skip curl_cffi immediately for all subsequent sessions in this process.
    if _is_system_dns_fallback_forced():
        session = requests.Session()
        session.headers.update(base_headers)
        return session

    session = None
    is_curl_cffi = False
    curl_resolve_opt = None
    try:
        from curl_cffi import CurlOpt, requests as curl_requests

        curl_resolve_opt = getattr(CurlOpt, "RESOLVE", None)
        ipresolve_opt = getattr(CurlOpt, "IPRESOLVE", None)
        connecttimeout_opt = getattr(CurlOpt, "CONNECTTIMEOUT", None)
        init_curl_opts: Dict[Any, Any] = {}
        if ipresolve_opt is not None:
            init_curl_opts[ipresolve_opt] = 1
        if connecttimeout_opt is not None:
            init_curl_opts[connecttimeout_opt] = _CURL_CONNECT_TIMEOUT_SEC

        try:
            session = curl_requests.Session(impersonate=impersonate, curl_options=dict(init_curl_opts))
            is_curl_cffi = True
        except Exception:
            try:
                session = curl_requests.Session(impersonate="chrome", curl_options=dict(init_curl_opts))
                is_curl_cffi = True
            except Exception:
                session = curl_requests.Session(impersonate="chrome")
                is_curl_cffi = True
    except Exception:
        session = requests.Session()

    session.headers.update(base_headers)
    if is_curl_cffi:
        return _ResilientHttpSession(session, curl_resolve_opt=curl_resolve_opt)
    return session


# ---------------------------------------------------------------------------
# Web cookie bridge via CDP Network.getAllCookies (never touches Edge SQLite)
# ---------------------------------------------------------------------------

def _is_allowed_cookie_domain(domain: str) -> bool:
    d = (domain or "").strip().lower().lstrip(".")
    if not d:
        return False
    return any(d == allowed or d.endswith("." + allowed) for allowed in ALLOWED_COOKIE_DOMAINS)


def save_web_cookies_from_driver(driver, account: Dict[str, Any], stop_event=None) -> int:
    """
    Export active Rewards/Microsoft session cookies via CDP Network.getAllCookies
    and store them DPAPI-encrypted to <profile_dir>/web_cookies.bin.
    """
    if driver is None or not account or (stop_event and stop_event.is_set()):
        return 0
    try:
        cdp_res = driver.execute_cdp_cmd("Network.getAllCookies", {}) or {}
        all_cookies = cdp_res.get("cookies") or []
        now = time.time()
        kept: List[Dict[str, Any]] = []
        for c in all_cookies:
            if not isinstance(c, dict):
                continue
            name = c.get("name") or ""
            domain = c.get("domain") or ""
            if not name or not _is_allowed_cookie_domain(domain):
                continue
            expires = float(c.get("expires") or 0)
            if expires > 0 and expires < now:
                continue
            kept.append(
                {
                    "name": name,
                    "value": c.get("value") or "",
                    "domain": domain,
                    "path": c.get("path") or "/",
                    "expires": expires,
                    "httpOnly": bool(c.get("httpOnly", False)),
                    "secure": bool(c.get("secure", True)),
                    "sameSite": c.get("sameSite") or "",
                }
            )
        if not kept:
            return 0
        cookie_file = get_web_cookies_file(account)
        write_encrypted_json(cookie_file, {"saved_at": now, "cookies": kept})
        return len(kept)
    except Exception as e:
        if not (stop_event and stop_event.is_set()):
            logger.warn(f"通过 CDP 导出 Web Cookie 失败: {e}", "auth")
        return 0


def load_web_cookies(account: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Load non-expired DPAPI-encrypted web cookies for the given account."""
    if not account:
        return []
    cookie_file = get_web_cookies_file(account)
    data = read_encrypted_json(cookie_file, migrate=True, default=None)
    if not isinstance(data, dict):
        return []
    cookies = data.get("cookies") or []
    if not isinstance(cookies, list):
        return []
    now = time.time()
    valid: List[Dict[str, Any]] = []
    for c in cookies:
        if not isinstance(c, dict):
            continue
        name = c.get("name") or ""
        domain = c.get("domain") or ""
        if not name or not _is_allowed_cookie_domain(domain):
            continue
        expires = float(c.get("expires") or 0)
        if expires > 0 and expires < now:
            continue
        valid.append(c)
    return valid


# ---------------------------------------------------------------------------
# Direct Web API & In-Browser API helpers
# ---------------------------------------------------------------------------

def _is_valid_getuserinfo_payload(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    dash = data.get("dashboard")
    if isinstance(dash, dict) and ("userStatus" in dash or "dailySetPromotions" in dash or "morePromotions" in dash):
        return True
    if "userStatus" in data or "dailySetPromotions" in data or "morePromotions" in data:
        return True
    return False


def fetch_web_rewards_info(
    account: Dict[str, Any],
    timeout: float = 15.0,
    stop_event=None,
) -> Optional[Dict[str, Any]]:
    """
    Fetch https://rewards.bing.com/api/getuserinfo?type=1 directly using saved CDP cookies.
    Returns parsed dict on success, or None cleanly on 401/302/login redirect/invalid JSON.
    """
    if stop_event and stop_event.is_set():
        return None
    cookies = load_web_cookies(account)
    if not cookies:
        return None

    headers = {
        "User-Agent": DEFAULT_EDGE_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://rewards.bing.com/",
        "Origin": "https://rewards.bing.com",
        "X-Requested-With": "XMLHttpRequest",
    }
    session = create_http_session(impersonate="chrome", headers=headers)
    try:
        for c in cookies:
            try:
                session.cookies.set(
                    c["name"],
                    c.get("value", ""),
                    domain=c.get("domain") or ".bing.com",
                    path=c.get("path") or "/",
                )
            except Exception:
                pass

        resp = session.get(GETUSERINFO_URL, timeout=timeout, allow_redirects=False)
        if resp.status_code != 200:
            return None

        final_url = str(getattr(resp, "url", "") or "").lower()
        if any(tok in final_url for tok in ("login.live.com", "login.microsoftonline.com", "/signin")):
            return None

        try:
            payload = resp.json()
        except Exception:
            return None

        if not _is_valid_getuserinfo_payload(payload):
            return None
        return payload
    except Exception as e:
        logger.warn(f"直连 getuserinfo API 请求异常: {e}", "inspector")
        return None
    finally:
        try:
            session.close()
        except Exception:
            pass


def fetch_getuserinfo_in_browser(
    driver,
    timeout_sec: float = 10.0,
    stop_event=None,
) -> Optional[Dict[str, Any]]:
    """
    Run same-origin async fetch('/api/getuserinfo?type=1&X-Requested-With=XMLHttpRequest')
    inside the active Edge page (~200ms, genuine browser TLS/cookies, locale-independent).
    """
    if driver is None or (stop_event and stop_event.is_set()):
        return None
    try:
        cur_url = (getattr(driver, "current_url", "") or "").lower()
        if "rewards.bing.com" not in cur_url:
            return None
    except Exception:
        return None

    try:
        if hasattr(driver, "set_script_timeout"):
            driver.set_script_timeout(max(5.0, float(timeout_sec)))
    except Exception:
        pass

    js_timeout_ms = int(max(3000, (timeout_sec - 1.5) * 1000))
    script = """
        const done = arguments[arguments.length - 1];
        const timeoutMs = arguments[0] || 8000;
        let finished = false;
        const finish = (val) => {
            if (!finished) {
                finished = true;
                done(val);
            }
        };
        const ctrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
        const timer = setTimeout(() => {
            if (ctrl) { try { ctrl.abort(); } catch (e) {} }
            finish({ ok: false, error: 'timeout' });
        }, timeoutMs);
        fetch('/api/getuserinfo?type=1&X-Requested-With=XMLHttpRequest', {
            method: 'GET',
            credentials: 'include',
            headers: {
                'X-Requested-With': 'XMLHttpRequest',
                'Accept': 'application/json, text/plain, */*'
            },
            signal: ctrl ? ctrl.signal : undefined
        }).then(async (resp) => {
            clearTimeout(timer);
            const urlLow = String(resp.url || '').toLowerCase();
            if (!resp.ok || resp.redirected || urlLow.includes('login.live.com') || urlLow.includes('signin')) {
                finish({ ok: false, status: resp.status, redirected: !!resp.redirected });
                return;
            }
            const text = await resp.text();
            try {
                const data = JSON.parse(text);
                finish({ ok: true, status: resp.status, data: data });
            } catch (e) {
                finish({ ok: false, status: resp.status, error: 'invalid_json' });
            }
        }).catch((err) => {
            clearTimeout(timer);
            finish({ ok: false, error: String(err) });
        });
    """
    try:
        res = driver.execute_async_script(script, js_timeout_ms)
        if stop_event and stop_event.is_set():
            return None
        if isinstance(res, dict) and res.get("ok") and _is_valid_getuserinfo_payload(res.get("data")):
            return res["data"]
    except Exception as e:
        if not (stop_event and stop_event.is_set()):
            logger.warn(f"浏览器内 getuserinfo 获取失败: {e}", "inspector")
    return None


# ---------------------------------------------------------------------------
# Snapshot parsing helpers shared by ApiRewardsInspector & RewardsInspector
# ---------------------------------------------------------------------------

def _extract_dashboard(web_data: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(web_data, dict):
        return {}
    dash = web_data.get("dashboard")
    return dash if isinstance(dash, dict) else web_data


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if isinstance(val, bool):
            return int(val)
        if isinstance(val, str):
            val = val.replace(",", "").strip()
            if not val:
                return default
        return int(float(val))
    except Exception:
        return default


def parse_search_status_from_getuserinfo(web_data: Dict[str, Any]) -> Optional[SearchStatus]:
    """Extract live PC Bing search counters from getuserinfo JSON."""
    dash = _extract_dashboard(web_data)
    user_status = dash.get("userStatus") or {}
    counters = user_status.get("counters") or {}
    pc_list = counters.get("pcSearch") or []
    if not isinstance(pc_list, list) or not pc_list:
        return None

    total_cur = 0
    total_max = 0
    pts_per = 3
    for item in pc_list:
        if not isinstance(item, dict):
            continue
        p_cur = _safe_int(item.get("pointProgress"), 0)
        p_max = _safe_int(item.get("pointProgressMax"), 0)
        if p_max > 0:
            total_cur += p_cur
            total_max += p_max
            attrs = item.get("attributes") or {}
            step = _safe_int(attrs.get("point_progress_per_search"), 0)
            if step > 0:
                pts_per = step

    if total_max <= 0:
        return None

    # Infer US 5-pts/search step if max is a classic 5-point tier and not divisible by 3
    if pts_per == 3 and total_max in (50, 100, 150, 250) and total_max % 5 == 0 and total_max % 3 != 0:
        pts_per = 5

    return SearchStatus(
        current=total_cur,
        max_points=total_max,
        pts_per_search=pts_per,
        streak_current=1 if total_cur > 0 else 0,
        streak_target=1,
        source="api_getuserinfo",
    )


def _pick_today_daily_set(daily_set_promos: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(daily_set_promos, dict) or not daily_set_promos:
        return []
    now_local = datetime.now()
    now_utc = datetime.now(timezone.utc)
    candidates = [
        now_local.strftime("%m/%d/%Y"),
        f"{now_local.month}/{now_local.day}/{now_local.year}",
        now_local.strftime("%Y-%m-%d"),
        now_utc.strftime("%m/%d/%Y"),
        f"{now_utc.month}/{now_utc.day}/{now_utc.year}",
        now_utc.strftime("%Y-%m-%d"),
    ]
    for key in candidates:
        val = daily_set_promos.get(key)
        if isinstance(val, list):
            return val

    # Match by parsed calendar date against local today
    today_date = now_local.date()
    for k, val in daily_set_promos.items():
        if not isinstance(val, list):
            continue
        for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                if datetime.strptime(str(k).strip(), fmt).date() == today_date:
                    return val
            except Exception:
                continue

    if len(daily_set_promos) == 1:
        only_val = next(iter(daily_set_promos.values()))
        if isinstance(only_val, list):
            return only_val
    return []


def _promo_to_card(promo: Dict[str, Any], category: str) -> CardTask:
    attrs = promo.get("attributes") or {}
    title = str(promo.get("title") or promo.get("description") or promo.get("name") or "").strip()
    pts_max = _safe_int(promo.get("pointProgressMax"), 0)
    pts_cur = _safe_int(promo.get("pointProgress"), 0)
    completed = bool(promo.get("complete")) or (pts_max > 0 and pts_cur >= pts_max)
    locked = (
        bool(promo.get("isLocked"))
        or str(promo.get("exclusiveLockedFeatureStatus") or "").lower() == "locked"
        or str(attrs.get("is_unlocked", "")).lower() == "false"
    )
    url = str(promo.get("destinationUrl") or attrs.get("destination") or "").strip()
    if url.startswith("/"):
        url = "https://rewards.bing.com" + url
    offer_id = str(promo.get("offerId") or promo.get("name") or "").strip()
    hash_val = str(promo.get("hash") or "").strip()
    promo_type = str(promo.get("promotionType") or attrs.get("type") or "").strip()

    return CardTask(
        title=title or offer_id or category,
        points=pts_max,
        category=category,
        completed=completed,
        locked=locked,
        is_punchcard=(category == "punch_card"),
        url=url,
        offer_id=offer_id,
        hash=hash_val,
        promotion_type=promo_type,
    )


def _extract_prev_dict(prev_snapshot: Any) -> Optional[Dict[str, Any]]:
    if prev_snapshot is None:
        return None
    if isinstance(prev_snapshot, DailySnapshot):
        return prev_snapshot.to_dict()
    if isinstance(prev_snapshot, dict):
        return prev_snapshot
    return None


def _is_today_snapshot_dict(snap_dict: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(snap_dict, dict):
        return False
    ts = str(snap_dict.get("timestamp") or "").strip()
    return ts.startswith(datetime.now().strftime("%Y-%m-%d"))


_LOCALE_TO_COUNTRY: Dict[str, str] = {
    "zhcn": "cn",
    "zh-cn": "cn",
    "zh_cn": "cn",
    "zh-hans": "cn",
    "zh-hans-cn": "cn",
    "zhtw": "tw",
    "zh-tw": "tw",
    "zh_tw": "tw",
    "zh-hant-tw": "tw",
    "zhhk": "hk",
    "zh-hk": "hk",
    "zh_hk": "hk",
    "zh-hant-hk": "hk",
    "zhmo": "mo",
    "zh-mo": "mo",
    "zh_mo": "mo",
    "enus": "us",
    "en-us": "us",
    "en_us": "us",
    "engb": "gb",
    "en-gb": "gb",
    "en_gb": "gb",
    "enuk": "gb",
    "en-uk": "gb",
    "enca": "ca",
    "en-ca": "ca",
    "en_ca": "ca",
    "frca": "ca",
    "fr-ca": "ca",
    "enau": "au",
    "en-au": "au",
    "en_au": "au",
    "ensg": "sg",
    "en-sg": "sg",
    "en_sg": "sg",
    "zhsg": "sg",
    "zh-sg": "sg",
    "enin": "in",
    "en-in": "in",
    "en_in": "in",
    "jajp": "jp",
    "ja-jp": "jp",
    "ja_jp": "jp",
    "kokr": "kr",
    "ko-kr": "kr",
    "ko_kr": "kr",
    "dede": "de",
    "de-de": "de",
    "de_de": "de",
    "frfr": "fr",
    "fr-fr": "fr",
    "fr_fr": "fr",
    "eses": "es",
    "es-es": "es",
    "es_es": "es",
    "itit": "it",
    "it-it": "it",
    "it_it": "it",
    "ptbr": "br",
    "pt-br": "br",
    "pt_br": "br",
}

_URL_MARKET_PARAM_RE = re.compile(
    r"(?:[?&])(?:setmkt|mkt|cc)=([A-Za-z]{2}(?:[-_][A-Za-z]{2})?)(?:[&#]|$)",
    re.IGNORECASE,
)
_COMPACT_MARKET_TOKEN_RE = re.compile(
    r"(?<![A-Za-z])(zhcn|enus|zhtw|zhhk|zhmo|jajp|kokr|engb|enuk|enca|enau|ensg|enin|dede|frfr|eses|itit|ptbr)(?![A-Za-z])",
    re.IGNORECASE,
)
_CN_UI_MARKER_RE = re.compile(r"(?:必应搜索|可用积分|每日活动|移动应用|积分明细)")
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def normalize_country_code(raw: Any) -> str:
    """Normalize a 2-letter country code or locale tag (e.g. ZHCN, zh-CN, en-US) to lowercase country code."""
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if s in _LOCALE_TO_COUNTRY:
        return _LOCALE_TO_COUNTRY[s]
    if len(s) == 2 and s.isalpha():
        return s
    m = re.fullmatch(r"[a-z]{2}[-_]([a-z]{2})", s)
    if m:
        return m.group(1)
    return ""


def countries_mismatch(web_country: Any, dapi_country: Any) -> bool:
    """Return True only when both web_country and dapi_country are known and belong to different markets."""
    wc = normalize_country_code(web_country)
    dc = normalize_country_code(dapi_country)
    if not wc or not dc:
        return False
    if wc == "uk":
        wc = "gb"
    if dc == "uk":
        dc = "gb"
    return wc != dc


def _extract_country_from_text(text: Any) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    try:
        decoded = urllib.parse.unquote(raw)
    except Exception:
        decoded = raw
    m = _URL_MARKET_PARAM_RE.search(decoded)
    if m:
        code = normalize_country_code(m.group(1))
        if code:
            return code
    m = _COMPACT_MARKET_TOKEN_RE.search(decoded)
    if m:
        code = normalize_country_code(m.group(1))
        if code:
            return code
    return ""


def infer_web_country(
    web_data: Optional[Dict[str, Any]] = None,
    cards: Optional[List[Any]] = None,
    search_max: int = 0,
    page_lang: str = "",
    has_chinese_ui: bool = False,
    extra_texts: Optional[List[Any]] = None,
) -> str:
    """
    Infer the web Rewards dashboard market/country strictly from already-fetched
    getuserinfo / DOM snapshot data (zero extra HTTP requests or probes).
    Returns a lowercase 2-letter country code (e.g. 'cn', 'us', 'tw') or '' when unknown.
    """
    # 1. Explicit country/market fields inside getuserinfo JSON
    if isinstance(web_data, dict):
        dash = _extract_dashboard(web_data)
        user_profile = dash.get("userProfile") if isinstance(dash.get("userProfile"), dict) else {}
        profile_attrs = user_profile.get("attributes") if isinstance(user_profile.get("attributes"), dict) else {}
        user_status = dash.get("userStatus") if isinstance(dash.get("userStatus"), dict) else {}
        for cand in (
            profile_attrs.get("country"),
            user_profile.get("country"),
            user_profile.get("market"),
            user_status.get("country"),
            user_status.get("market"),
            dash.get("country"),
            dash.get("market"),
            dash.get("locale"),
            web_data.get("country"),
            web_data.get("market"),
            web_data.get("locale"),
        ):
            code = normalize_country_code(cand)
            if code:
                return code

        # Inspect pcSearch counter names / offerIds
        counters = user_status.get("counters") if isinstance(user_status.get("counters"), dict) else {}
        for item in counters.get("pcSearch") or []:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
            for txt in (item.get("offerId"), item.get("name"), attrs.get("offerid"), item.get("destinationUrl")):
                code = _extract_country_from_text(txt)
                if code:
                    return code

        # Inspect promotions in getuserinfo
        raw_daily = _pick_today_daily_set(dash.get("dailySetPromotions") or {})
        raw_more = dash.get("morePromotions") if isinstance(dash.get("morePromotions"), list) else []
        for promo in list(raw_daily) + list(raw_more):
            if not isinstance(promo, dict):
                continue
            attrs = promo.get("attributes") if isinstance(promo.get("attributes"), dict) else {}
            for txt in (
                promo.get("offerId"),
                promo.get("name"),
                promo.get("destinationUrl"),
                attrs.get("destination"),
            ):
                code = _extract_country_from_text(txt)
                if code:
                    return code

    # 2. CardTask or card-dict offer_id / url market markers (e.g. ZHCN, ENUS, ZHTW, mkt=zh-CN)
    card_titles: List[str] = []
    if cards:
        for c in cards:
            if isinstance(c, CardTask):
                offer_id = c.offer_id
                url = c.url
                title = c.title
            elif isinstance(c, dict):
                offer_id = c.get("offer_id") or c.get("offerId") or ""
                url = c.get("url") or c.get("destinationUrl") or ""
                title = c.get("title") or ""
            else:
                continue
            if title:
                card_titles.append(str(title))
            for txt in (offer_id, url):
                code = _extract_country_from_text(txt)
                if code:
                    return code

    # 3. CN heuristic: PC search max == 60 (CN Level 2 cap) paired with Chinese UI / CN signals
    page_lang_norm = normalize_country_code(page_lang)
    cn_marker_in_extras = any(
        _CN_UI_MARKER_RE.search(str(t or "")) for t in (extra_texts or []) if t
    )
    has_cjk_title = any(_CJK_CHAR_RE.search(t) for t in card_titles)
    if _safe_int(search_max, 0) == 60 and page_lang_norm not in (
        "tw", "hk", "mo", "us", "gb", "ca", "au", "jp", "kr",
    ):
        if page_lang_norm == "cn" or has_chinese_ui or cn_marker_in_extras or (has_cjk_title and page_lang_norm == ""):
            return "cn"

    # 4. Page lang fallback when consistent with search cap
    if page_lang_norm == "cn" and _safe_int(search_max, 0) in (0, 15, 30, 60):
        return "cn"
    if page_lang_norm == "us" and _safe_int(search_max, 0) != 60:
        return "us"
    if page_lang_norm and page_lang_norm not in ("cn", "us"):
        return page_lang_norm

    return ""


def compute_missing_tasks(snapshot: DailySnapshot) -> List[str]:
    missing: List[str] = []
    if snapshot.daily_set_current < snapshot.daily_set_target or any(
        not c.completed and not c.locked for c in snapshot.daily_set_cards
    ):
        missing.append(f"每日活动 ({snapshot.daily_set_current}/{snapshot.daily_set_target})")

    pending_ed = [c for c in snapshot.earn_daily_cards if not c.completed and not c.locked]
    if pending_ed or (
        not snapshot.earn_daily_cards
        and snapshot.earn_daily_points_max > 0
        and snapshot.earn_daily_points_current < snapshot.earn_daily_points_max
    ):
        missing.append(f"日常任务 ({snapshot.earn_daily_points_current}/{snapshot.earn_daily_points_max})")

    if snapshot.mobile_checkin.available and not snapshot.mobile_checkin.completed:
        if snapshot.mobile_checkin.region_mismatch and snapshot.mobile_checkin.dapi_completed:
            dc = (snapshot.mobile_checkin.dapi_country or "DAPI").upper()
            wc = (snapshot.mobile_checkin.web_country or "官网").upper()
            missing.append(
                f"移动应用签到 ({snapshot.mobile_checkin.current}/{snapshot.mobile_checkin.target} · {dc}/{wc}跨区未同步)"
            )
        else:
            missing.append(f"移动应用签到 ({snapshot.mobile_checkin.current}/{snapshot.mobile_checkin.target})")

    if snapshot.edge_browse.available and not snapshot.edge_browse.completed:
        missing.append(f"Edge 浏览 ({snapshot.edge_browse.current_min}/{snapshot.edge_browse.target_min} 分钟)")

    if snapshot.search.max_points > 0 and snapshot.search.current < snapshot.search.max_points:
        missing.append(f"必应搜索 ({snapshot.search.current}/{snapshot.search.max_points} 分)")
    elif snapshot.search.source not in ("points_breakdown", "api_getuserinfo"):
        missing.append("必应搜索 (积分明细未读取)")

    if snapshot.claimable_points > 0:
        missing.append(f"待领取积分 ({snapshot.claimable_points} 分)")

    return missing


def parse_getuserinfo_to_snapshot(
    web_data: Dict[str, Any],
    account: Optional[Dict[str, Any]] = None,
    dapi_summary: Optional[Dict[str, Any]] = None,
    prev_snapshot: Any = None,
) -> DailySnapshot:
    """
    Convert getuserinfo JSON + optional DAPI /dapi/me summary into a full DailySnapshot,
    preserving web-only fields from same-day prev_snapshot cleanly.
    """
    acc = account or {}
    acc_id = str(acc.get("id") or "default")
    dash = _extract_dashboard(web_data)
    user_status = dash.get("userStatus") or {}
    user_profile = dash.get("userProfile") or {}
    prev_dict = _extract_prev_dict(prev_snapshot)
    prev_today = prev_dict if _is_today_snapshot_dict(prev_dict) else None

    # 1. Points & account name
    total_points = _safe_int(user_status.get("availablePoints"), 0)
    if total_points <= 0 and isinstance(dapi_summary, dict):
        total_points = _safe_int(dapi_summary.get("balance"), 0)

    account_name = (
        str(user_profile.get("name") or user_profile.get("displayName") or "").strip()
        or (str(prev_dict.get("account_name") or "").strip() if prev_dict else "")
        or str(acc.get("name") or "")
    )

    # 2. Streak days
    streak_days = 0
    streak_promos = dash.get("streakBonusPromotions") or []
    if isinstance(streak_promos, list):
        for sp in streak_promos:
            if isinstance(sp, dict):
                prog = _safe_int(sp.get("activityProgress"), 0)
                if prog > streak_days:
                    streak_days = prog
    if streak_days <= 0:
        streak_days = _safe_int(dash.get("streakCount") or user_status.get("streakCount"), 0)
    if streak_days <= 0 and prev_today:
        streak_days = _safe_int(prev_today.get("streak_days"), 0)

    # 3. Daily Set cards
    raw_daily_set = _pick_today_daily_set(dash.get("dailySetPromotions") or {})
    ds_cards: List[CardTask] = []
    for p in raw_daily_set:
        if not isinstance(p, dict):
            continue
        ds_cards.append(_promo_to_card(p, "daily_set"))
    ds_cur = sum(1 for c in ds_cards if c.completed)
    ds_tgt = len(ds_cards) if ds_cards else 3

    # 4. Earn Daily cards (morePromotions)
    raw_more = dash.get("morePromotions") or []
    if not isinstance(raw_more, list):
        raw_more = []
    ed_cards: List[CardTask] = []
    seen_ed: set = set()
    for p in raw_more:
        if not isinstance(p, dict):
            continue
        pts_max = _safe_int(p.get("pointProgressMax"), 0)
        if pts_max <= 0 or pts_max >= 300:
            continue
        url = str(p.get("destinationUrl") or "").lower()
        if any(skip in url for skip in ("/redeem", "/refer", "rnoreward=1", "microsoftstore.com")):
            continue
        card = _promo_to_card(p, "earn_daily")
        key = card.offer_id or card.title
        if key in seen_ed:
            continue
        seen_ed.add(key)
        ed_cards.append(card)
    ed_cur_pts = sum(c.points for c in ed_cards if c.completed)
    ed_max_pts = sum(c.points for c in ed_cards)

    # 5. Punch cards
    raw_punch = dash.get("punchCards") or []
    if not isinstance(raw_punch, list):
        raw_punch = []
    p_cards: List[CardTask] = []
    for pc in raw_punch:
        if not isinstance(pc, dict):
            continue
        parent = pc.get("parentPromotion")
        if not isinstance(parent, dict):
            continue
        children = pc.get("childPromotions") or []
        if not isinstance(children, list):
            children = []
        card = _promo_to_card(parent, "punch_card")
        if children:
            done_cnt = sum(1 for ch in children if isinstance(ch, dict) and ch.get("complete"))
            card.progress_text = f"{done_cnt}/{len(children)} 个任务"
            if done_cnt >= len(children):
                card.completed = True
        p_cards.append(card)

    # 6. Search status
    search_status = parse_search_status_from_getuserinfo(web_data)
    if search_status is None:
        search_status = SearchStatus(current=0, max_points=0, pts_per_search=3, source="fallback")
    elif prev_today and isinstance(prev_today.get("search"), dict):
        prev_sr = prev_today["search"]
        if search_status.streak_days == 0:
            search_status.streak_days = _safe_int(prev_sr.get("streak_days"), 0)

    # 7. Edge browse status (web-only field, preserve same-day prev_snapshot if available)
    edge_status = EdgeBrowseStatus(available=False, current_min=0, target_min=30, completed=False)
    if prev_today and isinstance(prev_today.get("edge_browse"), dict):
        pe = prev_today["edge_browse"]
        if pe.get("available"):
            cur_m = _safe_int(pe.get("current_min"), 0)
            tgt_m = _safe_int(pe.get("target_min"), 30) or 30
            edge_status = EdgeBrowseStatus(
                available=True,
                current_min=cur_m,
                target_min=tgt_m,
                streak_days=_safe_int(pe.get("streak_days"), 0),
                completed=bool(pe.get("completed")) or cur_m >= tgt_m,
            )

    # 8. Mobile check-in & Read-to-Earn status (from DAPI /dapi/me)
    oauth_ready = False
    try:
        prof_dir = resolve_profile_dir(acc) if acc else None
        oauth_ready = get_mobile_oauth_file(acc_id, prof_dir).exists()
    except Exception:
        pass

    web_country = infer_web_country(
        web_data=web_data,
        cards=ds_cards + ed_cards + p_cards,
        search_max=search_status.max_points,
    )
    prev_mob = (
        prev_today.get("mobile_checkin")
        if (prev_today and isinstance(prev_today.get("mobile_checkin"), dict))
        else None
    )
    if not web_country and prev_mob:
        web_country = normalize_country_code(prev_mob.get("web_country"))

    if isinstance(dapi_summary, dict):
        dapi_country = normalize_country_code(dapi_summary.get("country"))
        mob_cur = _safe_int(dapi_summary.get("checkin_current"), 0)
        mob_tgt = _safe_int(dapi_summary.get("checkin_target"), 1) or 1
        mob_avail = bool(dapi_summary.get("checkin_available", True))
        dapi_done = bool(dapi_summary.get("checkin_completed")) or (mob_avail and mob_cur >= mob_tgt)
        mob_done = dapi_done
        region_mismatch = False
        mob_streak = _safe_int(dapi_summary.get("checkin_streak"), 0)

        # Preserve truthful incomplete web tile if same-day prev_snapshot already proved cross-region mismatch
        if prev_mob and prev_mob.get("available"):
            pm_cur = _safe_int(prev_mob.get("current"), 0)
            pm_tgt = _safe_int(prev_mob.get("target"), 1) or 1
            if pm_tgt > 0 and pm_cur < pm_tgt and countries_mismatch(web_country, dapi_country):
                mob_cur = pm_cur
                mob_tgt = pm_tgt
                mob_done = False
                region_mismatch = True
                mob_streak = _safe_int(prev_mob.get("streak_days"), 0) or mob_streak

        mob_status = MobileCheckInStatus(
            available=mob_avail,
            current=mob_cur,
            target=mob_tgt,
            streak_days=mob_streak,
            completed=mob_done,
            oauth_ready=bool(dapi_summary.get("oauth_ready", oauth_ready)),
            read_to_earn_current=_safe_int(dapi_summary.get("read_to_earn_current"), 0),
            read_to_earn_max=_safe_int(dapi_summary.get("read_to_earn_max"), 0),
            dapi_completed=dapi_done,
            dapi_country=dapi_country,
            web_country=web_country,
            region_mismatch=region_mismatch,
        )
    elif prev_mob:
        mob_status = MobileCheckInStatus(
            available=bool(prev_mob.get("available", False)),
            current=_safe_int(prev_mob.get("current"), 0),
            target=_safe_int(prev_mob.get("target"), 1) or 1,
            streak_days=_safe_int(prev_mob.get("streak_days"), 0),
            completed=bool(prev_mob.get("completed", False)),
            oauth_ready=oauth_ready or bool(prev_mob.get("oauth_ready", False)),
            read_to_earn_current=_safe_int(prev_mob.get("read_to_earn_current"), 0),
            read_to_earn_max=_safe_int(prev_mob.get("read_to_earn_max"), 0),
            dapi_completed=bool(prev_mob.get("dapi_completed", False)),
            dapi_country=normalize_country_code(prev_mob.get("dapi_country")),
            web_country=web_country or normalize_country_code(prev_mob.get("web_country")),
            region_mismatch=bool(prev_mob.get("region_mismatch", False)),
        )
    else:
        mob_status = MobileCheckInStatus(
            available=False,
            oauth_ready=oauth_ready,
            web_country=web_country,
        )

    # 9. Claimable points (trust explicit dash value including 0; preserve same-day web value only if omitted)
    if "claimablePoints" in dash and dash.get("claimablePoints") is not None:
        claimable_points = _safe_int(dash.get("claimablePoints"), 0)
    elif prev_today:
        claimable_points = _safe_int(prev_today.get("claimable_points"), 0)
    else:
        claimable_points = 0

    notes: List[str] = ["source:api_getuserinfo"]
    if isinstance(dapi_summary, dict):
        notes.append("source:dapi_me")

    snapshot = DailySnapshot(
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        account_id=acc_id,
        account_email=str(acc.get("email") or ""),
        account_name=account_name,
        total_points=total_points,
        streak_days=streak_days,
        claimable_points=claimable_points,
        daily_set_current=ds_cur,
        daily_set_target=ds_tgt,
        daily_set_cards=ds_cards,
        earn_daily_cards=ed_cards,
        earn_daily_points_current=ed_cur_pts,
        earn_daily_points_max=ed_max_pts,
        punch_cards=p_cards,
        search=search_status,
        edge_browse=edge_status,
        mobile_checkin=mob_status,
        notes=notes,
    )
    snapshot.missing_tasks = compute_missing_tasks(snapshot)
    snapshot.all_completed = len(snapshot.missing_tasks) == 0
    return snapshot


class ApiRewardsInspector:
    """
    Zero-browser Microsoft Rewards inspector combining direct web /api/getuserinfo
    (authenticated via DPAPI-encrypted CDP cookies) and DAPI /dapi/me.
    """

    def __init__(self, account: Dict[str, Any]):
        self.account = account or {}

    def _load_prev_cached_snapshot(self) -> Optional[Dict[str, Any]]:
        acc_id = self.account.get("id")
        if not acc_id:
            return None
        try:
            sf = get_snapshot_file(str(acc_id))
            if sf.exists():
                data = json.loads(sf.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return None

    def fetch_full_snapshot(
        self,
        prev_snapshot: Any = None,
        save_cache: bool = True,
        stop_event=None,
    ) -> Optional[AccountSnapshot]:
        if stop_event and stop_event.is_set():
            return None
        web_data = fetch_web_rewards_info(self.account, stop_event=stop_event)
        if not web_data or (stop_event and stop_event.is_set()):
            return None

        if prev_snapshot is None:
            prev_snapshot = self._load_prev_cached_snapshot()

        dapi_summary: Optional[Dict[str, Any]] = None
        try:
            from app.engine.mobile_checkin import fetch_dapi_summary

            dapi_summary = fetch_dapi_summary(self.account, stop_event=stop_event)
        except Exception as e:
            if not (stop_event and stop_event.is_set()):
                logger.warn(f"API 检测时拉取 DAPI 移动摘要失败: {e}", "inspector")

        if stop_event and stop_event.is_set():
            return None

        snapshot = parse_getuserinfo_to_snapshot(
            web_data=web_data,
            account=self.account,
            dapi_summary=dapi_summary,
            prev_snapshot=prev_snapshot,
        )

        acc_id = self.account.get("id")
        if save_cache and acc_id and not (stop_event and stop_event.is_set()):
            try:
                atomic_write_json(get_snapshot_file(str(acc_id)), snapshot.to_dict())
            except Exception as e:
                logger.warn(f"保存 API 状态快照失败: {e}", "inspector")

        return snapshot
