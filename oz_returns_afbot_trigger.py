#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ночной триггер сбора раздела Ozon «Заявки на вывоз и утилизацию» на AF-BOT (n8n, ежедневно 03:30 МСК).

Алгоритм:
  1. Проверяет heartbeat AF-BOT (Лист1!C4 < 12 мин) и свободную ячейку команды Лист1!C2.
  2. Запускает %USERPROFILE%\\asfarm\\oz_returns_afbot.py в фоне (detached, без убийства chrome/python).
  3. Ждёт до 150 с, пока AF-BOT пришлёт свежий снимок на VPS (/oz-returns-update -> /root/asfarm_jobs/oz_returns_latest.json).
  4. Возвращает строгую JSON-квитанцию {"ok": true, ...} для n8n.
"""
from __future__ import annotations

import base64
import datetime
import fcntl
import json
import os
import ssl
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
CTX = ssl._create_unverified_context()
ROOT = Path(os.environ.get("OZ_RETURNS_ROOT") or "/root/asfarm_jobs")
LOCK_PATH = ROOT / "oz-returns-afbot-trigger.lock"
SNAP_PATH = ROOT / "oz_returns_latest.json"
LAST_JSON = ROOT / "oz-returns-afbot-trigger-last.json"
SID = "1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"


def atomic_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except Exception:
        pass
    tmp.replace(path)


def get_token(sa_raw) -> str:
    from google.oauth2 import service_account
    import google.auth.transport.requests as gtr

    sa = json.loads(sa_raw) if isinstance(sa_raw, str) else sa_raw
    cr = service_account.Credentials.from_service_account_info(
        sa, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    cr.refresh(gtr.Request())
    return cr.token


def rd(tok: str, rng: str) -> str:
    u = f"https://sheets.googleapis.com/v4/spreadsheets/{SID}/values/{urllib.parse.quote(rng)}"
    v = json.loads(
        urllib.request.urlopen(urllib.request.Request(u, headers={"Authorization": "Bearer " + tok}), context=CTX, timeout=25)
        .read()
        .decode("utf-8")
    ).get("values")
    return str(v[0][0]) if (v and v[0]) else ""


def wr(tok: str, rng: str, val: str) -> None:
    u = f"https://sheets.googleapis.com/v4/spreadsheets/{SID}/values/{urllib.parse.quote(rng)}?valueInputOption=RAW"
    req = urllib.request.Request(
        u,
        data=json.dumps({"values": [[val]]}).encode("utf-8"),
        method="PUT",
        headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, context=CTX, timeout=25).read()


def snap_finished_at() -> tuple[str, dict | None]:
    if not SNAP_PATH.exists():
        return "", None
    try:
        d = json.loads(SNAP_PATH.read_text(encoding="utf-8"))
        return str(d.get("finished_at") or d.get("collected_at") or ""), d
    except Exception:
        return "", None


def run() -> dict:
    now_msk = datetime.datetime.now(MSK)
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tok = get_token(cfg["GSHEETS_SA_JSON"])

    # 1. Check AF-BOT heartbeat
    c4 = rd(tok, "Лист1!C4").strip()
    if not c4.startswith("alive "):
        raise RuntimeError(f"AF-BOT heartbeat unexpected: {c4!r}")
    hb_dt = datetime.datetime.strptime(c4.replace("alive ", "").strip()[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=MSK)
    hb_age_min = (now_msk - hb_dt).total_seconds() / 60.0
    if hb_age_min > 12.0:
        raise RuntimeError(f"AF-BOT heartbeat stale ({hb_age_min:.1f} min): {c4}")

    # 2. Wait for C2 free (up to 60s)
    for _ in range(12):
        if not rd(tok, "Лист1!C2").strip():
            break
        time.sleep(5)
    else:
        raise RuntimeError("AF-BOT C2 busy for >60s")

    prev_ts, _ = snap_finished_at()

    # 3. Launch oz_returns_afbot.py detached on AF-BOT
    ps = (
        "$p=Join-Path $env:USERPROFILE 'asfarm\\oz_returns_afbot.py';"
        "$py=Join-Path $env:LOCALAPPDATA 'Programs\\Python\\Python312\\python.exe';"
        "if (-not (Test-Path $p)) { throw 'MISSING_SCRIPT' };"
        "Start-Process -FilePath $py -ArgumentList $p -WindowStyle Hidden;"
        "Write-Output 'OZ_RETURNS_LAUNCHED'"
    )
    b64 = base64.b64encode(ps.encode("utf-16-le")).decode()
    wr(tok, "Лист1!C1", "")
    time.sleep(0.8)
    wr(tok, "Лист1!C2", "PS:powershell -NoProfile -EncodedCommand " + b64)

    # Wait for launch ack on C1 (up to 45s)
    launch_ok = False
    for _ in range(9):
        time.sleep(5)
        c1 = rd(tok, "Лист1!C1")
        if "OZ_RETURNS_LAUNCHED" in c1:
            launch_ok = True
            break
        if "MISSING_SCRIPT" in c1:
            raise RuntimeError("oz_returns_afbot.py missing on AF-BOT")
    if not launch_ok:
        raise RuntimeError("AF-BOT did not confirm OZ_RETURNS_LAUNCHED within 45s")

    # 4. Wait for fresh snapshot POST to arrive on VPS (up to 150s)
    for _ in range(30):
        time.sleep(5)
        cur_ts, snap = snap_finished_at()
        if cur_ts and cur_ts != prev_ts and snap:
            if not snap.get("ok"):
                raise RuntimeError(f"AF-BOT collector returned ok=False: {snap.get('error') or snap.get('api_status')}")
            return {
                "ok": True,
                "action": "collected",
                "finished_at": cur_ts,
                "drafts": len(snap.get("drafts") or []),
                "drafts_dom": len(snap.get("drafts_dom_rows") or []),
                "stock": len(snap.get("stock_returns") or []),
                "supply": len(snap.get("supply_returns") or []),
                "utilization": len(snap.get("utilization") or []),
                "api_status": snap.get("api_status"),
                "checked_at": datetime.datetime.now(MSK).isoformat(timespec="seconds"),
            }

    raise TimeoutError("Timed out waiting 150s for oz_returns_latest.json push from AF-BOT")


def main() -> int:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "a") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"ok": True, "action": "locked_skip"}, ensure_ascii=False))
            return 0
        try:
            res = run()
            atomic_json(LAST_JSON, res)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except Exception as exc:
            err = f"{type(exc).__name__}: {str(exc)[:300]}"
            res = {
                "ok": False,
                "error": err,
                "trace": traceback.format_exc()[-500:],
                "checked_at": datetime.datetime.now(MSK).isoformat(timespec="seconds"),
            }
            atomic_json(LAST_JSON, res)
            print(json.dumps(res, ensure_ascii=False))
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
