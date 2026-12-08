#!/usr/bin/env python3
"""Ежемесячный сторож отчёта «Цены покупок по регионам (Ozon + WB)».

Запускается 13–14 числа каждого месяца в 11:00 МСК (сразу после окна сбора 8–12 числа).
Независимо проверяет по ФАКТУ:
1. Публичный дашборд `ceny-regiony.html` доступен (HTTP 200) и содержит целевой прошлый месяц `YYYY-MM`
   внутри встроенного массива `MONTHS` с ненулевыми выборками Ozon и WB.
2. В локальном state отмечена отправка отчёта в канал «АС Фарм изменения».
Если чего-то не хватает — шлёт аккуратный алерт в канал «АС Фарм изменения» (ссылка вшита в слово,
дедуп 1 раз в день на месяц, правило тихих часов МСК) и возвращает `ok: false`.

Логи — в stderr; stdout — строго одна JSON-квитанция для n8n.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import ssl
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

MSK = dt.timezone(dt.timedelta(hours=3))
CTX = ssl._create_unverified_context()

MONTH_NOM = {
    1: "январь", 2: "февраль", 3: "март", 4: "апрель",
    5: "май", 6: "июнь", 7: "июль", 8: "август",
    9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
}
DEFAULT_DASH_URL = "https://storage.yandexcloud.net/asfarm-analiz-pc/ceny-regiony.html"


def log(msg: str) -> None:
    ts = dt.datetime.now(MSK).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def expected_ym(ym_override: str | None = None, now: dt.datetime | None = None) -> tuple[str, str]:
    if ym_override:
        m = re.fullmatch(r"(\d{4})-(\d{2})", ym_override.strip())
        if not m:
            raise ValueError(f"Неверный месяц '{ym_override}'")
        y, mo = int(m.group(1)), int(m.group(2))
    else:
        now = now or dt.datetime.now(MSK)
        y, mo = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
    return f"{y:04d}-{mo:02d}", f"{MONTH_NOM[mo]} {y}"


def load_config(config_dir: Path) -> dict[str, str]:
    cfg: dict[str, str] = {}
    for fn in ("config.json", "status-config.json", "price-regions-s3.json"):
        p = config_dir / fn
        if p.exists():
            try:
                for k, v in json.loads(p.read_text(encoding="utf-8")).items():
                    if isinstance(v, str) and v.strip():
                        cfg[k] = v.strip()
            except Exception:
                pass
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "OWNER_DM_CHAT_ID", "S3_BUCKET"):
        v = os.environ.get(k, "").strip()
        if v:
            cfg[k] = v
    return cfg


def parse_live_dashboard_months(html_text: str) -> list[dict[str, Any]]:
    m = re.search(r"const MONTHS=(\[.*?\]);\n", html_text, re.S)
    if not m:
        raise ValueError("В HTML дашборда не найден массив const MONTHS=[...]")
    data = json.loads(m.group(1))
    if not isinstance(data, list):
        raise ValueError("MONTHS не является списком")
    return data


def check_live_dashboard(dash_url: str, target_ym: str) -> dict[str, Any]:
    req = urllib.request.Request(f"{dash_url}?v={int(time.time())}")
    with urllib.request.urlopen(req, timeout=45, context=CTX) as r:
        status = r.status
        body = r.read().decode("utf-8", "ignore")
    if status != 200:
        return {"ok": False, "problem": f"Дашборд недоступен (HTTP {status})"}
    try:
        months = parse_live_dashboard_months(body)
    except Exception as e:
        return {"ok": False, "problem": f"Повреждён HTML дашборда: {e}"}
    yms = [str(x.get("ym", "")) for x in months]
    found = next((x for x in months if x.get("ym") == target_ym), None)
    if not found:
        return {
            "ok": False,
            "months_in_live": yms,
            "problem": f"Месяц {target_ym} отсутствует в живом дашборде (сейчас там: {', '.join(yms) or 'пусто'})",
        }
    oz_kept = int((found.get("oz") or {}).get("kept") or 0)
    wb_kept = int((found.get("wb") or {}).get("kept") or 0)
    if oz_kept <= 0 or wb_kept <= 0:
        return {
            "ok": False,
            "months_in_live": yms,
            "live_oz_kept": oz_kept,
            "live_wb_kept": wb_kept,
            "problem": f"В месяце {target_ym} пустая выборка (Ozon={oz_kept}, WB={wb_kept})",
        }
    return {
        "ok": True,
        "months_in_live": yms,
        "live_oz_kept": oz_kept,
        "live_wb_kept": wb_kept,
    }


def send_alert_channel(cfg: dict[str, str], text: str) -> bool:
    bot = cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = cfg.get("TELEGRAM_CHAT_ID", "").strip()
    if not bot or not chat:
        return False
    now = dt.datetime.now(MSK)
    quiet = not (now.weekday() < 5 and 9 <= now.hour < 20)
    payload = json.dumps({
        "chat_id": chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": quiet,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
        return r.status == 200


def run_check(args: argparse.Namespace) -> dict[str, Any]:
    config_dir = Path(args.config_dir or os.environ.get("CONFIG_DIR", "/root/asfarm_jobs"))
    cfg = load_config(config_dir)
    bucket = cfg.get("S3_BUCKET", "asfarm-analiz-pc")
    dash_url = args.dash_url or f"https://storage.yandexcloud.net/{bucket}/ceny-regiony.html"
    state_path = Path(args.state_path or (config_dir / "price-dist-regions-state.json"))
    wd_state_path = Path(args.watchdog_state or (config_dir / "price-dist-watchdog-state.json"))

    target_ym, target_label = expected_ym(args.month)
    problems: list[str] = []

    # 1. Live public dashboard check
    try:
        live = check_live_dashboard(dash_url, target_ym)
    except Exception as e:
        live = {"ok": False, "problem": f"Не удалось прочитать дашборд: {e}"}
    if not live.get("ok"):
        problems.append(live.get("problem") or "Неизвестная ошибка проверки дашборда")

    # 2. Local state & channel notification check
    channel_notified = False
    if state_path.exists():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            m_st = (st.get("months") or {}).get(target_ym)
            if not m_st:
                problems.append(f"Месяц {target_ym} не зафиксирован в state сборщика")
            else:
                channel_notified = bool(m_st.get("channel_notified"))
                if not channel_notified:
                    problems.append(f"Отчёт за {target_label} не был отправлен в канал «АС Фарм изменения»")
        except Exception as e:
            problems.append(f"Ошибка чтения state сборщика: {e}")
    else:
        problems.append("Не найден файл состояния сборщика price-dist-regions-state.json")

    if not problems:
        log(f"Сторож ОК: {target_ym} в живом дашборде (Ozon={live['live_oz_kept']}, WB={live['live_wb_kept']}), в канал отправлен")
        return {
            "ok": True,
            "status": "verified",
            "month": target_ym,
            "label": target_label,
            "url": dash_url,
            "live_oz_kept": live.get("live_oz_kept", 0),
            "live_wb_kept": live.get("live_wb_kept", 0),
            "months_in_live": live.get("months_in_live", []),
            "channel_notified": channel_notified,
        }

    # Failure path: send deduplicated alert to channel «АС Фарм изменения» (unless --dry-run)
    today_str = dt.datetime.now(MSK).strftime("%Y-%m-%d")
    wd_st: dict[str, Any] = {}
    if wd_state_path.exists():
        try:
            wd_st = json.loads(wd_state_path.read_text(encoding="utf-8"))
        except Exception:
            wd_st = {}

    alert_key = f"{target_ym}:{today_str}"
    alert_sent = False
    if not args.dry_run and wd_st.get("last_alert_key") != alert_key:
        bullets = "\n".join(f"• {p}" for p in problems)
        msg = (
            f"⚠️ <b>Сторож отчёта «Цены покупок по регионам (Ozon + WB)»</b>\n"
            f"Ежемесячный сбор за <b>{target_label}</b> не подтверждён после планового окна (8–12 число):\n\n"
            f"{bullets}\n\n"
            f'Проверить текущий <a href="{dash_url}">дашборд цен по регионам</a>.'
        )
        alert_sent = send_alert_channel(cfg, msg)
        if alert_sent:
            wd_st["last_alert_key"] = alert_key
            wd_st["last_alert_at"] = dt.datetime.now(MSK).isoformat(timespec="seconds")
            wd_st["last_problems"] = problems
            wd_state_path.write_text(json.dumps(wd_st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": False,
        "status": "alert_sent" if alert_sent else "failed",
        "month": target_ym,
        "label": target_label,
        "problems": problems,
        "alert_sent": alert_sent,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Ежемесячный сторож отчёта цен покупок по регионам")
    ap.add_argument("--month", help="Проверяемый месяц YYYY-MM (по умолчанию прошлый закрытый месяц по МСК)")
    ap.add_argument("--config-dir", help="Папка конфигов (по умолчанию /root/asfarm_jobs)")
    ap.add_argument("--state-path", help="Путь к state сборщика")
    ap.add_argument("--watchdog-state", help="Путь к state сторожа")
    ap.add_argument("--dash-url", help="URL живого дашборда")
    ap.add_argument("--dry-run", action="store_true", help="Проверить без отправки алерта в Telegram")
    args = ap.parse_args()
    try:
        res = run_check(args)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    except Exception as e:
        print(json.dumps({"ok": False, "status": "error", "error": str(e)[:400]}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
