"""Verifikasi Temp Email - server lokal (stdlib only).

Jalankan lewat "Verifikasi Email.bat". Server ini:
- menyajikan halaman web di http://127.0.0.1:8788
- jadi proxy ke api.mail.tm (CORS mail.tm cuma izinin origin mail.tm)
- cek inbox, ambil link verifikasi, dan verifikasi tanpa buka tab baru
"""

import ipaddress
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS = os.path.join(ROOT, "accounts.json")
STATE = os.path.join(ROOT, "verified.json")
SIGNUPS = os.path.join(ROOT, "signups.json")
FOLDERS = os.path.join(ROOT, "folders.json")
TOKENS = os.path.join(ROOT, "tokens.json")
API = "https://api.mail.tm"
HOST = "127.0.0.1"
PORT = 8788

_lock = threading.Lock()
_tokens = {}
_verified = {}
_accounts = []
_scan_cache = {}
_signups = {}
_folders = []
SCAN_TTL = 45

LINK_RE = re.compile(r"https?://[^\s\"'<>\\]+")
VERIFY_HINT = ("verify", "verifikasi", "token", "confirm", "activate", "valid", "magic")


class ApiError(Exception):
    pass


class RateLimited(Exception):
    pass


# ---------- mail.tm ----------
def api(method, path, body=None, token=None, tries=3, base=None):
    base = base or API
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read().decode() or "{}"
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                if attempt == tries - 1:
                    raise RateLimited("mail.tm membatasi permintaan (429)")
                time.sleep(3 * (attempt + 1))
                continue
            if exc.code == 401:
                raise ApiError("token kedaluwarsa")
            raise ApiError("mail.tm menolak (%s)" % exc.code)
        except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
            last = exc
            if attempt == tries - 1:
                raise ApiError("koneksi ke mail.tm gagal")
            time.sleep(2)
    raise ApiError(str(last or "gagal"))


def load_tokens():
    global _tokens
    try:
        _tokens = json.load(open(TOKENS, encoding="utf-8"))
    except Exception:
        _tokens = {}


def save_tokens():
    with _lock:
        snapshot = dict(_tokens)
    try:
        with open(TOKENS, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh)
    except Exception:
        pass


def token_for(email, password, base=None):
    with _lock:
        cached = _tokens.get(email)
    if cached:
        return cached
    tok = api("POST", "/token", {"address": email, "password": password}, base=base)["token"]
    with _lock:
        _tokens[email] = tok
    save_tokens()
    return tok


def find_account(email):
    for acc in _accounts:
        if acc["email"] == email:
            return acc
    return None


def detail_links(tok, msg_id, base=None):
    detail = api("GET", "/messages/" + msg_id, token=tok, base=base)
    text = detail.get("text") or ""
    if not text and isinstance(detail.get("html"), list):
        text = " ".join(str(x) for x in detail["html"])
    return [u for u in LINK_RE.findall(text) if any(k in u.lower() for k in VERIFY_HINT)]


def message_full(acc, msg_id):
    """Isi lengkap satu pesan (dipakai tombol 'Lihat selengkapnya')."""
    base = acc.get("api") or API
    tok = token_for(acc["email"], acc["password"], base=base)
    detail = api("GET", "/messages/" + msg_id, token=tok, base=base)
    text = detail.get("text") or ""
    if not text.strip():
        body = detail.get("html")
        if isinstance(body, list):
            text = " ".join(str(x) for x in body)
        elif isinstance(body, str):
            text = body
        text = re.sub(r"<[^>]+>", " ", text)
        text = unescape(text)
        text = re.sub(r"[ \t]{2,}", " ", text)
    sender = detail.get("from") or {}
    return {
        "id": msg_id,
        "subject": detail.get("subject") or "(tanpa subjek)",
        "from": sender.get("address", "?"),
        "date": detail.get("createdAt") or "",
        "text": text.strip(),
        "links": [u for u in LINK_RE.findall(text) if any(k in u.lower() for k in VERIFY_HINT)],
    }


def scan(acc):
    """Ambil daftar pesan. Detail (isi link) cuma diambil kalau pesannya mirip verifikasi."""
    with _lock:
        cached = _scan_cache.get(acc["email"])
    if cached and time.time() - cached[0] < SCAN_TTL:
        return cached[1]

    base = acc.get("api") or API
    tok = token_for(acc["email"], acc["password"], base=base)
    try:
        listing = api("GET", "/messages", token=tok, base=base)
    except ApiError as exc:
        if "kedaluwarsa" not in str(exc):
            raise
        with _lock:
            _tokens.pop(acc["email"], None)
        save_tokens()
        tok = token_for(acc["email"], acc["password"], base=base)
        listing = api("GET", "/messages", token=tok, base=base)

    items = listing.get("hydra:member", []) if isinstance(listing, dict) else listing
    out = []
    for item in items:
        hint = ((item.get("subject") or "") + " " + (item.get("intro") or "")).lower()
        want_detail = any(k in hint for k in VERIFY_HINT) or len(items) <= 3
        links = []
        if want_detail:
            try:
                links = detail_links(tok, item["id"], base=base)
            except RateLimited:
                raise
            except Exception:
                links = []
        sender = item.get("from") or {}
        out.append(
            {
                "id": item["id"],
                "from": sender.get("address", "?"),
                "subject": item.get("subject") or "(tanpa subjek)",
                "date": item.get("createdAt") or "",
                "intro": (item.get("intro") or "")[:160],
                "links": links,
                "checked": want_detail,
            }
        )
    with _lock:
        _scan_cache[acc["email"]] = (time.time(), out)
    return out


# ---------- verifikasi link ----------
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(NoRedirect)


def safe_url(url):
    try:
        parts = urlparse(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname.lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        return False
    # hostname literal bisa menyembunyikan IP privat (mis. 127.0.0.1.nip.io), jadi resolve dulu
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for info in infos:
        raw = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            return False
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def hit(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with _opener.open(req, timeout=20) as resp:
            return resp.status, resp.headers.get("Location", ""), resp.read(4000).decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Location", ""), exc.read(4000).decode("utf-8", "ignore")


def load_signups():
    global _signups
    try:
        _signups = json.load(open(SIGNUPS, encoding="utf-8"))
    except Exception:
        _signups = {}


def save_signups():
    with _lock:
        snapshot = dict(_signups)
    tmp = SIGNUPS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, SIGNUPS)


def load_folders():
    global _folders
    try:
        data = json.load(open(FOLDERS, encoding="utf-8"))
        _folders = data if isinstance(data, list) else []
    except Exception:
        _folders = []


def save_folders():
    with _lock:
        snapshot = [dict(f, emails=list(f.get("emails", []))) for f in _folders]
    tmp = FOLDERS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, FOLDERS)


def save_state():
    with _lock:
        snapshot = dict(_verified)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE)


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "TempMailVerify/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code=200):
        self._send(code, json.dumps(payload, ensure_ascii=False))

    def do_GET(self):
        try:
            self._route()
        except Exception as exc:  # satu request gagal tidak boleh mematikan server
            try:
                self._json({"ok": False, "error": "server error: %s" % exc}, 500)
            except Exception:
                pass

    def _route(self):
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)

        if route == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if route == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if route == "/ping":
            self._json({"ok": True, "accounts": len(_accounts), "version": "1.1"})
            return
        if route == "/accounts":
            live = sorted({a["domain"] for a in _accounts if a.get("status") == "aktif"})
            self._json({"accounts": _accounts, "verified": _verified, "signups": _signups,
                        "liveDomains": live, "folders": _folders})
            return
        if route == "/folders":
            self._json({"ok": True, "folders": _folders})
            return
        if route == "/folder":
            action = (qs.get("action") or [""])[0]
            fid = (qs.get("id") or [""])[0]
            name = (qs.get("name") or [""])[0].strip()
            emails = [e for e in (qs.get("emails") or [""])[0].split(",") if e]
            known = {a["email"] for a in _accounts}
            emails = [e for e in emails if e in known]

            if action == "create":
                if not name:
                    self._json({"ok": False, "error": "nama folder kosong"}, 400)
                    return
                folder = {"id": os.urandom(3).hex(), "name": name[:40],
                          "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                          "emails": []}
                for e in emails:
                    if e not in folder["emails"]:
                        folder["emails"].append(e)
                # email yang dipindah keluar dari folder lain
                for other in _folders:
                    other["emails"] = [x for x in other.get("emails", []) if x not in folder["emails"]]
                _folders.append(folder)
                save_folders()
                self._json({"ok": True, "folder": folder, "folders": _folders})
                return

            target = next((f for f in _folders if f["id"] == fid), None)
            if not target:
                self._json({"ok": False, "error": "folder tidak dikenal"}, 404)
                return

            if action == "rename":
                if not name:
                    self._json({"ok": False, "error": "nama folder kosong"}, 400)
                    return
                target["name"] = name[:40]
            elif action == "delete":
                _folders.remove(target)
            elif action == "add":
                for other in _folders:
                    if other is not target:
                        other["emails"] = [x for x in other.get("emails", []) if x not in emails]
                for e in emails:
                    if e not in target["emails"]:
                        target["emails"].append(e)
            elif action == "remove":
                target["emails"] = [x for x in target.get("emails", []) if x not in emails]
            else:
                self._json({"ok": False, "error": "aksi tidak dikenal"}, 400)
                return
            save_folders()
            self._json({"ok": True, "folders": _folders})
            return
        if route == "/check":
            email = (qs.get("email") or [""])[0]
            acc = find_account(email)
            if not acc:
                self._json({"ok": False, "error": "akun tidak dikenal"}, 404)
                return
            try:
                self._json({"ok": True, "messages": scan(acc)})
            except RateLimited as exc:
                self._json({"ok": False, "rate": True, "error": str(exc)})
            except ApiError as exc:
                self._json({"ok": False, "error": str(exc)})
            return
        if route == "/message":
            email = (qs.get("email") or [""])[0]
            msg_id = (qs.get("id") or [""])[0]
            acc = find_account(email)
            if not acc or not msg_id:
                self._json({"ok": False, "error": "akun atau id pesan tidak dikenal"}, 404)
                return
            try:
                self._json({"ok": True, "message": message_full(acc, msg_id)})
            except RateLimited as exc:
                self._json({"ok": False, "rate": True, "error": str(exc)})
            except ApiError as exc:
                self._json({"ok": False, "error": str(exc)})
            return
        if route == "/scan":
            emails = [e for e in (qs.get("emails") or [""])[0].split(",") if e][:8]
            results = {}

            def one(email):
                acc = find_account(email)
                if not acc:
                    return email, {"ok": False, "error": "akun tidak dikenal"}
                try:
                    return email, {"ok": True, "messages": scan(acc)}
                except RateLimited as exc:
                    return email, {"ok": False, "rate": True, "error": str(exc)}
                except Exception as exc:
                    return email, {"ok": False, "error": str(exc)}

            if emails:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    for email, res in pool.map(one, emails):
                        results[email] = res
            self._json({"ok": True, "results": results})
            return
        if route == "/signup":
            email = (qs.get("email") or [""])[0]
            url = (qs.get("url") or [""])[0].strip()
            status = (qs.get("status") or [""])[0].strip()
            if not find_account(email):
                self._json({"ok": False, "error": "akun tidak dikenal"}, 404)
                return
            if url and not safe_url(url):
                self._json({"ok": False, "error": "URL tidak diizinkan"}, 400)
                return
            entry = _signups.get(email)
            if isinstance(entry, str):          # data lama: cuma URL
                entry = {"url": entry, "status": "menunggu"}
            entry = entry or {"url": "", "status": "belum"}
            if url:
                entry["url"] = url
                if entry.get("status") in ("belum", ""):
                    entry["status"] = "menunggu"
            if status in ("belum", "menunggu", "terdaftar"):
                entry["status"] = status
                entry["at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            if not entry.get("url") and entry.get("status") == "belum":
                _signups.pop(email, None)
            else:
                _signups[email] = entry
            save_signups()
            self._json({"ok": True, "signup": _signups.get(email)})
            return
        if route == "/verify":
            url = (qs.get("url") or [""])[0]
            email = (qs.get("email") or [""])[0]
            if not safe_url(url):
                self._json({"ok": False, "error": "URL tidak diizinkan"}, 400)
                return
            try:
                code, location, body = hit(url)
            except Exception as exc:
                self._json({"ok": False, "error": "gagal buka link: %s" % exc})
                return
            success = "verify=success" in location.lower() or "verify=success" in body.lower()
            if success and email:
                _verified[email] = {
                    "at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "location": location,
                }
                save_state()
            self._json({"ok": True, "success": success, "code": code, "location": location})
            return

        self._json({"ok": False, "error": "rute tidak ada"}, 404)


PAGE = r"""<!doctype html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Verifikasi Temp Email</title>
<style>
  :root{
    --bg:#0b0f14; --panel:#121821; --panel-2:#0e141c; --line:#1f2a37;
    --txt:#e6edf3; --mut:#8b98a9; --acc:#3fb950; --acc-dim:#1b3a24;
    --warn:#d29922; --bad:#f85149; --bad-dim:#3a1d1f; --radius:10px;
  }
  *{box-sizing:border-box}
  [hidden]{display:none!important}
  html,body{margin:0;background:var(--bg);color:var(--txt)}
  body{font:15px/1.5 ui-sans-serif,system-ui,"Segoe UI",Roboto,sans-serif;padding:20px 20px 60px}
  .mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:13.5px}
  header{position:relative;height:101px;padding:26px 18px 0 0}
  .brand{display:flex;gap:10px;align-items:flex-start}
  .brand svg{width:26px;height:26px;color:var(--acc);margin-top:-2px}
  h1{font-size:19px;line-height:23px;margin:0;letter-spacing:-.01em}
  .sub{color:var(--mut);font-size:13px;line-height:16px;margin-top:3px}
  .stats{position:absolute;top:30px;right:36px;display:flex;gap:8px}
  .stat{height:28px;display:flex;align-items:center;justify-content:space-between;
    gap:10px;padding:0 16px 0 14px;background:var(--panel);border:1px solid var(--line);
    border-radius:999px;font-size:12.5px;color:var(--mut);box-sizing:border-box}
  .stat b{color:var(--txt);font-weight:600}
  .stat.s-total,.stat.s-aktif{width:106px}
  .stat.s-sudah{width:166px}
  .toolbar{display:block}
  .tb-row1{display:flex;align-items:center;height:44px;gap:10px}
  .tb-row1 .chips{margin-left:162px;display:flex;gap:8px;align-self:flex-start;margin-top:2px}
  .tb-eye{width:168px;justify-content:center;padding:0}
  #eyePass{width:178px}
  #checkAll{margin-left:auto;width:120px;justify-content:center;padding:0}
  .tb-search{margin-top:15px;width:100%;height:44px;box-sizing:border-box;
    background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);
    color:var(--txt);padding:0 16px 0 55px;font-size:14px}
  .tb-search::placeholder{color:#64707f}
  input:focus-visible,button:focus-visible,a:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
  .chip{
    height:38px;border-radius:999px;border:1px solid var(--line);
    background:var(--panel);color:var(--mut);font-size:13px;cursor:pointer;padding:0;
    transition:background .15s,color .15s,border-color .15s
  }
  .chip[data-filter="all"]{width:72px}
  .chip[data-filter="aktif"]{width:110px}
  .chip[data-filter="pending"]{width:118px}
  .chip[data-filter="verified"]{width:118px}
  .chip:hover{color:var(--txt);border-color:#2c3a4b}
  .chip.is-on{background:var(--acc-dim);border-color:#2ea043;color:#b7f0c4}
  .btn{
    min-height:44px;padding:0 16px;border-radius:var(--radius);border:1px solid var(--line);
    background:var(--panel);color:var(--txt);font-size:14px;cursor:pointer;display:inline-flex;
    align-items:center;gap:7px;transition:background .15s,border-color .15s,transform .1s
  }
  .btn:hover{background:#182130;border-color:#2c3a4b}
  .btn:active{transform:translateY(1px)}
  .btn[disabled]{opacity:.5;cursor:not-allowed;transform:none}
  .btn-primary{background:#1f6f34;border-color:#2ea043;color:#eaffef;font-weight:600;font-size:13.5px}
  .btn-primary:hover{background:#268040}
  .btn-sm{height:34px;min-height:34px;padding:0 11px;font-size:12px;border-radius:8px}
  .btn svg{width:16px;height:16px;flex:0 0 auto}
  .btn[aria-pressed="true"]{background:var(--acc-dim);border-color:#2ea043;color:#b7f0c4}
  .btn .ico-off{display:none}
  .btn[aria-pressed="true"] .ico-on{display:none}
  .btn[aria-pressed="true"] .ico-off{display:block}
  .wrap{max-width:1216px;margin-inline:auto;padding:0 18px}
  .list{display:flex;flex-direction:column;gap:8px;margin-top:16px}
  .row{height:70px;background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}
  .row-main{display:grid;grid-template-columns:408px 250px 170px 84px 122px 90px;
    align-items:center;height:100%;padding:0 17px}
  .cell{min-width:0;display:flex;align-items:center}
  .c-email{padding-right:30px}
  .c-pass{padding-right:30px}
  .c-dom{padding-right:18px}
  .c-batch{padding-right:18px}
  .c-status{padding-right:44px}
  .label{display:none;color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
  .secret{display:flex;gap:0;align-items:center;min-width:0;width:100%}
  .secret .val{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
    color:var(--mut);letter-spacing:.04em}
  .secret .val.is-shown{color:var(--txt);letter-spacing:0}
  .btn-icon{width:36px;height:36px;min-width:36px;padding:0;justify-content:center;flex:0 0 auto}
  .btn-icon svg{width:15px;height:15px}
  .btn-copy{width:64px;min-width:64px;padding:0;justify-content:center;flex:0 0 auto;margin-left:12px}
  .txt-email{font-size:13.5px}
  .txt-pass{font-size:13.5px}
  .txt-dom{font-size:13.5px;color:var(--txt);width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .txt-batch{font-size:13px;color:var(--txt)}
  .tag{height:22px;display:inline-flex;align-items:center;justify-content:center;
    font-size:11.5px;border-radius:999px;border:1px solid transparent;white-space:nowrap;box-sizing:border-box}
  .tag.aktif,.tag.wait{width:78px;background:#2b2413;color:#f0d08a;border-color:#5c4a1c}
  .tag.ok{width:78px;background:var(--acc-dim);color:#9ff0b2;border-color:#2ea043}
  .tag.dicabut{width:100px;background:var(--bad-dim);color:#ffb3ae;border-color:#5d2b2b;font-size:10.5px}
  .tag.daftar{width:78px;background:#14263c;color:#9dc4ff;border-color:#2b4a6f}
  .signup-state{display:flex;align-items:center;gap:8px;margin-top:8px;font-size:12px;color:var(--mut)}
  .signup-state b{color:var(--txt);font-weight:600}
  .row-actions{display:flex;justify-content:flex-start}
  .row-actions .btn{width:90px;justify-content:center;padding:0;font-size:12px;white-space:nowrap}
  .item{display:flex;flex-direction:column}
  .signup{border-bottom:1px solid var(--line);padding-bottom:12px;margin-bottom:12px}
  .signup-head{font-size:12px;color:var(--mut);text-transform:uppercase;letter-spacing:.04em;margin-bottom:8px}
  .signup-row{display:flex;gap:8px;flex-wrap:wrap}
  .signup-url{flex:1 1 260px;height:34px;background:var(--panel);border:1px solid var(--line);
    border-radius:8px;color:var(--txt);padding:0 12px;font-size:13px;min-width:0}
  .signup-url::placeholder{color:#64707f}
  .signup-hint{color:var(--mut);font-size:12px;margin-top:8px;line-height:1.45}
  .panel{margin-top:8px;border:1px solid var(--line);border-radius:10px;
    background:var(--panel-2);padding:14px}
  .msg{border:1px solid var(--line);border-radius:8px;padding:12px;margin-bottom:10px;background:#0c1219}
  .msg:last-child{margin-bottom:0}
  .msg-top{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;align-items:baseline;margin-bottom:6px}
  .msg-sub{font-weight:600;font-size:14px}
  .msg-meta{color:var(--mut);font-size:12px}
  .msg-intro{color:var(--mut);font-size:12.5px;margin:4px 0 0}
  .msg-actions{display:flex;gap:8px;margin-top:10px}
  .msg-body{margin-top:10px;padding:12px 14px;background:#0e141c;border:1px solid var(--line);
    border-radius:8px;font-size:12.5px;line-height:1.6;color:#c9d6e4;white-space:pre-wrap;
    word-break:break-word;max-height:60vh;overflow:auto}
  .msg-body.err{color:#ffb3ae;border-color:#5d2b2b;background:var(--bad-dim)}
  .link-box{margin-top:10px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
  .link-url{color:#7fb2ff;font-size:12px;word-break:break-all;flex:1 1 100%;opacity:.8}
  .empty{color:var(--mut);font-size:13.5px;padding:6px 2px}
  .offline{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;
    background:var(--bad-dim);border:1px solid #5d2b2b;color:#ffd9d6;border-radius:var(--radius);
    padding:12px 14px;margin-bottom:12px;font-size:13.5px}
  .offline[hidden]{display:none}
  .toast{position:fixed;right:18px;bottom:18px;display:flex;flex-direction:column;gap:8px;z-index:20;max-width:min(380px,90vw)}
  .toast div{background:#16202c;border:1px solid var(--line);border-left:3px solid var(--acc);border-radius:8px;
    padding:10px 14px;font-size:13px;box-shadow:0 8px 24px rgba(0,0,0,.45)}
  .toast div.err{border-left-color:var(--bad)}
  .sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
  @media (pointer:coarse){.btn-icon{min-height:44px;min-width:44px}}
  @media (max-width:1279px){
    header{height:auto;padding:20px 0 0}
    .stats{position:static;margin-top:12px;justify-content:flex-start}
    .tb-row1{height:auto;flex-wrap:wrap;gap:8px;row-gap:8px}
    .tb-row1 .chips{margin-left:0;margin-top:0}
    .tb-eye,#eyePass{width:auto;padding:0 14px}
    #checkAll{margin-left:0}
    .tb-search{margin-top:10px}
    .list{margin-top:12px}
    .row{height:auto;min-height:70px}
    /* kolom domain disembunyikan supaya email & password tidak terpotong */
    .c-dom{display:none}
    .row-main{grid-template-columns:minmax(0,1fr) 232px 66px 104px 90px;padding:0 14px}
    .row-main .cell{padding-right:12px}
    .row-main .c-status{padding-right:24px}
    .row-main .row-actions{padding-right:0}
  }
  @media (max-width:900px){
    .row-main{grid-template-columns:1fr 1fr;gap:10px 12px;padding:12px 14px}
    .row-main .cell{padding-right:0}
    .row-actions{grid-column:1/-1;justify-content:flex-start}
    .label{display:block}
    .secret{flex-wrap:wrap;row-gap:8px}
    .secret .val{flex:1 1 100%;white-space:normal;word-break:break-all}
    .btn-copy{margin-left:0}
  }
  .row{transition:border-color .18s ease,box-shadow .18s ease,transform .18s ease}
  .row:hover{border-color:#2c3a4b;box-shadow:0 2px 14px rgba(0,0,0,.28);transform:translateY(-1px)}
  .row:active{transform:translateY(0)}
  .val .ch{display:inline-block;will-change:transform,opacity}
  @media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
  .inbox-bar{display:flex;align-items:center;justify-content:space-between;gap:10px;
    margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
  .inbox-meta{font-size:12px;color:var(--mut)}
  .inbox-acts{display:flex;gap:8px;flex-shrink:0}
  .foldbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:18px 0 14px}
  .fold-menu-wrap{position:relative}
  .fold-menu{position:absolute;z-index:30;top:42px;left:0;min-width:250px;max-height:320px;overflow:auto;
    background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:6px;
    box-shadow:0 12px 28px rgba(0,0,0,.45)}
  .fold-item{display:flex;width:100%;align-items:center;justify-content:space-between;gap:12px;
    padding:8px 10px;border:0;border-radius:8px;background:none;color:var(--txt);font-size:13px;
    cursor:pointer;text-align:left}
  .fold-item:hover,.fold-item.on{background:#182130}
  .fold-item .n{color:var(--mut);font-size:11.5px}
  .fold-empty{padding:10px;color:var(--mut);font-size:12.5px;line-height:1.5}
  .fold-current{display:inline-flex;align-items:center;gap:8px;font-size:12.5px;color:#b7f0c4;
    background:var(--acc-dim);border:1px solid #2ea043;border-radius:999px;padding:4px 12px;
    transform-origin:left center;will-change:transform,opacity}
  .fold-open{background:none;border:0;color:inherit;font:inherit;cursor:pointer;padding:0}
  .fold-current .fold-act{color:#9ff0b2}
  .pick-form{display:inline-flex;align-items:center;gap:8px}
  .pick-close{margin-left:auto}
  .cell-prefix{flex:0 0 0;width:0;overflow:hidden;display:inline-flex;align-items:center;justify-content:center}
  .list.pick-mode .cell-prefix,.list.folder-mode .cell-prefix{flex:0 0 24px;width:24px;margin-right:8px;overflow:visible}
  .list.folder-mode .row-main{grid-template-columns:minmax(0,1fr) 220px 140px 68px 100px 196px}
  .list.folder-mode .row-actions{justify-content:flex-end;gap:8px}
  .list.folder-mode .row-actions .btn{width:auto;min-width:84px;padding:0 12px;white-space:nowrap}
  @media (max-width:1240px){
    .list.folder-mode .row-main{grid-template-columns:minmax(0,1fr) 200px 56px 88px 184px}
    .list.folder-mode .row-actions .btn{min-width:80px;padding:0 10px;font-size:11.5px;white-space:nowrap}
  }
  @media (max-width:720px){
    .list.folder-mode .row-main{grid-template-columns:1fr 1fr;gap:10px 12px;padding:12px 14px}
    .list.folder-mode .row-actions{grid-column:1/-1;justify-content:flex-start}
  }
  .fold-tab{display:inline-flex;align-items:center;gap:8px;height:36px;padding:0 14px;
    border:1px solid var(--line);border-radius:999px;background:var(--panel);color:var(--txt);
    font-size:13px;cursor:pointer;transition:background .15s,border-color .15s}
  .fold-tab:hover{background:#182130;border-color:#2c3a4b}
  .fold-tab.on{border-color:#2ea043;background:var(--acc-dim);color:#b7f0c4}
  .fold-tab .n{color:var(--mut);font-size:11.5px}
  .fold-tab.on .n{color:#9ff0b2}
  .fold-act{background:none;border:0;color:var(--mut);font-size:12px;cursor:pointer;padding:2px 4px}
  .fold-act:hover{color:var(--txt)}
  .pickbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin:0 0 14px;padding:10px 12px;
    border:1px solid #2b4a6f;background:#14263c;border-radius:10px}
  .pick-count{font-size:12.5px;color:#9dc4ff}
  .pick-name{height:34px;min-width:180px;flex:0 1 220px;padding:0 10px;border-radius:8px;
    border:1px solid var(--line);background:var(--panel-2);color:var(--txt);font-size:13px}
  .pick-sep{font-size:12px;color:var(--mut)}
  .pick-sel{height:34px;padding:0 8px;border-radius:8px;border:1px solid var(--line);
    background:var(--panel-2);color:var(--txt);font-size:13px}
  .email-line{display:flex;align-items:center;gap:0;min-width:0;width:100%}
  .email-line .secret{flex:1 1 auto;min-width:0}
  .pick-box{width:16px;height:16px;flex:0 0 16px;accent-color:#2ea043;cursor:pointer}
  .num-badge{flex:0 0 auto;min-width:22px;height:22px;padding:0 6px;border-radius:6px;
    display:inline-flex;align-items:center;justify-content:center;background:#182130;
    border:1px solid var(--line);color:var(--mut);font-size:11.5px;font-variant-numeric:tabular-nums}
</style>
</head>
<body>
<div class="wrap">
<header>
  <div class="brand">
    <div>
      <h1>Verifikasi Temp Email</h1>
      <div class="sub" id="sub">Memuat akun…</div>
    </div>
  </div>
  <div class="stats">
    <div class="stat s-total"><span>Total</span> <b id="sTotal">0</b></div>
    <div class="stat s-aktif"><span>Aktif</span> <b id="sAktif">0</b></div>
    <div class="stat s-sudah"><span>Sudah verified</span> <b id="sVer">0</b></div>
  </div>
</header>

<div class="offline" id="offline" hidden>
  <span>Server lokal tidak merespons. Tutup jendela hitam, lalu jalankan <b>Verifikasi Email.bat</b> lagi.</span>
  <button class="btn btn-sm" id="retryBtn">Coba sambung ulang</button>
</div>

<div class="toolbar">
  <div class="tb-row1">
    <button class="btn tb-eye" id="eyeEmail" aria-pressed="false" title="Tampilkan semua email">
      <span class="ico"></span><span class="txt">Lihat semua email</span>
    </button>
    <button class="btn tb-eye" id="eyePass" aria-pressed="false" title="Tampilkan semua password">
      <span class="ico"></span><span class="txt">Lihat semua password</span>
    </button>
    <div class="chips" role="group" aria-label="Filter akun">
      <button class="chip is-on" data-filter="all">Semua</button>
      <button class="chip" data-filter="aktif">Domain aktif</button>
      <button class="chip" data-filter="pending">Belum verified</button>
      <button class="chip" data-filter="verified">Sudah verified</button>
    </div>
    <button class="btn btn-primary" id="checkAll">Cek semua</button>
  </div>
  <input id="q" class="tb-search" type="search" placeholder="Cari email atau domain" aria-label="Cari email atau domain" autocomplete="off">
</div>

<div id="live" class="sr-only" aria-live="polite"></div>

<div class="foldbar">
  <button class="btn btn-sm btn-primary" id="mkToggle" aria-expanded="false">Buat Folder</button>
  <button class="btn btn-sm" id="pickToggle" aria-pressed="false">Pilih Email</button>
  <button class="fold-tab" id="dashTab" data-folder="all" aria-selected="true">Dashboard <span class="n" id="dashCount">0</span></button>
  <span class="fold-menu-wrap">
    <button class="fold-tab" id="foldToggle" aria-expanded="false" aria-controls="foldMenu">Folder <span class="n" id="foldCount">0</span></button>
    <div class="fold-menu" id="foldMenu" hidden role="menu" aria-label="Daftar folder"></div>
  </span>
  <span class="fold-current" id="foldCurrent" hidden></span>
</div>

<div class="pickbar" id="pickbar" hidden>
  <span class="pick-count" id="pickCount">0 dipilih</span>
  <span class="pick-form">
    <input class="pick-name" id="folderName" type="text" maxlength="40" placeholder="Nama folder baru" aria-label="Nama folder baru">
    <button class="btn btn-sm btn-primary" id="mkFolder">Simpan</button>
  </span>
  <span class="pick-form pick-move">
    <select class="pick-sel" id="moveSel" aria-label="Folder tujuan"></select>
    <button class="btn btn-sm" id="moveBtn">Masukkan</button>
  </span>
  <button class="btn btn-sm" id="clearSel">Batal</button>
  <button class="btn btn-sm pick-close" id="pickClose">Tutup</button>
</div>

<div class="list" id="list"></div>
</div>
<div class="toast" id="toast" aria-live="polite"></div>

<script>
const S = {
  accounts: [], verified: {}, liveDomains: [], filter: 'all', q: '',
  inbox: {}, signups: {}, busy: false, showAll: {email: false, pass: false}, override: new Map(), open: new Set(), anim: null, animCell: null, full: new Map(),
  folders: [], view: {type: 'all', id: ''}, sel: new Set(), foldOpen: false, pickOpen: false,
  pickActive: false, lastFolder: '', chipHidden: false
};

const el = (id) => document.getElementById(id);
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// --- gerak: panel meluncur + smooth scroll (WAAPI, tanpa library) ---
const REDUCE = window.matchMedia('(prefers-reduced-motion: reduce)');
const EASE_OUT = 'cubic-bezier(.22,1,.36,1)';
const EASE_IN = 'cubic-bezier(.4,0,1,1)';

function panelOf(email) {
  return document.querySelector(`[data-panel="${CSS.escape(email)}"]`);
}

function slideOpen(email) {
  const panel = panelOf(email);
  if (!panel) return;
  if (REDUCE.matches) return;
  const h = panel.scrollHeight;
  panel.style.overflow = 'hidden';
  const anim = panel.animate(
    [{height: '0px', opacity: 0}, {height: h + 'px', opacity: 1}],
    {duration: 320, easing: EASE_OUT}
  );
  anim.onfinish = () => {
    panel.style.overflow = '';
    panel.style.height = '';
    panel.style.opacity = '';
  };
}

function slideClose(email, done) {
  const panel = panelOf(email);
  if (!panel || REDUCE.matches) { done(); return; }
  const h = panel.scrollHeight;
  panel.style.overflow = 'hidden';
  const anim = panel.animate(
    [{height: h + 'px', opacity: 1}, {height: '0px', opacity: 0}],
    {duration: 220, easing: EASE_IN}
  );
  anim.onfinish = done;
}

function closeInbox(email) {
  if (!S.open.has(email)) return;
  slideClose(email, () => { S.open.delete(email); render(); });
}

// --- animasi huruf demi huruf saat mata email/password diklik ---
function charReveal(el, dir) {
  if (!el || REDUCE.matches) return;
  const text = el.textContent;
  if (!text || text.length > 64) return;
  el.textContent = '';
  const frag = document.createDocumentFragment();
  const chars = [];
  for (const ch of text) {
    const span = document.createElement('span');
    span.className = 'ch';
    span.textContent = ch === ' ' ? '\u00A0' : ch;
    frag.appendChild(span);
    chars.push(span);
  }
  el.appendChild(frag);
  const last = chars.length - 1;
  chars.forEach((span, i) => {
    const step = dir === 'close' ? last - i : i;   // buka: kiri→kanan, tutup: kanan→kiri
    span.animate(
      [{opacity: 0, transform: 'translateY(5px) scale(.92)'},
       {opacity: 1, transform: 'none'}],
      {duration: 190, delay: Math.min(step * 14, 260), easing: EASE_OUT, fill: 'both'}
    );
  });
}

const EYE_ON = `<svg class="ico-on" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" aria-hidden="true"><path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="2.7"/></svg>`;
const EYE_OFF = `<svg class="ico-off" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" aria-hidden="true"><path d="M2 12s3.6-6.5 10-6.5c1.7 0 3.2.4 4.5 1M22 12s-3.6 6.5-10 6.5c-1.7 0-3.2-.4-4.5-1"/><path d="m3 3 18 18"/></svg>`;
const ICON_EYE = EYE_ON + EYE_OFF;

function maskEmail(email) {
  const at = email.indexOf('@');
  const local = email.slice(0, at);
  const dom = email.slice(at + 1);
  return local.slice(0, 2) + '•'.repeat(Math.max(local.length - 2, 3)) + '@' + '•'.repeat(Math.max(dom.length, 7));
}

function isShown(kind, email) {
  const key = kind + ':' + email;
  return S.override.has(key) ? S.override.get(key) : S.showAll[kind];
}

function setOffline(on) { el('offline').hidden = !on; }

function toast(text, isErr) {
  const box = el('toast');
  const item = document.createElement('div');
  item.textContent = text;
  if (isErr) item.className = 'err';
  box.appendChild(item);
  setTimeout(() => item.remove(), 4600);
}

function say(text) { el('live').textContent = text; }

async function apiGet(url) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 60000);
  try {
    const res = await fetch(url, {signal: ctl.signal});
    const data = await res.json();
    setOffline(false);
    return data;
  } finally {
    clearTimeout(timer);
  }
}

async function apiRetry(url) {
  try {
    return await apiGet(url);
  } catch (e) {
    await sleep(1400);
    return await apiGet(url);
  }
}

async function copy(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    toast(label + ' disalin');
    return;
  } catch (e) {
    // clipboard API bisa ditolak (izin/konteks); pakai cara lama sebagai cadangan
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.cssText = 'position:fixed;top:-1000px;opacity:0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  ta.remove();
  toast(ok ? label + ' disalin' : 'Gagal menyalin. Salin manual: ' + text, !ok);
}

function toggleRow(btn) {
  const span = btn.parentElement.querySelector('.val');
  const kind = span.dataset.kind;
  const email = span.dataset.email;
  S.override.set(kind + ':' + email, !isShown(kind, email));
  S.animCell = {kind, email, dir: S.override.get(kind + ':' + email) ? 'open' : 'close'};
  render();
}

function toggleAll(kind) {
  S.showAll[kind] = !S.showAll[kind];
  S.override.clear();
  const btn = el(kind === 'email' ? 'eyeEmail' : 'eyePass');
  const on = S.showAll[kind];
  btn.setAttribute('aria-pressed', on ? 'true' : 'false');
  btn.title = (on ? 'Sembunyikan' : 'Tampilkan') + ' semua ' + kind;
  btn.querySelector('.txt').textContent = (on ? 'Sembunyikan' : 'Lihat') + ' semua ' + kind;
  btn.querySelector('.ico').innerHTML = on ? EYE_OFF : EYE_ON;
  render();
  say(on ? 'Semua ' + kind + ' ditampilkan' : 'Semua ' + kind + ' disembunyikan');
}

function signupOf(email) {
  const v = S.signups[email];
  if (!v) return {url: '', status: 'belum'};
  if (typeof v === 'string') return {url: v, status: 'menunggu'};
  return {url: v.url || '', status: v.status || 'belum'};
}

function folderOf(email) {
  return S.folders.find(f => f.emails.includes(email));
}

function currentFolder() {
  return S.view.type === 'folder' ? S.folders.find(f => f.id === S.view.id) : null;
}

function visible() {
  const q = S.q.trim().toLowerCase();
  const folder = currentFolder();
  const rows = S.accounts.filter(a => {
    if (folder) {
      if (!folder.emails.includes(a.email)) return false;
    } else if (folderOf(a.email)) {
      return false;                        // sudah dikemas: hilang dari dashboard
    }
    if (q && !a.email.toLowerCase().includes(q) && !a.domain.includes(q)) return false;
    if (S.filter === 'aktif' && a.status !== 'aktif') return false;
    if (S.filter === 'pending' && S.verified[a.email]) return false;
    if (S.filter === 'verified' && !S.verified[a.email]) return false;
    return true;
  });
  if (folder) {
    rows.sort((x, y) => folder.emails.indexOf(x.email) - folder.emails.indexOf(y.email));
  }
  return rows;
}

function escapeHTML(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function msgHTML(m, email) {
  const links = m.links && m.links.length
    ? m.links.map(u => `
      <div class="link-box">
        <button class="btn btn-sm btn-primary" data-verify="${encodeURIComponent(u)}" data-email="${email}">Verify</button>
        <a class="btn btn-sm" href="${u}" target="_blank" rel="noopener">Buka link</a>
        <div class="link-url mono">${escapeHTML(u)}</div>
      </div>`).join('')
    : (m.checked ? '<div class="empty">Tidak ada link verifikasi di pesan ini.</div>'
                 : '<div class="empty">Link belum diambil. Klik Cek inbox di baris ini untuk ambil detail.</div>');
  const key = email + '|' + m.id;
  const full = S.full.get(key);
  const body = full
    ? (full.error
        ? `<div class="msg-body err">${escapeHTML(full.error)}</div>`
        : `<div class="msg-body mono">${escapeHTML(full.text || '(isi pesan kosong)')}</div>`)
    : '';
  return `<div class="msg">
    <div class="msg-top">
      <div class="msg-sub">${escapeHTML(m.subject)}</div>
      <div class="msg-meta">${escapeHTML(m.from)}${m.date ? ' · ' + m.date.slice(0, 16).replace('T', ' ') : ''}</div>
    </div>
    ${m.intro ? `<p class="msg-intro">${escapeHTML(m.intro)}</p>` : ''}
    <div class="msg-actions">
      <button class="btn btn-sm" data-full="${m.id}" data-email="${email}" aria-expanded="${full ? 'true' : 'false'}"
        aria-label="${full ? 'Sembunyikan' : 'Lihat'} isi lengkap pesan ${escapeHTML(m.subject)}">
        ${full ? 'Sembunyikan isi' : 'Lihat selengkapnya'}</button>
    </div>
    ${body}
    ${links}
  </div>`;
}

function secretCell(kind, email, value) {
  const shown = isShown(kind, email);
  const mask = kind === 'email' ? maskEmail(email) : '••••••••••••';
  const label = kind === 'email' ? 'email' : 'password';
  const judul = kind === 'email' ? 'Email' : 'Password';
  return `<div class="secret">
      <span class="val mono ${kind === 'email' ? 'txt-email' : 'txt-pass'} ${shown ? 'is-shown' : ''}" data-kind="${kind}" data-email="${email}">${escapeHTML(shown ? value : mask)}</span>
      <button class="btn btn-sm btn-icon" data-reveal aria-pressed="${shown ? 'true' : 'false'}"
        aria-label="${shown ? 'Sembunyikan' : 'Tampilkan'} ${label} ${email}"
        title="${shown ? 'Sembunyikan' : 'Tampilkan'} ${label}">${ICON_EYE}</button>
      <button class="btn btn-sm btn-copy" data-copy="${value}" data-label="${judul}"
        aria-label="Salin ${label} ${email}" title="Salin ${label}">Copy</button>
    </div>`;
}

function render() {
  const rows = visible();
  el('list').className = 'list' + (currentFolder() ? ' folder-mode' : (S.pickActive ? ' pick-mode' : ''));
  el('list').innerHTML = rows.map((a, idx) => {
    const ver = S.verified[a.email];
    const inbox = S.inbox[a.email];
    const su = signupOf(a.email);
    const isOpen = S.open.has(a.email);
    const panel = (isOpen && inbox !== undefined) ? `<div class="panel" data-panel="${a.email}">
      <div class="signup">
        <div class="signup-head">Daftar ke situs</div>
        <div class="signup-row">
          <input class="signup-url" type="url" placeholder="https://situs.com/register"
            value="${escapeHTML(su.url)}" aria-label="URL pendaftaran untuk ${a.email}">
          <button class="btn btn-sm btn-primary" data-signup="${a.email}">Buka &amp; salin email</button>
          <button class="btn btn-sm" data-copypass="${a.email}">Salin password</button>
        </div>
        <div class="signup-state">
          Status: <b>${su.status === 'terdaftar' ? 'terdaftar' : (su.status === 'menunggu' ? 'menunggu submit' : 'belum daftar')}</b>
          ${su.status !== 'terdaftar' ? `<button class="btn btn-sm" data-mark="${a.email}" data-to="terdaftar">Tandai terdaftar</button>` : ''}
          ${su.status !== 'belum' ? `<button class="btn btn-sm" data-mark="${a.email}" data-to="belum">Reset</button>` : ''}
        </div>
        <div class="signup-hint">Klik "Buka &amp; salin email": situs terbuka dan email tersalin. Isi password lewat
          "Salin password", submit form-nya sendiri. Setelah akun jadi, klik "Tandai terdaftar" supaya statusnya
          tersimpan. Panel ini memantau inbox tiap 10 detik selama 2 menit dan memunculkan tombol Verify begitu
          email verifikasi masuk.</div>
      </div>
      <div class="inbox-bar">
        <span class="inbox-meta">${inbox.at ? 'Diperbarui ' + inbox.at : 'Inbox'}</span>
        <span class="inbox-acts">
          <button class="btn btn-sm" data-refresh="${a.email}">Refresh inbox</button>
          <button class="btn btn-sm" data-close="${a.email}" aria-label="Tutup inbox ${a.email}">Tutup</button>
        </span>
      </div>
      ${inbox.error ? `<div class="empty">${escapeHTML(inbox.error)}</div>` : (inbox.messages.length
        ? inbox.messages.map(m => msgHTML(m, a.email)).join('')
        : '<div class="empty">Inbox kosong. Email verifikasi belum masuk.</div>')}
    </div>` : '';
    const badge = ver
      ? `<span class="tag ok" title="${ver.at || ''}">Verified</span>`
      : (a.status !== 'aktif'
          ? '<span class="tag dicabut">Domain dicabut</span>'
          : (su.status === 'terdaftar'
              ? `<span class="tag daftar" title="${su.at || ''}">Terdaftar</span>`
              : '<span class="tag wait">Belum</span>'));
    return `<div class="item">
      <div class="row">
        <div class="row-main">
          <div class="cell c-email"><div class="label">Email</div>
            <div class="email-line">
              <span class="cell-prefix">${currentFolder()
                ? `<span class="num-badge" title="Nomor urut di folder">${idx + 1}</span>`
                : (S.pickActive ? `<input class="pick-box" type="checkbox" data-pick="${a.email}"
                     ${S.sel.has(a.email) ? 'checked' : ''} aria-label="Pilih ${a.email}">` : '')}</span>
              ${secretCell('email', a.email, a.email)}
            </div>
          </div>
          <div class="cell c-pass"><div class="label">Password</div>
            <div class="email-line"><span class="cell-prefix" aria-hidden="true"></span>${secretCell('pass', a.email, a.password)}</div>
          </div>
          <div class="cell c-dom"><div class="label">Domain</div><div class="txt-dom mono">${a.domain}</div></div>
          <div class="cell c-batch"><div class="label">Batch</div><div class="txt-batch">${a.batch}</div></div>
          <div class="cell c-status"><div class="label">Status</div>${badge}</div>
          <div class="row-actions">
            <button class="btn btn-sm" data-check="${a.email}" aria-expanded="${isOpen}">${isOpen ? 'Tutup' : 'Cek inbox'}</button>
            ${currentFolder() ? `<button class="btn btn-sm" data-fremove="${a.email}" title="Keluarkan dari folder">Keluar</button>` : ''}
          </div>
        </div>
      </div>
      ${panel}
    </div>`;
  }).join('') || (currentFolder()
    ? `<div class="empty">Folder "${escapeHTML(currentFolder().name)}" masih kosong. Buka Dashboard, klik <b>Pilih Email</b>, centang emailnya, lalu <b>Masukkan</b> ke folder ini.</div>`
    : (S.q || S.filter !== 'all'
        ? '<div class="empty">Tidak ada akun yang cocok dengan pencarian atau filter ini.</div>'
        : '<div class="empty">Semua email sudah masuk folder. Buka menu <b>Folder</b> untuk melihatnya.</div>'));

  renderFolders();
  updatePickbar();
  el('sTotal').textContent = S.accounts.length;
  el('sAktif').textContent = S.accounts.filter(a => a.status === 'aktif').length;
  el('sVer').textContent = Object.keys(S.verified).length;

  if (S.anim) {
    const target = S.anim;
    S.anim = null;
    const panel = panelOf(target);
    // kunci tinggi 0 SEBELUM frame berikutnya, biar baris tidak "kaget" lalu balik lagi
    if (panel && !REDUCE.matches) {
      panel.style.height = '0px';
      panel.style.overflow = 'hidden';
      panel.style.opacity = '0';
    }
    requestAnimationFrame(() => slideOpen(target));
  }
  if (S.animCell) {
    const cell = S.animCell;
    S.animCell = null;
    const span = document.querySelector(`.val[data-kind="${cell.kind}"][data-email="${CSS.escape(cell.email)}"]`);
    if (span) requestAnimationFrame(() => charReveal(span, cell.dir));
  }
}

function renderFolders() {
  const inFolder = new Set(S.folders.flatMap(f => f.emails));
  el('dashCount').textContent = S.accounts.filter(a => !inFolder.has(a.email)).length;
  el('foldCount').textContent = S.folders.length;
  el('dashTab').classList.toggle('on', S.view.type === 'all');
  el('dashTab').setAttribute('aria-selected', String(S.view.type === 'all'));

  const f = currentFolder();
  el('foldToggle').classList.toggle('on', !!f);
  el('foldToggle').setAttribute('aria-expanded', String(S.foldOpen));
  const menu = el('foldMenu');
  menu.hidden = !S.foldOpen;
  menu.innerHTML = S.folders.length
    ? S.folders.map(x => `<button class="fold-item ${f && f.id === x.id ? 'on' : ''}" data-folder="${x.id}">
         <span>${escapeHTML(x.name)}</span><span class="n">${x.emails.length}</span></button>`).join('')
    : '<div class="fold-empty">Belum ada folder. Klik <b>Pilih Email</b>, centang beberapa email, lalu <b>Buat Folder</b>.</div>';

  el('mkToggle').setAttribute('aria-expanded', String(S.pickOpen));
  const pickBtn = el('pickToggle');
  pickBtn.hidden = !!f;
  pickBtn.setAttribute('aria-pressed', String(S.pickActive));
  pickBtn.classList.toggle('btn-primary', S.pickActive);
  pickBtn.textContent = S.pickActive ? 'Selesai Pilih' : 'Pilih Email';

  renderChip(S.chipHidden ? null : (S.folders.find(x => x.id === S.lastFolder) || f));
}

function renderChip(f) {
  const chip = el('foldCurrent');
  if (f) {
    chip.innerHTML = `<button class="fold-open" data-folder="${f.id}" title="Buka folder ${escapeHTML(f.name)}">${escapeHTML(f.name)}</button>
      <button class="fold-act" data-frename="${f.id}">Ganti nama</button>
      <button class="fold-act" data-fdel="${f.id}">Hapus</button>
      <button class="fold-act chip-close" data-chipclose="1" title="Tutup status folder">Tutup</button>`;
    if (chip.hidden) {
      chip.hidden = false;
      if (!REDUCE.matches) chip.animate(
        [{transform: 'translateX(-12px) scale(.94)', opacity: 0},
         {transform: 'translateX(0) scale(1)', opacity: 1}],
        {duration: 240, easing: EASE_OUT});
    }
  } else if (!chip.hidden) {
    if (REDUCE.matches) { chip.hidden = true; return; }
    const anim = chip.animate(
      [{transform: 'translateX(0) scale(1)', opacity: 1},
       {transform: 'translateX(-12px) scale(.94)', opacity: 0}],
      {duration: 180, easing: EASE_IN});
    anim.onfinish = () => { chip.hidden = true; };
  }
}

// buka = muncul dari kiri ke kanan, tutup = menyusut ke kanan (RTL)
// buka: muncul dari kiri ke kanan. tutup: bergerak dari kanan ke kiri.
function animateForm(node, open) {
  if (!node) return null;
  if (REDUCE.matches) return null;
  const hidden = {clipPath: 'inset(0 100% 0 0)', transform: 'translateX(-10px)', opacity: 0.35};
  const shown = {clipPath: 'inset(0 0 0 0)', transform: 'translateX(0)', opacity: 1};
  return node.animate(open ? [hidden, shown] : [shown, hidden],
    {duration: 220, easing: open ? EASE_OUT : EASE_IN});
}

function updatePickbar() {
  const bar = el('pickbar');
  if (!bar) return;
  const want = S.pickOpen;
  if (want && bar.hidden) {
    bar.hidden = false;
    animateForm(bar, true);
  } else if (!want && !bar.hidden) {
    const anim = animateForm(bar, false);
    if (anim) anim.onfinish = () => { bar.hidden = true; };
    else bar.hidden = true;
  }
  el('mkToggle').setAttribute('aria-expanded', String(want));
  if (!want) return;

  el('pickCount').textContent = S.sel.size + ' dipilih';
  const sel = el('moveSel');
  const prev = sel.value;
  sel.innerHTML = S.folders.length
    ? S.folders.map(f => `<option value="${f.id}">${escapeHTML(f.name)}</option>`).join('')
    : '<option value="">(belum ada folder)</option>';
  if (prev && S.folders.some(f => f.id === prev)) sel.value = prev;
  el('moveBtn').disabled = !S.folders.length;
}

async function folderApi(params) {
  const qs = Object.entries(params).map(([k, v]) => k + '=' + encodeURIComponent(v)).join('&');
  try {
    const data = await apiRetry('/folder?' + qs);
    if (!data.ok) { toast(data.error || 'Gagal menyimpan folder', true); return null; }
    S.folders = data.folders || [];
    return data;
  } catch (e) {
    setOffline(true);
    toast('Server lokal tidak merespons', true);
    return null;
  }
}

async function buatFolder() {
  const name = el('folderName').value.trim();
  if (!name) { toast('Isi nama folder dulu', true); el('folderName').focus(); return; }
  const emails = [...S.sel].join(',');
  const data = await folderApi({action: 'create', name, emails});
  if (data) {
    S.sel.clear();
    S.pickOpen = false;
    S.pickActive = false;
    S.chipHidden = false;
    el('folderName').value = '';
    if (data.folder) { S.view = {type: 'folder', id: data.folder.id}; S.lastFolder = data.folder.id; }
    toast('Folder "' + name + '" dibuat' + (emails ? ' dengan ' + emails.split(',').length + ' email' : ''));
    render();
  }
}

async function masukkanKeFolder() {
  const id = el('moveSel').value;
  if (!id) { toast('Belum ada folder tujuan', true); return; }
  const emails = [...S.sel].join(',');
  if (await folderApi({action: 'add', id, emails})) {
    S.sel.clear();
    S.pickActive = false;
    S.pickOpen = false;
    S.lastFolder = id;
    S.chipHidden = false;
    toast(emails.split(',').length + ' email dimasukkan ke folder');
    render();
  }
}

async function keluarkan(email) {
  const folder = currentFolder();
  if (!folder) return;
  if (!confirm('Apakah anda yakin ingin mengeluarkan email ini dari folder?')) return;
  if (await folderApi({action: 'remove', id: folder.id, emails: email})) {
    toast('Dikeluarkan dari folder: ' + email);
    render();
  }
}

async function hapusFolder(id) {
  const f = S.folders.find(x => x.id === id);
  if (!f) return;
  if (!confirm('Hapus folder "' + f.name + '"? ' + f.emails.length + ' email balik ke dashboard.')) return;
  if (await folderApi({action: 'delete', id})) {
    if (S.view.type === 'folder' && S.view.id === id) S.view = {type: 'all', id: ''};
    if (S.lastFolder === id) S.lastFolder = '';
    toast('Folder dihapus');
    render();
  }
}

async function gantiNamaFolder(id) {
  const f = S.folders.find(x => x.id === id);
  if (!f) return;
  const name = prompt('Nama baru untuk folder ini:', f.name);
  if (name === null) return;
  if (!name.trim()) { toast('Nama tidak boleh kosong', true); return; }
  if (await folderApi({action: 'rename', id, name: name.trim()})) {
    toast('Nama folder diperbarui');
    render();
  }
}

async function loadFull(email, id, btn) {
  const key = email + '|' + id;
  if (S.full.has(key)) { S.full.delete(key); render(); return; }
  if (btn) { btn.disabled = true; btn.textContent = 'Memuat…'; }
  try {
    const data = await apiRetry('/message?email=' + encodeURIComponent(email) + '&id=' + encodeURIComponent(id));
    if (!data.ok) S.full.set(key, {error: data.error || 'Gagal mengambil isi pesan'});
    else S.full.set(key, data.message);
  } catch (e) {
    setOffline(true);
    S.full.set(key, {error: 'Server lokal tidak merespons. Jalankan Verifikasi Email.bat lagi.'});
  } finally {
    render();
  }
}

async function checkInbox(email, quiet) {
  const btn = document.querySelector(`[data-check="${email}"]`);
  const stamp = new Date().toLocaleTimeString('id-ID', {hour: '2-digit', minute: '2-digit', second: '2-digit'});
  if (!quiet) { S.open.add(email); S.anim = email; }
  if (btn) { btn.disabled = true; btn.textContent = 'Memuat…'; }
  try {
    const data = await apiRetry('/check?email=' + encodeURIComponent(email));
    if (!data.ok) {
      S.inbox[email] = {error: data.error || 'gagal', messages: [], at: stamp};
      if (!quiet) toast('Gagal cek ' + email + ': ' + (data.error || '?'), true);
    } else {
      S.inbox[email] = {messages: data.messages, at: stamp};
      if (!quiet) say(`${data.messages.length} pesan di ${email}`);
    }
    return data.ok;
  } catch (e) {
    setOffline(true);
    S.inbox[email] = {error: 'Server lokal tidak merespons. Jalankan Verifikasi Email.bat lagi.', messages: [], at: stamp};
    return false;
  } finally {
    render();
  }
}

async function verifyLink(url, email) {
  const btn = document.querySelector(`[data-verify="${encodeURIComponent(url)}"]`);
  if (btn) { btn.disabled = true; btn.textContent = 'Cek…'; }
  try {
    const data = await apiRetry('/verify?url=' + encodeURIComponent(url) + '&email=' + encodeURIComponent(email));
    if (!data.ok) { toast(data.error || 'gagal verify', true); return; }
    if (data.success) {
      S.verified[email] = {at: new Date().toISOString().slice(0, 16).replace('T', ' ')};
      toast('Terverifikasi: ' + email);
      say('Akun ' + email + ' terverifikasi');
    } else {
      toast('Link tidak valid atau kedaluwarsa (' + data.code + ')', true);
    }
  } catch (e) {
    setOffline(true);
    toast('Server lokal tidak merespons', true);
  } finally {
    render();
  }
}

const watchers = new Map();

async function startSignup(email) {
  const panel = document.querySelector(`[data-panel="${email}"]`);
  const input = panel ? panel.querySelector('.signup-url') : null;
  const url = (input ? input.value : '').trim();
  if (!url) { toast('Isi URL pendaftaran dulu', true); return; }
  let data;
  try {
    data = await apiRetry('/signup?email=' + encodeURIComponent(email) + '&url=' + encodeURIComponent(url));
  } catch (e) {
    setOffline(true);
    toast('Server lokal tidak merespons', true);
    return;
  }
  if (!data.ok) { toast(data.error || 'URL ditolak', true); return; }
  S.signups[email] = data.url;
  await copy(email, 'Email');
  window.open(data.url, '_blank', 'noopener');
  toast('Situs dibuka, email tersalin. Isi password lalu submit sendiri.');
  watchInbox(email);
}

async function markSignup(email, status) {
  let data;
  try {
    data = await apiRetry('/signup?email=' + encodeURIComponent(email) + '&status=' + encodeURIComponent(status));
  } catch (e) {
    setOffline(true);
    toast('Server lokal tidak merespons', true);
    return;
  }
  if (!data.ok) { toast(data.error || 'Gagal menyimpan status', true); return; }
  S.signups[email] = data.signup;
  toast(status === 'terdaftar' ? 'Ditandai terdaftar: ' + email : 'Status dikembalikan ke belum daftar');
  render();
}

function watchInbox(email) {
  if (watchers.has(email)) clearInterval(watchers.get(email));
  let tick = 0;
  const id = setInterval(async () => {
    tick += 1;
    if (tick > 12) { clearInterval(id); watchers.delete(email); return; }
    await checkInbox(email, true);
    const box = S.inbox[email];
    const hasLink = box && box.messages && box.messages.some(m => m.links && m.links.length);
    if (hasLink) {
      clearInterval(id);
      watchers.delete(email);
      toast('Email verifikasi masuk: ' + email);
    }
  }, 10000);
  watchers.set(email, id);
}

async function checkAll() {
  if (S.busy) return;
  const targets = visible().filter(a => !S.verified[a.email] && a.status === 'aktif');
  if (!targets.length) { toast('Tidak ada akun aktif yang belum verified'); return; }
  S.busy = true;
  const btn = el('checkAll');
  btn.disabled = true;
  const chunkSize = 8;
  let done = 0, rateHits = 0, failed = 0;

  for (let i = 0; i < targets.length; i += chunkSize) {
    const chunk = targets.slice(i, i + chunkSize);
    btn.textContent = `Cek ${i + 1}-${Math.min(i + chunkSize, targets.length)}/${targets.length}…`;
    say('Mengecek ' + chunk.map(c => c.email).join(', '));
    let results = {};
    try {
      const data = await apiRetry('/scan?emails=' + encodeURIComponent(chunk.map(c => c.email).join(',')));
      results = data.results || {};
    } catch (e) {
      setOffline(true);
      toast('Server lokal tidak merespons. Jalankan ulang Verifikasi Email.bat.', true);
      break;
    }
    for (const acc of chunk) {
      const res = results[acc.email];
      if (!res) { failed++; continue; }
      if (res.ok) {
        S.inbox[acc.email] = {messages: res.messages, at: new Date().toLocaleTimeString('id-ID', {hour: '2-digit', minute: '2-digit', second: '2-digit'})};
      } else {
        S.inbox[acc.email] = {error: res.error || 'gagal', messages: []};
        if (res.rate) rateHits++; else failed++;
      }
      done++;
    }
    render();
    if (rateHits >= 2) {
      toast('mail.tm membatasi permintaan. Tunggu ~1 menit, lalu klik Cek semua lagi.', true);
      break;
    }
    await sleep(1200);
  }

  btn.disabled = false;
  btn.textContent = 'Cek semua';
  S.busy = false;
  const got = Object.values(S.inbox).reduce((n, v) => n + (v.messages ? v.messages.length : 0), 0);
  toast(`Selesai ${done}/${targets.length} akun, ${got} pesan terbaca` + (failed ? `, ${failed} gagal` : ''));
}

document.addEventListener('click', (ev) => {
  const t = ev.target.closest('button');
  if (!t) return;
  if (t.id === 'foldToggle') {
    S.foldOpen = !S.foldOpen;
    renderFolders();
  }
  else if (t.id === 'pickToggle') {
    S.pickActive = !S.pickActive;
    if (!S.pickActive) S.sel.clear();
    if (S.pickActive) S.pickOpen = true;
    render();
    if (S.pickActive) el('folderName').focus();
  }
  else if (t.id === 'mkToggle') {
    S.pickOpen = !S.pickOpen;
    updatePickbar();
    if (S.pickOpen) el('folderName').focus();
  }
  else if (t.id === 'pickClose') {
    S.pickOpen = false;
    updatePickbar();
  }
  else if (t.dataset.chipclose) {
    S.chipHidden = true;
    render();
  }
  else if (t.dataset.folder) {
    S.view = t.dataset.folder === 'all' ? {type: 'all', id: ''} : {type: 'folder', id: t.dataset.folder};
    if (t.dataset.folder !== 'all') { S.lastFolder = t.dataset.folder; S.chipHidden = false; }
    S.sel.clear();
    S.foldOpen = false;
    S.pickOpen = false;
    render();
  }
  else if (t.dataset.frename) gantiNamaFolder(t.dataset.frename);
  else if (t.dataset.fdel) hapusFolder(t.dataset.fdel);
  else if (t.dataset.fremove) keluarkan(t.dataset.fremove);
  else if (t.hasAttribute('data-reveal')) toggleRow(t);
  else if (t.dataset.copy) copy(t.dataset.copy, t.dataset.label || 'Nilai');
  else if (t.dataset.signup) startSignup(t.dataset.signup);
  else if (t.dataset.mark) markSignup(t.dataset.mark, t.dataset.to);
  else if (t.dataset.copypass) {
    const acc = S.accounts.find(x => x.email === t.dataset.copypass);
    if (acc) copy(acc.password, 'Password');
  }
  else if (t.dataset.full) loadFull(t.dataset.email, t.dataset.full, t);
  else if (t.dataset.refresh) {
    const btn = t;
    btn.disabled = true; btn.textContent = 'Memuat…';
    checkInbox(t.dataset.refresh, true).then(ok => toast(ok ? 'Inbox diperbarui' : 'Gagal memperbarui inbox', !ok));
  }
  else if (t.dataset.close) closeInbox(t.dataset.close);
  else if (t.dataset.check) {
    if (S.open.has(t.dataset.check)) closeInbox(t.dataset.check);
    else checkInbox(t.dataset.check, false);
  }
  else if (t.dataset.verify) verifyLink(decodeURIComponent(t.dataset.verify), t.dataset.email);
});

el('q').addEventListener('input', (e) => { S.q = e.target.value; render(); });
document.addEventListener('change', (ev) => {
  const box = ev.target.closest('input[data-pick]');
  if (!box) return;
  if (box.checked) S.sel.add(box.dataset.pick);
  else S.sel.delete(box.dataset.pick);
  updatePickbar();
});

document.querySelectorAll('.chip').forEach(c => c.addEventListener('click', () => {
  document.querySelectorAll('.chip').forEach(x => x.classList.remove('is-on'));
  c.classList.add('is-on');
  S.filter = c.dataset.filter;
  render();
}));
el('checkAll').addEventListener('click', checkAll);
el('mkFolder').addEventListener('click', buatFolder);
el('moveBtn').addEventListener('click', masukkanKeFolder);
el('clearSel').addEventListener('click', () => { S.sel.clear(); S.pickActive = false; render(); });
el('folderName').addEventListener('keydown', (ev) => { if (ev.key === 'Enter') buatFolder(); });
el('eyeEmail').addEventListener('click', () => toggleAll('email'));
el('eyePass').addEventListener('click', () => toggleAll('pass'));
el('retryBtn').addEventListener('click', () => {
  init().then(() => toast('Tersambung lagi')).catch(() => toast('Masih mati. Jalankan Verifikasi Email.bat.', true));
});

el('eyeEmail').querySelector('.ico').innerHTML = EYE_ON;
el('eyePass').querySelector('.ico').innerHTML = EYE_ON;

async function init() {
  const data = await apiGet('/accounts');
  S.accounts = data.accounts;
  S.verified = data.verified || {};
  S.signups = data.signups || {};
  S.liveDomains = data.liveDomains || [];
  S.folders = data.folders || [];
  el('sub').textContent = `${S.accounts.length} akun mail.tm · domain aktif: ${S.liveDomains.join(', ') || '-'}`;
  setOffline(false);
  render();
}

init().catch(() => setOffline(true));
</script>
</body>
</html>
"""


class Server(ThreadingHTTPServer):
    # jangan pakai SO_REUSEADDR: di Windows itu bikin dua proses bisa LISTENING di port sama
    allow_reuse_address = False
    daemon_threads = True


def free_port(start):
    for candidate in range(start, start + 12):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((HOST, candidate))
                return candidate
            except OSError:
                continue
    raise RuntimeError("tidak ada port kosong")


def main():
    global _accounts, _verified
    if not os.path.exists(ACCOUNTS):
        raise SystemExit("accounts.json tidak ada di folder ini")
    _accounts = json.load(open(ACCOUNTS, encoding="utf-8"))
    load_tokens()
    load_signups()
    load_folders()
    if os.path.exists(STATE):
        try:
            _verified = json.load(open(STATE, encoding="utf-8"))
        except Exception:
            _verified = {}

    port = free_port(PORT)
    url = f"http://{HOST}:{port}/"
    print("=" * 52)
    print(" Verifikasi Temp Email")
    print("=" * 52)
    print(f" {len(_accounts)} akun dimuat, {len(_verified)} sudah verified")
    print(f" Buka: {url}")
    print(" Tutup jendela ini untuk mematikan server.")
    print("=" * 52)

    server = Server((HOST, port), Handler)
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
