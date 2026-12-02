#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Сторож срока API-ключа Ozon Seller (n8n / VPS).

Логика без лишних запросов и спама:
1) По дате из ozon-key-meta.json считает остаток дней до окончания ключа.
2) Пока до окончания > 4 дней и ключ в config.json не менялся — в Ozon API
   не стучится и молчит.
3) За 4 дня до окончания (и далее 3, 2, 1, 0 дней) напоминает владелице в личку
   (339473235 через service_alerts.send, правило звука МСК) один раз в день.
4) При замене ключа в config.json (сменился SHA256-отпечаток) один раз проверяет
   POST /v1/roles (200 OK), выставляет новый срок +90 дней и снимает напоминания.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import html
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
MSK = ZoneInfo("Europe/Moscow")

META_PATH = ROOT / "ozon-key-meta.json"
STATE_PATH = ROOT / "ozon-key-watchdog-state.json"
LAST_PATH = ROOT / "ozon-key-last.json"
LOCK_PATH = ROOT / "ozon-key-watchdog.lock"
CONFIG_PATH = ROOT / "config.json"

DEFAULT_TTL_DAYS = 90
ALERT_WINDOW_DAYS = 4
OZON_ROLES_URL = "https://api-seller.ozon.ru/v1/roles"

CHECKLIST_HTML = (
    "<b>Где обновить новый ключ Ozon Seller:</b>\n"
    "1. Кабинет Ozon (Настройки → Seller API) — выпустить новый ключ (Admin read only, 90 дн.)\n"
    "2. VPS <code>/root/asfarm_jobs/config.json</code> (<code>OZON_API_KEY</code>) — процессы n8n\n"
    "3. GitHub Secrets <code>wb-oz-monitor</code> (<code>OZON_API_KEY</code>) — FBS и GHA\n"
    "4. ПК <code>af-bot</code>: <code>%USERPROFILE%\\asfarm\\oz_key.json</code> — отзывы и рейтинг\n"
    "5. <code>ВСЕ-КЛЮЧИ.md</code> и <code>AGENTS.md</code>"
)


def atomic_write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)


def key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


def mask_key(api_key: str) -> str:
    s = api_key.strip()
    if len(s) <= 8:
        return "***"
    return f"{s[:3]}…{s[-3:]}"


def probe_ozon_seller(client_id: str, api_key: str, retries: int = 2) -> dict:
    """Разовая проверка ключа Ozon Seller через POST /v1/roles (только при ротации или в окне <= 4 дн.)."""
    headers = {
        "Client-Id": client_id.strip(),
        "Api-Key": api_key.strip(),
        "Content-Type": "application/json",
    }
    last_err = ""
    for attempt in range(retries):
        try:
            r = requests.post(OZON_ROLES_URL, headers=headers, json={}, timeout=25)
            body = r.text[:400]
            if r.status_code == 200:
                data = r.json()
                roles = [x.get("name", "") for x in (data.get("roles") or []) if isinstance(x, dict)]
                return {"called": True, "alive": True, "auth_error": False, "http_status": 200, "roles": roles, "error": None}
            if r.status_code in (401, 403):
                return {"called": True, "alive": False, "auth_error": True, "http_status": r.status_code, "roles": [], "error": body}
            last_err = f"HTTP {r.status_code}: {body[:160]}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:160]}"
        if attempt + 1 < retries:
            time.sleep(5)
    return {"called": True, "alive": False, "auth_error": False, "http_status": None, "roles": [], "error": last_err}


def evaluate(
    *,
    now: dt.datetime,
    client_id: str,
    api_key: str,
    meta: dict,
    state: dict,
    probe_fn=probe_ozon_seller,
) -> tuple[dict, dict, list[str], dict]:
    """Чистая логика: не вызывает probe_fn, пока ключ не менялся и до срока > 4 дней."""
    today = now.date()
    today_iso = today.isoformat()
    fp = key_fingerprint(api_key)
    masked = mask_key(api_key)
    ttl_days = int(meta.get("default_ttl_days") or DEFAULT_TTL_DAYS)
    alert_days = int(meta.get("alert_days") or ALERT_WINDOW_DAYS)

    meta = dict(meta)
    state = dict(state)
    sent_keys = dict(state.get("sent") or {})
    alerts: list[str] = []
    rotated = False

    prev_fp = (meta.get("key_sha256_12") or "").strip()
    key_changed = bool(prev_fp and prev_fp != fp)
    if not prev_fp:
        meta["key_sha256_12"] = fp
        meta["label"] = masked

    exp_str = (meta.get("expires_at") or "").strip()
    exp_date = dt.date.fromisoformat(exp_str) if exp_str else None
    days_left = (exp_date - today).days if exp_date else None

    # Дёргаем Ozon API ТОЛЬКО если ключ заменили или до срока <= alert_days (4 дня)
    need_probe = key_changed or (days_left is not None and days_left <= alert_days)
    if need_probe:
        probe = probe_fn(client_id, api_key)
    else:
        probe = {"called": False, "alive": True, "auth_error": False, "http_status": None, "roles": [], "error": None}

    # 1) Обнаружена смена ключа на рабочий новый
    if key_changed and probe["alive"]:
        rotated = True
        new_exp = today + dt.timedelta(days=ttl_days)
        meta["previous_key_sha256_12"] = prev_fp
        meta["key_sha256_12"] = fp
        meta["label"] = masked
        meta["created_at"] = today_iso
        meta["expires_at"] = new_exp.isoformat()
        meta["rotated_at"] = now.isoformat()
        exp_date = new_exp
        days_left = ttl_days
        sent_keys = {}
        alerts.append(
            f"<b>Ключ Ozon Seller обновлён ({html.escape(masked)})</b>\n"
            f"Проверка /v1/roles: 200 OK. Следующее напоминание — за {alert_days} дн. до <b>{new_exp.strftime('%d.%m.%Y')}</b>."
        )

    exp_human = exp_date.strftime("%d.%m.%Y") if exp_date else "не указана"

    # 2) Отказ авторизации (401/403)
    if probe["auth_error"]:
        dedup_key = f"auth_fail:{fp}:{today_iso}"
        if dedup_key not in sent_keys:
            alerts.append(
                f"<b>КРИТИЧНО: ключ Ozon Seller ({html.escape(masked)}) перестал работать!</b>\n"
                f"Ответ API: HTTP {probe['http_status']} — <code>{html.escape((probe['error'] or '')[:220])}</code>\n"
                f"Срок был до: <b>{exp_human}</b>.\n\n"
                f"{CHECKLIST_HTML}"
            )
            sent_keys[dedup_key] = now.isoformat()
    elif (not rotated) and days_left is not None and days_left <= alert_days:
        # 3) Напоминание за 4..0 дней до истечения (1 раз в сутки до замены ключа)
        dedup_key = f"expire:{fp}:{today_iso}"
        if dedup_key not in sent_keys:
            if days_left < 0:
                head = f"<b>Пора заменить ключ Ozon Seller ({html.escape(masked)}): срок истёк {exp_human}</b>"
            elif days_left == 0:
                head = f"<b>Пора заменить ключ Ozon Seller ({html.escape(masked)}): истекает сегодня ({exp_human})</b>"
            else:
                head = (
                    f"<b>Пора создать новый ключ Ozon Seller ({html.escape(masked)}): "
                    f"осталось {days_left} дн. (до {exp_human})</b>"
                )
            alerts.append(f"{head}\n\n{CHECKLIST_HTML}")
            sent_keys[dedup_key] = now.isoformat()

    if len(sent_keys) > 40:
        sent_keys = dict(list(sent_keys.items())[-40:])
    state["sent"] = sent_keys
    state["last_checked"] = now.isoformat()
    state["last_fp"] = fp

    transient_fail = probe["called"] and (not probe["alive"]) and (not probe["auth_error"])
    status_label = (
        "transient_error"
        if transient_fail
        else ("auth_failed" if probe["auth_error"] else ("rotated" if rotated else "ok"))
    )
    receipt = {
        "ok": not transient_fail,
        "status": status_label,
        "checked_at": now.isoformat(),
        "key_label": masked,
        "key_sha256_12": fp,
        "api_probed": probe["called"],
        "api_alive": probe["alive"],
        "auth_error": probe["auth_error"],
        "http_status": probe["http_status"],
        "expires_at": meta.get("expires_at"),
        "days_left": days_left,
        "alert_window_days": alert_days,
        "rotated": rotated,
        "alerts_to_send": len(alerts),
        "error": probe["error"] if transient_fail else None,
    }
    return meta, state, alerts, receipt


def run() -> dict:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    os.environ.update({k: str(v) for k, v in cfg.items()})

    client_id = str(cfg.get("OZON_CLIENT_ID") or "").strip()
    api_key = str(cfg.get("OZON_API_KEY") or "").strip()
    if not client_id or not api_key:
        raise RuntimeError("В config.json отсутствуют OZON_CLIENT_ID или OZON_API_KEY")

    meta = json.loads(META_PATH.read_text(encoding="utf-8")) if META_PATH.exists() else {}
    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
    now = dt.datetime.now(MSK)

    new_meta, new_state, alerts, receipt = evaluate(
        now=now, client_id=client_id, api_key=api_key, meta=meta, state=state
    )

    sent_receipts = []
    if alerts and os.environ.get("DRY") != "1":
        sys.path.insert(0, str(ROOT))
        import service_alerts

        for text in alerts:
            sent_receipts.append(service_alerts.send(text))

    receipt["alerts_sent"] = len(sent_receipts)
    receipt["tg_receipts"] = sent_receipts

    if os.environ.get("DRY") != "1":
        atomic_write(META_PATH, new_meta)
        atomic_write(STATE_PATH, new_state)
        atomic_write(LAST_PATH, receipt)

    return receipt


if __name__ == "__main__":
    try:
        with open(LOCK_PATH, "a", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = run()
            print(json.dumps(res, ensure_ascii=False))
            raise SystemExit(0 if res.get("ok") else 1)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:220]}"}, ensure_ascii=False))
        raise SystemExit(1)
