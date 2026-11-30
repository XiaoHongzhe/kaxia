#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""卡匣 · Switch 卡带管家的本地静态服务器（仅用 Python 标准库）。

除了提供网页，还提供同一局域网内的 App / 网页数据同步：
- HTTP 8765：网页与 /api/sync 接口；
- UDP 8766：接收 App 广播，回复电脑地址和本次配对码。

同步文件保存在 data/sync-data.json，局域网内使用。
"""

from __future__ import annotations

import argparse
import base64
import errno
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from functools import partial
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

ROOT = Path(__file__).resolve().parent
SYNC_DIR = Path(os.environ.get("KAXIA_DATA_DIR") or (ROOT / "data")).resolve()
SYNC_FILE = SYNC_DIR / "sync-data.json"
SYNC_BACKUP = SYNC_DIR / "sync-data.prev.json"
DISCOVERY_PORT = 8766
MAX_SYNC_BYTES = 200 * 1024 * 1024
SYNC_TOKEN = secrets.token_urlsafe(24)
SYNC_LOCK = threading.Lock()
GITHUB_REPO = "XiaoHongzhe/kaxia"
APP_CACHE = {"at": 0, "github": None}
APP_CACHE_LOCK = threading.Lock()
VERSION_RE = re.compile(r"(\d+(?:\.\d+){1,3})")


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def version_tuple(value: str):
    match = VERSION_RE.search(str(value or ""))
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def local_apk_info() -> dict:
    candidates = []
    for path in list((ROOT / "dist").glob("*.apk")):
        match = VERSION_RE.search(path.name)
        if match:
            candidates.append((version_tuple(match.group(1)), path.stat().st_mtime, path, match.group(1)))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, path, version = candidates[0]
    return {
        "version": version,
        "size": path.stat().st_size,
        "file": path,
        "url": f"/app/latest.apk?v={version}"
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def github_web_info() -> dict:
    """API 被墙或限流时，用 releases/latest 的跳转地址取版本。"""
    url = f"https://github.com/{GITHUB_REPO}/releases/latest"
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "kaxia-lan-update"})
    location = ""
    try:
        opener = urllib.request.build_opener(NoRedirect)
        with opener.open(request, timeout=6) as response:
            location = response.geturl()
    except urllib.error.HTTPError as error:
        location = error.headers.get("Location", "") if error.headers else ""
    except Exception:
        location = ""
    match = re.search(r"/tag/(v?\d+(?:\.\d+){1,3})", location or "")
    if not match:
        raise RuntimeError("GitHub releases/latest 连接失败")
    version = match.group(1).lstrip("v")
    return {
        "version": version,
        "size": 0,
        "url": f"https://github.com/{GITHUB_REPO}/releases/download/v{version}/kaxia-{version}.apk",
        "name": f"kaxia-{version}.apk",
        "source": "github-web"
    }


def github_apk_info() -> dict:
    now = time.time()
    with APP_CACHE_LOCK:
        cached = APP_CACHE.get("github")
        ttl = 300 if cached and "version" in cached else 60
        if cached and now - APP_CACHE.get("at", 0) < ttl:
            return cached
    errors = []
    for attempt in range(2):
        try:
            request = urllib.request.Request(
                f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                headers={"User-Agent": "kaxia-lan-update", "Accept": "application/vnd.github+json"}
            )
            with urllib.request.urlopen(request, timeout=8) as response:
                release = json.loads(response.read().decode("utf-8"))
            asset = next((item for item in release.get("assets", []) if str(item.get("name", "")).endswith(".apk")), None)
            if not asset:
                raise RuntimeError("GitHub Release 没有 APK")
            info = {
                "version": str(release.get("tag_name", "")).lstrip("v"),
                "size": int(asset.get("size", 0)),
                "url": asset.get("browser_download_url", ""),
                "name": asset.get("name", "kaxia.apk"),
                "source": "github-api"
            }
            break
        except Exception as error:
            errors.append(str(error))
            if attempt == 0:
                time.sleep(0.6)
    else:
        try:
            info = github_web_info()
        except Exception as error:
            errors.append(str(error))
            info = {"error": "；".join(errors[-2:])}
    with APP_CACHE_LOCK:
        APP_CACHE["at"] = now
        APP_CACHE["github"] = info
    return info


def app_update_info() -> dict:
    local = local_apk_info()
    github = github_apk_info()
    local_version = local["version"] if local else "0"
    github_version = github.get("version") if "error" not in github else None
    newest = "local" if local else "none"
    if github_version and version_tuple(github_version) > version_tuple(local_version):
        newest = "github"
    elif not local and github_version:
        newest = "github"
    return {
        "ok": True,
        "local": {k: v for k, v in local.items() if k != "file"} if local else None,
        "github": github,
        "newest": newest,
        "download": "/app/update.apk"
    }


def local_ip_for(peer_ip: str) -> str:
    """返回本机对指定对端可用的局域网地址。"""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect((peer_ip, 9))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


DEBUG_DIR = SYNC_DIR / "debug"
MAX_DEBUG_BYTES = 40 * 1024 * 1024


def save_debug_report(payload: dict) -> dict:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    report_id = stamp + "-" + secrets.token_hex(2)
    folder = DEBUG_DIR / report_id
    folder.mkdir(parents=True, exist_ok=True)
    files = []
    screenshots = payload.get("screenshots", [])
    if not isinstance(screenshots, list):
        screenshots = []
    for index, item in enumerate(screenshots[:4]):
        try:
            source = item.get("data", "") if isinstance(item, dict) else str(item)
            if "," not in source:
                continue
            header, encoded = source.split(",", 1)
            mime = "image/webp"
            if ";" in header:
                mime = header[5:header.index(";")].lower()
            ext = "png" if "png" in mime else ("jpg" if "jpeg" in mime or "jpg" in mime else "webp")
            raw = base64.b64decode(encoded)
            if not raw or len(raw) > 12 * 1024 * 1024:
                continue
            name = f"screenshot-{index + 1}.{ext}"
            (folder / name).write_bytes(raw)
            files.append({"name": name, "mime": mime, "bytes": len(raw), "label": str(item.get("label", ""))[:80] if isinstance(item, dict) else ""})
        except Exception:
            continue
    note = str(payload.get("note", ""))[:4000]
    logs = payload.get("logs", [])
    if not isinstance(logs, list):
        logs = []
    logs = logs[-300:]
    report = {
        "id": report_id,
        "createdAt": iso_now(),
        "app": str(payload.get("app", "kaxia"))[:40],
        "version": str(payload.get("version", ""))[:40],
        "platform": str(payload.get("platform", ""))[:120],
        "route": str(payload.get("route", ""))[:200],
        "status": "open",
        "note": note,
        "screenshots": files,
        "logs": logs,
        "context": payload.get("context", {}) if isinstance(payload.get("context"), dict) else {}
    }
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = [
        f"卡匣调试报告 {report_id}",
        f"时间: {report['createdAt']}",
        f"版本: {report['version']} / {report['platform']}",
        f"页面: {report['route']}",
        f"说明: {note}",
        f"截图: {len(files)}",
        "",
        "最近日志:"
    ]
    for item in logs[-40:]:
        try:
            summary.append(f"[{item.get('time', '')}] {item.get('level', '')} {item.get('message', '')}")
        except Exception:
            pass
    (folder / "summary.txt").write_text("\n".join(summary), encoding="utf-8")
    return report


def debug_reports(limit: int = 30) -> list:
    items = []
    try:
        folders = sorted([p for p in DEBUG_DIR.iterdir() if p.is_dir()], key=lambda p: p.name, reverse=True)
    except OSError:
        return items
    for folder in folders[:limit]:
        try:
            report = json.loads((folder / "report.json").read_text(encoding="utf-8"))
            report.setdefault("status", "open")
            report.pop("logs", None)
            items.append(report)
        except Exception:
            continue
    return items


ESHOP_CACHE = {}
ESHOP_LOCK = threading.Lock()


def eshop_item(doc: dict) -> dict:
    nsuids = doc.get("nsuid_txt") or []
    if not isinstance(nsuids, list) or not nsuids:
        return None
    if str(doc.get("type", "")) != "GAME":
        return None
    regular = doc.get("price_regular_f")
    lowest = doc.get("price_lowest_f")
    try:
        regular = float(regular) if regular is not None else 0
    except Exception:
        regular = 0
    try:
        lowest = float(lowest) if lowest is not None else 0
    except Exception:
        lowest = 0
    discount = bool(doc.get("price_has_discount_b"))
    if lowest < 0:
        lowest = 0
    url = str(doc.get("url", ""))
    if url.startswith("/en-gb"):
        url = "https://www.nintendo.co.uk" + url[6:]
    elif url.startswith("/"):
        url = "https://www.nintendo.co.uk" + url
    return {
        "nsuid": str(nsuids[0]),
        "applicationId": str(doc.get("application_id_s", "")),
        "title": str(doc.get("title", "")),
        "publisher": str(doc.get("publisher", "")),
        "image": str(doc.get("image_url", "")),
        "url": url,
        "price": lowest if discount else regular,
        "regularPrice": regular,
        "discount": discount,
        "discountPercent": int(doc.get("price_discount_percentage_f", 0) or 0),
        "currency": "EUR",
        "region": "欧洲",
        "updatedAt": iso_now()
    }


def eshop_search(query: str) -> list:
    key = "q:" + query.lower()
    now = time.time()
    with ESHOP_LOCK:
        cached = ESHOP_CACHE.get(key)
        if cached and now - cached[0] < 300:
            return cached[1]
    url = "https://search.nintendo-europe.com/en/select?" + urlencode({"q": query, "rows": 100, "wt": "json"})
    request = urllib.request.Request(url, headers={"User-Agent": "kaxia-eshop"})
    with urllib.request.urlopen(request, timeout=8) as response:
        root = json.loads(response.read().decode("utf-8"))
    docs = root.get("response", {}).get("docs", []) if isinstance(root, dict) else []
    items = []
    seen = set()
    for doc in docs:
        item = eshop_item(doc)
        if not item or item["nsuid"] in seen:
            continue
        seen.add(item["nsuid"])
        items.append(item)
        if len(items) >= 12:
            break
    with ESHOP_LOCK:
        ESHOP_CACHE[key] = (now, items)
    return items


def eshop_game(nsuid: str) -> dict:
    items = eshop_search("nsuid_txt:" + nsuid)
    for item in items:
        if item["nsuid"] == nsuid:
            return item
    return None


def read_sync_state() -> dict:
    try:
        payload = json.loads(SYNC_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"schemaVersion": 1, "games": [], "preferences": {}, "nintendo": {"accounts": [], "records": [], "lastSyncAt": None}, "updatedAt": None}
    state = payload.get("state", payload) if isinstance(payload, dict) else {}
    if not isinstance(state, dict):
        state = {}
    if not isinstance(state.get("games"), list):
        state["games"] = []
    return state


def sync_manifest() -> dict:
    state = read_sync_state()
    games = []
    for game in state.get("games", []):
        if not isinstance(game, dict):
            continue
        games.append({
            "id": str(game.get("id", "")),
            "title": str(game.get("title", "")),
            "region": str(game.get("region", "")),
            "condition": str(game.get("condition", "")),
            "cartridgeCode": str(game.get("cartridgeCode", "")),
            "platformSupport": str(game.get("platformSupport", "NS1")),
            "cartridgeType": str(game.get("cartridgeType", "NS1")),
            "copyLabel": str(game.get("copyLabel", "")),
            "soldAt": str(game.get("soldAt", "")),
            "updatedAt": str(game.get("updatedAt", "")),
            "photosCount": len(game.get("photos", [])) if isinstance(game.get("photos"), list) else 0
        })
    info = sync_info()
    return {
        "ok": True,
        "service": "kaxia-sync",
        "count": len(games),
        "updatedAt": info.get("updatedAt"),
        "games": games
    }


def write_sync_state(state: dict) -> int:
    payload = {
        "app": "kaxia",
        "version": "",
        "receivedAt": iso_now(),
        "state": state
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with SYNC_LOCK:
        SYNC_DIR.mkdir(parents=True, exist_ok=True)
        backup_sync_file()
        if SYNC_FILE.exists():
            SYNC_BACKUP.write_bytes(SYNC_FILE.read_bytes())
        temp = SYNC_FILE.with_suffix(".tmp")
        temp.write_bytes(raw)
        os.replace(temp, SYNC_FILE)
        backup_sync_file()
    return len(raw)


BACKUP_DIR = Path(os.environ.get("KAXIA_BACKUP_DIR") or (Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Kaxia" / "sync-backups")).resolve()


def backup_sync_file() -> None:
    """在项目外保留同步快照，避免清理项目时误删。"""
    try:
        if not SYNC_FILE.exists():
            return
        raw = SYNC_FILE.read_bytes()
        if not raw:
            return
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        latest = BACKUP_DIR / "latest.json"
        try:
            if latest.exists() and latest.read_bytes() == raw:
                return
        except OSError:
            pass
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (BACKUP_DIR / f"sync-{stamp}.json").write_bytes(raw)
        latest.write_bytes(raw)
        files = sorted(BACKUP_DIR.glob("sync-*.json"), key=lambda item: item.stat().st_mtime, reverse=True)
        for old in files[30:]:
            try:
                old.unlink()
            except OSError:
                pass
    except Exception:
        pass


def restore_sync_if_missing() -> bool:
    if SYNC_FILE.exists():
        return False
    candidates = []
    try:
        candidates = sorted(BACKUP_DIR.glob("sync-*.json"), key=lambda item: item.stat().st_mtime, reverse=True)
    except OSError:
        return False
    for candidate in candidates:
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            state = payload.get("state", payload) if isinstance(payload, dict) else {}
            games = state.get("games", []) if isinstance(state, dict) else []
            if not isinstance(games, list) or not games:
                continue
            SYNC_DIR.mkdir(parents=True, exist_ok=True)
            SYNC_FILE.write_bytes(candidate.read_bytes())
            return True
        except Exception:
            continue
    return False


def sync_info() -> dict:
    info = {
        "service": "kaxia-sync",
        "version": 1,
        "name": socket.gethostname(),
        "updatedAt": None,
        "bytes": 0
    }
    try:
        stat = SYNC_FILE.stat()
        info["updatedAt"] = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds")
        info["bytes"] = stat.st_size
    except OSError:
        pass
    return info


class SyncDiscovery(threading.Thread):
    """监听 App 的 UDP 广播，回复电脑地址和配对码。"""

    def __init__(self, http_port: int) -> None:
        super().__init__(daemon=True)
        self.http_port = http_port

    def run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", DISCOVERY_PORT))
        except OSError as error:
            print(f"[同步] UDP {DISCOVERY_PORT} 无法监听：{error}")
            sock.close()
            return
        print(f"[同步] 正在监听 App 广播 UDP {DISCOVERY_PORT}")
        while True:
            try:
                data, address = sock.recvfrom(2048)
            except OSError:
                break
            if data.strip() != b"KAXIA_DISCOVER_V1":
                continue
            host = local_ip_for(address[0])
            response = {
                "service": "kaxia-sync",
                "version": 1,
                "name": socket.gethostname(),
                "url": f"http://{host}:{self.http_port}",
                "port": self.http_port,
                "token": SYNC_TOKEN
            }
            try:
                sock.sendto(json.dumps(response, ensure_ascii=False).encode("utf-8"), address)
            except OSError:
                pass


class AppHandler(SimpleHTTPRequestHandler):
    server_version = "Kaxia/1.0"

    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".webmanifest": "application/manifest+json",
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml",
        ".json": "application/json; charset=utf-8",
    }

    def end_headers(self) -> None:
        if getattr(self, "_sync_cookie", False):
            self.send_header("Set-Cookie", f"kaxia_sync={SYNC_TOKEN}; Path=/; HttpOnly; SameSite=Strict")
            self._sync_cookie = False
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        super().end_headers()

    def log_message(self, fmt: str, *args) -> None:
        if args and str(args[1] if len(args) > 1 else "").startswith("4"):
            super().log_message(fmt, *args)

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = self.headers.get("X-Kaxia-Token", "")
        if not token:
            cookie = SimpleCookie()
            cookie.load(self.headers.get("Cookie", ""))
            morsel = cookie.get("kaxia_sync")
            token = morsel.value if morsel else ""
        return bool(token) and hmac.compare_digest(token, SYNC_TOKEN)

    def _sync_info(self) -> dict:
        info = sync_info()
        info["url"] = f"http://{local_ip_for('8.8.8.8')}:{self.server.server_address[1]}"
        info["port"] = self.server.server_address[1]
        return info

    def _serve_apk(self, path: Path, filename: str) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            self._json(404, {"ok": False, "error": "安装包不存在"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.android.package-archive")
        self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _stream_github_apk(self, url: str) -> bool:
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "kaxia-lan-update"})
            with urllib.request.urlopen(request, timeout=30) as response:
                length = response.headers.get("Content-Length")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", 'attachment; filename="kaxia-update.apk"')
                if length:
                    self.send_header("Content-Length", length)
                self.end_headers()
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return True
        except Exception:
            return False

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/server", "/server.html"):
            self._sync_cookie = True
            try:
                data = (ROOT / "server.html").read_bytes()
            except OSError:
                self._json(404, {"ok": False, "error": "服务端控制台不存在"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith("/data") or path.startswith("/data/"):
            self._json(404, {"ok": False, "error": "文件不存在"})
            return
        if path == "/api/eshop/search":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            query = (parse_qs(urlparse(self.path).query).get("q") or [""])[0].strip()
            if not query:
                self._json(400, {"ok": False, "error": "缺少搜索词"})
                return
            try:
                items = eshop_search(query)
            except Exception as error:
                self._json(502, {"ok": False, "error": f"商店搜索失败：{error}"})
                return
            self._json(200, {"ok": True, "items": items})
            return
        if path == "/api/eshop/game":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            nsuid = (parse_qs(urlparse(self.path).query).get("id") or [""])[0].strip()
            if not nsuid:
                self._json(400, {"ok": False, "error": "缺少游戏编号"})
                return
            try:
                item = eshop_game(nsuid)
            except Exception as error:
                self._json(502, {"ok": False, "error": f"商店读取失败：{error}"})
                return
            if not item:
                self._json(404, {"ok": False, "error": "商店里没有这个游戏"})
                return
            self._json(200, {"ok": True, "item": item})
            return
        if path == "/api/debug/reports":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            self._json(200, {"ok": True, "reports": debug_reports()})
            return
        if path == "/api/debug/report":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            report_id = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
            try:
                data = json.loads((DEBUG_DIR / report_id / "report.json").read_text(encoding="utf-8"))
            except Exception:
                self._json(404, {"ok": False, "error": "调试报告不存在"})
                return
            self._json(200, {"ok": True, "report": data})
            return
        if path == "/api/app/info":
            self._json(200, app_update_info())
            return
        if path == "/app/latest.apk":
            local = local_apk_info()
            if not local:
                self._json(404, {"ok": False, "error": "电脑上没有 APK"})
                return
            self._serve_apk(local["file"], "kaxia-latest.apk")
            return
        if path == "/app/update.apk":
            latest = app_update_info()
            if latest.get("newest") == "github":
                github = latest.get("github", {})
                if github.get("url") and self._stream_github_apk(github["url"]):
                    return
            local = local_apk_info()
            if local:
                self._serve_apk(local["file"], "kaxia-latest.apk")
                return
            self._json(404, {"ok": False, "error": "没有可下载的 APK"})
            return
        if path == "/api/sync/info":
            info = self._sync_info()
            info["count"] = len(read_sync_state().get("games", []))
            self._json(200, {"ok": True, **info})
            return
        if path == "/api/sync/manifest":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            self._json(200, sync_manifest())
            return
        if path == "/api/sync/card":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            game_id = (parse_qs(urlparse(self.path).query).get("id") or [""])[0]
            state = read_sync_state()
            game = next((item for item in state.get("games", []) if str(item.get("id", "")) == game_id), None)
            if game is None:
                self._json(404, {"ok": False, "error": "电脑上没有这张卡带"})
                return
            self._json(200, {"ok": True, "game": game})
            return
        if path == "/api/sync":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            try:
                data = SYNC_FILE.read_bytes()
            except OSError:
                self._json(404, {"ok": False, "error": "电脑上还没有同步数据"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if path in ("/", "/server", "/server.html"):
            self._sync_cookie = True
        super().do_GET()

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/debug/status":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            except Exception:
                payload = {}
            report_id = str(payload.get("id", ""))
            status = str(payload.get("status", ""))
            if status not in ("open", "resolved"):
                self._json(400, {"ok": False, "error": "状态无效"})
                return
            try:
                path_report = DEBUG_DIR / report_id / "report.json"
                report = json.loads(path_report.read_text(encoding="utf-8"))
                report["status"] = status
                path_report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                self._json(404, {"ok": False, "error": "调试报告不存在"})
                return
            self._json(200, {"ok": True, "id": report_id, "status": status})
            return
        if path == "/api/debug/report":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_DEBUG_BYTES:
                self._json(400, {"ok": False, "error": "调试数据为空或过大"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                self._json(400, {"ok": False, "error": "调试数据格式错误"})
                return
            if not isinstance(payload, dict):
                self._json(400, {"ok": False, "error": "调试数据格式错误"})
                return
            try:
                report = save_debug_report(payload)
            except OSError as error:
                self._json(500, {"ok": False, "error": f"保存失败：{error}"})
                return
            self._json(200, {"ok": True, "id": report["id"], "screenshots": len(report["screenshots"])})
            return
        if path == "/api/sync/card":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_SYNC_BYTES:
                self._json(400, {"ok": False, "error": "单张卡带数据为空或过大"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                game = payload.get("game") if isinstance(payload, dict) else None
            except Exception:
                game = None
            if not isinstance(game, dict) or not str(game.get("id", "")).strip():
                self._json(400, {"ok": False, "error": "卡带数据格式错误"})
                return
            state = read_sync_state()
            games = state.get("games", [])
            index = next((i for i, item in enumerate(games) if str(item.get("id", "")) == str(game["id"])), None)
            if index is None:
                games.append(game)
            else:
                games[index] = game
            state["games"] = games
            try:
                size = write_sync_state(state)
            except OSError as error:
                self._json(500, {"ok": False, "error": f"保存失败：{error}"})
                return
            self._json(200, {"ok": True, **self._sync_info(), "count": len(games), "bytes": size})
            return
        if path == "/api/sync/clear":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "配对码不正确"})
                return
            state = read_sync_state()
            state["games"] = []
            try:
                size = write_sync_state(state)
            except OSError as error:
                self._json(500, {"ok": False, "error": f"保存失败：{error}"})
                return
            self._json(200, {"ok": True, **self._sync_info(), "count": 0, "bytes": size})
            return
        if path != "/api/sync":
            self._json(404, {"ok": False, "error": "接口不存在"})
            return
        if not self._authorized():
            self._json(401, {"ok": False, "error": "配对码不正确"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self._json(400, {"ok": False, "error": "请求内容为空"})
            return
        if length > MAX_SYNC_BYTES:
            self._json(413, {"ok": False, "error": "同步数据超过 200MB"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._json(400, {"ok": False, "error": "不是有效的 JSON"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"ok": False, "error": "同步数据格式错误"})
            return
        if "state" not in payload and isinstance(payload.get("games"), list):
            payload = {"app": "kaxia", "version": "", "state": payload}
        if not isinstance(payload.get("state"), dict) or not isinstance(payload["state"].get("games"), list):
            self._json(400, {"ok": False, "error": "同步数据里没有卡带列表"})
            return
        payload["receivedAt"] = iso_now()
        existing_count = 0
        try:
            existing = json.loads(SYNC_FILE.read_text(encoding="utf-8"))
            existing_state = existing.get("state", existing) if isinstance(existing, dict) else {}
            if isinstance(existing_state, dict) and isinstance(existing_state.get("games"), list):
                existing_count = len(existing_state["games"])
        except Exception:
            existing_count = 0
        new_count = len(payload["state"]["games"])
        if new_count == 0 and existing_count > 0:
            self._json(409, {
                "ok": False,
                "error": f"拒绝用空数据覆盖电脑上已有的 {existing_count} 张卡带。请先导出备份，或手动删除 data/sync-data.json 后再重置。"
            })
            return
        try:
            SYNC_DIR.mkdir(parents=True, exist_ok=True)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            temp = SYNC_FILE.with_suffix(".tmp")
            with SYNC_LOCK:
                backup_sync_file()
                if SYNC_FILE.exists():
                    SYNC_BACKUP.write_bytes(SYNC_FILE.read_bytes())
                temp.write_bytes(raw)
                os.replace(temp, SYNC_FILE)
            backup_sync_file()
        except OSError as error:
            self._json(500, {"ok": False, "error": f"保存失败：{error}"})
            return
        self._json(200, {"ok": True, **self._sync_info(), "bytes": len(raw)})


def kaxia_running_status(port: int) -> str:
    """返回 current / old / false。用于区分旧版服务和当前服务。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=0.5) as response:
            if response.status != 200:
                return ""
            snippet = response.read(4096).decode("utf-8", "ignore")
            if "卡匣" not in snippet:
                return ""
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/sync/manifest", timeout=1.5) as api:
                if api.status in (200, 401):
                    return "current"
        except urllib.error.HTTPError as error:
            if error.code == 401:
                return "current"
            if error.code == 404:
                return "old"
        except Exception:
            pass
        return "old"
    except Exception:
        return ""


def open_later(port: int) -> None:
    def run() -> None:
        time.sleep(0.8)
        webbrowser.open(f"http://127.0.0.1:{port}/server")

    threading.Thread(target=run, daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="卡匣 · Switch 卡带管家")
    parser.add_argument("--port", type=int, default=int(os.environ.get("KAXIA_PORT", "8765")))
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    running = kaxia_running_status(args.port)
    if running == "current":
        url = f"http://127.0.0.1:{args.port}/"
        print(f"卡匣已经在运行：{url}")
        if args.open:
            webbrowser.open(url)
        return
    if running == "old":
        print("检测到旧版卡匣服务正在运行。")
        print("请关闭旧的 CMD 窗口，再重新双击「启动卡匣.bat」，否则版本检查和局域网同步会返回 404。")
        if args.open:
            webbrowser.open(f"http://127.0.0.1:{args.port}/")
        raise SystemExit(2)

    if restore_sync_if_missing():
        print("检测到项目里的同步文件缺失，已从自动备份恢复。")
    backup_sync_file()

    try:
        httpd = ThreadingHTTPServer((args.host, args.port), partial(AppHandler, directory=str(ROOT)))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(f"端口 {args.port} 已被其他程序占用。")
            print("请关闭占用该端口的程序，或重启电脑后再试。")
            raise SystemExit(1)
        raise

    httpd.daemon_threads = True
    lan_ip = local_ip_for("8.8.8.8")
    print("")
    print("  ┌──────────────────────────────────────────────┐")
    print("  │  卡匣 · Switch 卡带管家                      │")
    print("  ├──────────────────────────────────────────────┤")
    print(f"  │  控制台 http://127.0.0.1:{args.port}/server".ljust(47) + "│")
    print(f"  │  局域网 http://{lan_ip}:{args.port}/server".ljust(47) + "│")
    print("  │  数据  保存在浏览器 IndexedDB / 本机同步文件  │")
    print("  │  退出  关闭这个窗口即可                      │")
    print("  └──────────────────────────────────────────────┘")
    print("")
    print(f"  同步配对码  {SYNC_TOKEN}")
    print("")
    print("  App 设置 → 局域网同步 → 搜索电脑；首次搜索会自动配对。")
    print("")

    SyncDiscovery(args.port).start()

    if args.open:
        open_later(args.port)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。浏览器里的数据仍然保留。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
