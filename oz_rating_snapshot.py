#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автоматический снимок рейтинга Ozon (всего оценок + разбивка по звёздам 5..1, включая чистые звёзды без текста).

Пишет строки `card` и `global` во вкладку `rating_snapshots` таблицы `1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms`.
Запускается на VPS по расписанию n8n (пн 09:00 МСК + авто-добор вт–пт 09:00) и исполняет сбор в изолированном
профиле Chrome CDP (`asfarm\\oz_rating_snap_prof`) на AF-BOT (резерв Lazareva), НЕ трогая `ozseller` и без `taskkill`.

Критичные правила (`memory/project_weekly_reviews_true_count.md`):
- Список SKU динамический из Seller API `/v3/product/list` (`visibility: ALL`), исключая списанные `SKIP`.
- Снятие 18+ через штатный `POST /api/composer-api.bx/_action/setBirthdate?isAlco=false`.
- Дедуп карточек/склеек СТРОГО по сигнатуре `sig:{total}|{5}|{4}|{3}|{2}|{1}` (НЕ по widgetId и НЕ по productId).
- Идемпотентность: если за текущую неделю (`>= mon_this`) уже есть `OZON global` (и не задан `FORCE=1`), пропуск.
"""
from __future__ import annotations

import base64
import datetime as dt
import gzip
import json
import os
import re
import ssl
import time
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2 import service_account

MSK = ZoneInfo("Europe/Moscow")
CTX = ssl._create_unverified_context()
SHEET = "1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"
CONTROL = f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}"
SNAP_TAB = "rating_snapshots"
MARKER = "OZ_RATING_SNAP_V1="
NODES = {"AF-BOT": 2, "Lazareva": 0}
SKIP = {"dental100animal", "gelpeeling", "sprayfreshnew", "sprayfresh", "lapomoyka500", "menspray"}
MIN_CARDS = 8
MIN_TOTAL_REVIEWS = 25000


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


PC_WORKER_CODE = r'''# -*- coding: utf-8 -*-
import datetime, glob, json, os, re, shutil, socket, subprocess, time, urllib.request
from pathlib import Path
import websocket

MARKER = "OZ_RATING_SNAP_V1="
IDENTITIES = {"AF-BOT": ("af-bot", "af-bot"), "Lazareva": ("servaf", "lazareva")}

def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])

def _star_of(title):
    m = re.search(r"\d", str(title or ""))
    return int(m.group(0)) if m else None

def run(job):
    who = tuple(os.environ.get(k, "").lower() for k in ("COMPUTERNAME", "USERNAME"))
    if who != IDENTITIES[job["node"]]:
        raise RuntimeError("wrong_worker")

    pairs = job["pairs"]
    cards = {}
    err_top = None
    failed = []
    ws = None
    proc = None
    try:
        asfarm = Path.home() / "asfarm"
        prof = asfarm / "ratingprofile"
        prof.mkdir(parents=True, exist_ok=True)
        for sub in ("Sessions", "GPUCache", "DawnGraphiteCache", "DawnWebGPUCache"):
            p = prof / "Default" / sub
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        for f in glob.glob(str(prof / "Singleton*")):
            try: os.remove(f)
            except Exception: pass

        exe = next((Path(os.environ.get(k, "")) / "Google/Chrome/Application/chrome.exe" for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA") if (Path(os.environ.get(k, "")) / "Google/Chrome/Application/chrome.exe").is_file()), None)
        if not exe:
            raise RuntimeError("chrome_missing")

        port = _free_port()
        proc = subprocess.Popen([
            str(exe), "--user-data-dir=" + str(prof), f"--remote-debugging-port={port}",
            "--no-first-run", "--no-default-browser-check",
            "--window-position=80,40", "--window-size=1440,900", "--disable-blink-features=AutomationControlled",
            "about:blank",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000 | 0x00000200, close_fds=True)

        seq = 0
        ws_url = ""
        for _ in range(50):
            if proc.poll() is not None:
                raise RuntimeError(f"chrome_exited_early:{proc.returncode}")
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=4))
                tab = next((t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                if tab:
                    ws_url = tab["webSocketDebuggerUrl"]
                    break
            except Exception:
                pass
            time.sleep(0.4)
        if not ws_url:
            raise RuntimeError("cdp_start_timeout")
        ws = websocket.create_connection(ws_url, timeout=40, suppress_origin=True)

        def cdp(method, params=None, timeout=40):
            nonlocal seq; seq += 1; sid = seq
            ws.settimeout(timeout)
            ws.send(json.dumps({"id": sid, "method": method, "params": params or {}}))
            end = time.time() + timeout
            while time.time() < end:
                ws.settimeout(max(1.0, end - time.time()))
                msg = json.loads(ws.recv())
                if msg.get("id") == sid:
                    return msg.get("result", {})
            raise TimeoutError(method)

        def ev(expr, timeout=45):
            r = cdp("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True}, timeout)
            if r.get("exceptionDetails"):
                raise RuntimeError("cdp_eval_err")
            return (r.get("result") or {}).get("value")

        cdp("Page.navigate", {"url": "https://www.ozon.ru/product/1420874181/"}, timeout=30)
        time.sleep(2.0)
        page_info = {}
        dl = time.time() + 35
        while time.time() < dl:
            try:
                rs = ev("({rs: document.readyState || '', title: document.title || '', len: (document.body && document.body.innerText || '').length})", timeout=12)
                if isinstance(rs, dict):
                    page_info = rs
                    if rs.get("rs") in ("interactive", "complete") and int(rs.get("len") or 0) > 80:
                        time.sleep(2.5)
                        break
            except Exception:
                pass
            time.sleep(1.2)
        title_low = str(page_info.get("title") or "").lower()
        if any(k in title_low for k in ("antibot", "доступ ограничен", "access denied", "captcha")):
            raise RuntimeError("ozon_antibot_block:" + str(page_info.get("title") or "")[:60])

        # Sanctioned 18+ confirmation + sequential fetch of webReviewProductScore (gentle pacing, ~25s total)
        js = r"""(async (pairs) => {
          try {
            await fetch('/api/composer-api.bx/_action/setBirthdate?isAlco=false', {
              method: 'POST', credentials: 'include',
              headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({birthdate: '1990-01-01'})
            });
          } catch (e) {}
          const out = [];
          for (const [offer, sku] of pairs) {
            const q = encodeURIComponent('/product/' + sku + '/reviews/');
            let hit = null;
            for (const ep of ['/api/entrypoint-api.bx/page/json/v2?url=', '/api/composer-api.bx/page/json/v2?url=']) {
              try {
                const ac = new AbortController();
                const tid = setTimeout(() => ac.abort(), 10000);
                const r = await fetch(ep + q, {credentials: 'include', signal: ac.signal});
                clearTimeout(tid);
                if (r.status !== 200) continue;
                const j = await r.json();
                const ws = j.widgetStates || {};
                for (const [k, v] of Object.entries(ws)) {
                  if (k.startsWith('webReviewProductScore')) {
                    const o = typeof v === 'string' ? JSON.parse(v) : v;
                    if (o && o.reviewsCount !== null && o.reviewsCount !== undefined) {
                      hit = {offer, sku: String(sku), total: Number(o.reviewsCount), score: o.score || o.itemsByRating || []};
                      break;
                    }
                  }
                }
                if (hit) break;
              } catch (e) {}
            }
            out.push(hit || {offer, sku: String(sku), err: 'no_widget'});
            await new Promise(res => setTimeout(res, 250));
          }
          return out;
        })"""
        raw_list = ev(f"({js})({json.dumps(pairs, ensure_ascii=False)})", timeout=120) or []
        for rec in raw_list:
            if rec.get("err"):
                failed.append(f"{rec['offer']}:{rec['err']}")
                continue
            total = int(rec.get("total") or 0)
            dist = {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0}
            for s in (rec.get("score") or []):
                st = _star_of(s.get("title") or s.get("rating"))
                val = int(s.get("value") or s.get("count") or 0)
                if st in (1, 2, 3, 4, 5):
                    dist[str(st)] = val
            sig = f"sig:{total}|{dist['5']}|{dist['4']}|{dist['3']}|{dist['2']}|{dist['1']}"
            if sig in cards:
                cards[sig]["offers"].append(rec["offer"])
            else:
                cards[sig] = {"total": total, "dist": dist, "offers": [rec["offer"]]}
    except Exception as exc:
        err_top = f"{type(exc).__name__}: {str(exc)[:140]}"
    finally:
        try:
            if ws:
                ws.settimeout(3)
                ws.send(json.dumps({"id": 99999, "method": "Browser.close", "params": {}}))
        except Exception:
            pass
        try:
            if ws: ws.close()
        except Exception:
            pass
        if proc is not None:
            try: proc.wait(timeout=8)
            except Exception:
                try: proc.terminate()
                except Exception: pass

    result = {
        "nonce": job["nonce"],
        "node": job["node"],
        "host": who[0],
        "collected_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "cards": cards,
        "failed": failed[:20],
        "error": err_top,
    }
    print(MARKER + json.dumps(result, ensure_ascii=True, separators=(",", ":")), flush=True)
'''


def _gapi_factory():
    sa = json.loads(os.environ["GSHEETS_SA_JSON"])
    cred = service_account.Credentials.from_service_account_info(
        sa, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    cred.refresh(Request())
    tok = cred.token

    def gapi(method, url, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Authorization": "Bearer " + tok}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, context=CTX, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return gapi


def _ozon_pairs() -> list[list]:
    cid = os.environ["OZON_CLIENT_ID"].strip()
    key = os.environ["OZON_API_KEY"].strip()
    hdr = {"Client-Id": cid, "Api-Key": key, "Content-Type": "application/json"}
    req = urllib.request.Request(
        "https://api-seller.ozon.ru/v3/product/list",
        data=json.dumps({"filter": {"visibility": "ALL"}, "limit": 1000}).encode("utf-8"),
        headers=hdr,
        method="POST",
    )
    items = (json.loads(urllib.request.urlopen(req, context=CTX, timeout=40).read().decode("utf-8")).get("result") or {}).get("items") or []
    # Also resolve real Ozon sku via /v3/product/info/list if product_id returned without sku
    pairs = []
    need_info = []
    for it in items:
        oid = str(it.get("offer_id") or "").strip()
        if not oid or _norm(oid) in SKIP:
            continue
        sku = it.get("sku")
        if sku:
            pairs.append([oid, str(sku)])
        elif it.get("product_id"):
            need_info.append(oid)
    if need_info:
        for i in range(0, len(need_info), 100):
            chunk = need_info[i:i + 100]
            req2 = urllib.request.Request(
                "https://api-seller.ozon.ru/v3/product/info/list",
                data=json.dumps({"offer_id": chunk}).encode("utf-8"),
                headers=hdr,
                method="POST",
            )
            res2 = json.loads(urllib.request.urlopen(req2, context=CTX, timeout=40).read().decode("utf-8"))
            for p in (res2.get("items") or (res2.get("result") or {}).get("items") or []):
                oid = str(p.get("offer_id") or "").strip()
                sku = p.get("sku") or (p.get("sources") or [{}])[0].get("sku")
                if oid and sku and _norm(oid) not in SKIP:
                    pairs.append([oid, str(sku)])
    # Dedup by sku preserving order
    seen = set()
    uniq = []
    for oid, sku in pairs:
        if sku not in seen:
            seen.add(sku)
            uniq.append([oid, sku])
    if not uniq:
        raise RuntimeError("Ozon Seller API returned 0 active SKUs")
    return uniq


def _cell(rows, row, col):
    return str(rows[row][col]).strip() if row < len(rows) and col < len(rows[row]) else ""


def _available(rows, node, now):
    col = NODES[node]
    match = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", _cell(rows, 3, col))
    if not match:
        return False
    beat = dt.datetime.fromisoformat(match[0]).replace(tzinfo=MSK)
    if not -3 <= (now - beat).total_seconds() <= 135:
        return False
    if _cell(rows, 1, col) or re.search(r"started|running|working|busy|выполня", _cell(rows, 2, col), re.I):
        return False
    if node == "Lazareva":
        request, status = _cell(rows, 1, 4), _cell(rows, 2, 4)
        if request and not (status.startswith("DONE ") and status.split()[-1] == request.split()[-1]):
            return False
    return True


def _command(job):
    source = PC_WORKER_CODE.encode("utf-8") + b"\nrun(" + repr(job).encode("utf-8") + b")\n"
    packed = base64.b64encode(gzip.compress(source)).decode("ascii")
    interpreter = (
        r"$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
        if job["node"] == "AF-BOT"
        else r"$env:USERPROFILE\asfarm\py\python.exe"
    )
    return 'PS:& "' + interpreter + '" -c "import base64,gzip;exec(gzip.decompress(base64.b64decode(\'' + packed + '\')))"'


def _has_this_week_ozon_snap(gapi, mon_iso: str) -> list | None:
    vals = gapi("GET", f"{CONTROL}/values/{urllib.parse.quote(SNAP_TAB + '!A2:K10000')}").get("values", [])
    for r in reversed(vals):
        if len(r) >= 10 and r[1] == "OZON" and r[2] == "global" and r[0] >= mon_iso:
            return r
    return None


def main():
    now_msk = dt.datetime.now(MSK)
    today = now_msk.date()
    today_iso = today.isoformat()
    mon_iso = (today - dt.timedelta(days=today.weekday())).isoformat()
    force = os.environ.get("FORCE") == "1"
    dry = os.environ.get("DRY") == "1"
    allow_nodes = [n for n in NODES if not (os.environ.get("AFBOT_ONLY") == "1" and n != "AF-BOT")]

    gapi = _gapi_factory()
    existing = _has_this_week_ozon_snap(gapi, mon_iso)
    if existing and not force:
        print(f"OZON global снимок за неделю {mon_iso} уже записан ({existing[0]}: всего={existing[4]}) — пропуск", flush=True)
        return

    pairs = _ozon_pairs()
    print(f"Ozon активных SKU для снимка: {len(pairs)}", flush=True)

    def read_rows():
        return gapi("GET", CONTROL + "/values/" + urllib.parse.quote("Лист1!A1:E4")).get("values", [])

    collected = None
    diag = []
    for node in allow_nodes:
        col = NODES[node]
        now = lambda: dt.datetime.now(dt.timezone.utc)
        if not _available(read_rows(), node, now()):
            diag.append(f"{node}: недоступен или занят")
            continue
        job = {"node": node, "nonce": uuid.uuid4().hex, "pairs": pairs}
        cmd = _command(job)
        rng = "Лист1!" + ("C2" if node == "AF-BOT" else "A2")
        if not _available(read_rows(), node, now()):
            diag.append(f"{node}: очередь занята")
            continue
        start = now()
        put = gapi("PUT", CONTROL + "/values/" + urllib.parse.quote(rng) + "?valueInputOption=RAW",
                   {"range": rng, "values": [[cmd]]})
        if put.get("updatedCells") != 1:
            diag.append(f"{node}: ошибка записи команды")
            continue
        deadline = time.monotonic() + 220
        while time.monotonic() < deadline:
            time.sleep(4)
            rows = read_rows()
            output = _cell(rows, 0, col)
            match = re.search(r"^" + MARKER + r"(\{[^\r\n]+\})\s*$", output, re.M)
            if not match:
                continue
            result = json.loads(match[1])
            if result.get("nonce") != job["nonce"] or result.get("node") != node:
                continue
            ts = dt.datetime.fromisoformat(result["collected_at"])
            if not start - dt.timedelta(seconds=10) <= ts <= now() + dt.timedelta(seconds=10):
                diag.append(f"{node}: неверное время результата")
                break
            if result.get("error"):
                diag.append(f"{node}: {result['error']}")
                break
            cards = result.get("cards") or {}
            tot_all = sum(int(c["total"]) for c in cards.values())
            if len(cards) < MIN_CARDS or tot_all < MIN_TOTAL_REVIEWS:
                diag.append(f"{node}: неполный снимок (cards={len(cards)}, total={tot_all}, failed={result.get('failed')})")
                break
            collected = (node, cards, result.get("failed") or [])
            break
        else:
            diag.append(f"{node}: истекло время ожидания")
        if collected:
            break

    if not collected:
        raise RuntimeError("Не удалось снять Ozon rating_snapshots: " + "; ".join(diag))

    node, cards, failed = collected
    rows = []
    tot_all = 0
    dist_all = {5: 0, 4: 0, 3: 0, 2: 0, 1: 0}
    for sig, c in cards.items():
        d = c["dist"]
        rows.append([
            today_iso, "OZON", "card", sig, int(c["total"]),
            int(d["5"]), int(d["4"]), int(d["3"]), int(d["2"]), int(d["1"]),
            ",".join(c["offers"]),
        ])
        tot_all += int(c["total"])
        for s in (5, 4, 3, 2, 1):
            dist_all[s] += int(d[str(s)])
    rows.append([
        today_iso, "OZON", "global", "vse kartochki", tot_all,
        dist_all[5], dist_all[4], dist_all[3], dist_all[2], dist_all[1],
        f"itog snimka OZON (dedup po kartochke, {node})",
    ])
    print(f"OZON СНИМОК ({node}): склеек={len(cards)}, всего={tot_all}, dist={dist_all}, failed={failed}", flush=True)
    if dry:
        print("DRY=1 — в rating_snapshots НЕ записано", flush=True)
        return

    gapi("POST", f"{CONTROL}/values/{urllib.parse.quote(SNAP_TAB + '!A:K')}:append?valueInputOption=RAW", {"values": rows})
    verify = _has_this_week_ozon_snap(gapi, today_iso)
    if not verify or int(verify[4]) != tot_all:
        raise RuntimeError(f"Верификация записи rating_snapshots не совпала: {verify}")
    print(f"ЗАПИСАНО И ПРОВЕРЕНО rating_snapshots ({today_iso}): всего={tot_all}, dist={dist_all}", flush=True)


if __name__ == "__main__":
    main()
