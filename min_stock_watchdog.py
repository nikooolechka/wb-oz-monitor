#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Сторож неснижаемого остатка ИП и ЗЯ (n8n, ежедневно в 17:30 МСК, режим 1 раз/неделю на артикул).

Источники (только чтение):
  - Таблица «неснижаемый остаток производство АС Фарм» (1pRT8ALdpE3JhJbstbigX2V48DyUMXX1awiBBnFOjChY):
      * вкладка «неснижаемый остаток от 26 авг»: мин. остатки по ИП (кол. B) и ЗЯ/ООО (кол. C)
      * вкладка «даты готовности»: текущая потребность ИП (кол. E) и дата поступления
  - Таблица «АС ФАРМ клод код» (1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms):
      * вкладка «остатки»: текущее Свободно ИП (кол. C, сумма по упаковкам), дата (кол. F) и произведено (кол. H)
      * вкладка «произв_стейт»: подстраховка произведено ИП
      * вкладка «остатки ЗЯ»: текущее Свободно ЗЯ (кол. C), дата (кол. F), поступило (кол. H), потребность (кол. I)
      * вкладка «потребность ЗЯ»: подстраховка потребности ЗЯ

Логика (одним сообщением в канал «АС Фарм изменения»):
  - remaining = max(0, potr - prod) — сколько штук ещё ждём от производства по текущей потребности.
  - projected = stock + remaining — прогнозный остаток после доделки текущей потребности.
  - Если остаток < минимума и projected >= минимума
      -> «запросить у @PashaTechnique01 дату готовности» (текущей потребности хватит, чтобы закрыть минимум)
  - Если остаток < минимума и projected < минимума (даже с доделкой не хватит, либо потребность уже закрыта)
      -> «передать доп потребность на производство»
  - Периодичность на каждый артикул (правило владелицы 04.12.2026):
      * Новый провал ниже минимума -> алерт сразу в ближайший вечерний прогон (17:30 МСК).
      * Следующие 6 дней (< 7 дн.) -> по этому артикулу молчим (1 раза в неделю достаточно).
      * Через 7 дней пересмотр:
          - остаток вернулся >= минимума -> снимаем с контроля, молчим;
          - за неделю есть движение (вырос остаток, выросло «произведено», добавлена/увеличена потребность,
            появилась/обновилась дата готовности или статус улучшился до ожидания производства) -> молчим,
            сдвигаем окно пересмотра ещё на 7 дней;
          - за неделю ничего не сдвинулось (те же цифры или остаток упал ещё ниже без реакции производства)
            -> повторный алерт с пометкой «без изменений за неделю».
  - Соблюдает правило тихих часов МСК (будни 09:00–19:59 со звуком, ночи/выходные без звука).
"""
from __future__ import annotations

import copy
import datetime
import fcntl
import html
import json
import os
import re
import ssl
import sys
import traceback
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("MIN_STOCK_ROOT") or "/root/asfarm_jobs")
LOCK_PATH = ROOT / "min-stock-watchdog.lock"
STATE_PATH = Path(os.environ.get("MIN_STOCK_STATE") or (ROOT / "min-stock-watchdog-state.json"))
LAST_JSON = ROOT / "min-stock-watchdog-last.json"
LAST_LOG = ROOT / "min-stock-watchdog-last.log"

MSK = ZoneInfo("Europe/Moscow")
CTX = ssl._create_unverified_context()

DG = "1pRT8ALdpE3JhJbstbigX2V48DyUMXX1awiBBnFOjChY"
MIN_TAB = "неснижаемый остаток от 26 авг"
DG_TAB = "даты готовности"

SID = "1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"
OST_TAB = "остатки"
ZYA_TAB = "остатки ЗЯ"
ZYA_POTR_TAB = "потребность ЗЯ"

ALIAS = {"orallubrikant": "spraydlyapolostyrta"}
COOLDOWN_DAYS = 7

_LOG_LINES: list[str] = []


def log(msg: str) -> None:
    ts = datetime.datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S")
    _LOG_LINES.append(f"[{ts}] {msg}")


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except Exception:
        pass
    tmp.replace(path)


def flush_log() -> None:
    try:
        LAST_LOG.write_text("\n".join(_LOG_LINES) + "\n", encoding="utf-8")
        LAST_LOG.chmod(0o600)
    except Exception:
        pass


def canon(a: str | None) -> str:
    s = (a or "").strip().lower()
    return ALIAS.get(s, s)


def num(x) -> int:
    if x is None:
        return 0
    if isinstance(x, (int, float)):
        return int(round(x))
    s = str(x).strip()
    neg = s.startswith("-")
    head = s.split(",")[0].split(".")[0]
    d = re.sub(r"[^\d]", "", head)
    if not d:
        return 0
    return -int(d) if neg else int(d)


def fmt_int(n: int) -> str:
    return f"{int(n):,}".replace(",", " ")


def extract_stamp(title: str) -> str:
    m = re.search(r"(\d{2}\.\d{2})\.\d{4}(?:\s+(\d{2}:\d{2}))?", title or "")
    if not m:
        return ""
    return f"{m.group(1)} {m.group(2)}".strip() if m.group(2) else m.group(1)


def clean_ready_date(val) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if not s or s.lower() in ("none", "nan", "-"):
        return ""
    return re.sub(r"\s+", " ", s)[:40]


def get_token(sa_raw) -> str:
    from google.oauth2 import service_account
    import google.auth.transport.requests as gtr

    sa = json.loads(sa_raw) if isinstance(sa_raw, str) else sa_raw
    cr = service_account.Credentials.from_service_account_info(
        sa, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )
    cr.refresh(gtr.Request())
    return cr.token


def gget(tok: str, book: str, rng: str) -> list[list]:
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{book}/values/{urllib.parse.quote(rng)}?valueRenderOption=UNFORMATTED_VALUE"
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok})
    return json.loads(urllib.request.urlopen(req, context=CTX, timeout=30).read().decode("utf-8")).get("values", [])


def find_col(headers: list[str], *must_have: str, exclude: tuple[str, ...] = ()) -> int | None:
    for i, h in enumerate(headers):
        hl = str(h or "").strip().lower()
        if all(k in hl for k in must_have) and not any(ex in hl for ex in exclude):
            return i
    return None


def evaluate(
    min_rows: list[list],
    dg_rows: list[list],
    ost_rows: list[list],
    ps_rows: list[list],
    zya_rows: list[list],
    zya_potr_rows: list[list],
) -> dict:
    if not min_rows or len(min_rows) < 2:
        raise RuntimeError("Вкладка неснижаемого остатка пуста")
    mh = [str(x or "").strip().lower() for x in min_rows[0]]
    i_min_ip = find_col(mh, "несниж", exclude=("ооо", "зя"))
    i_min_zya = find_col(mh, "ооо")
    if i_min_zya is None:
        i_min_zya = find_col(mh, "зя")
    if i_min_ip is None:
        i_min_ip = 1
    if i_min_zya is None:
        i_min_zya = 2

    # --- ИП: остатки (сумма по упаковкам) + произведено + потребность + дата готовности ---
    ip_stamp = extract_stamp(str(ost_rows[0][0]) if (ost_rows and ost_rows[0]) else "")
    ip_stock: dict[str, int] = {}
    ip_prod: dict[str, int] = {}
    ip_potr: dict[str, int] = {}
    ip_ready: dict[str, str] = {}

    for r in ost_rows[2:]:
        art = str(r[1] if len(r) > 1 else "").strip()
        if not art or art.upper() == "ИТОГО" or "нов" in art.lower():
            continue
        c = canon(art)
        ip_stock[c] = ip_stock.get(c, 0) + num(r[2] if len(r) > 2 else 0)
        rd = clean_ready_date(r[5] if len(r) > 5 else "")
        if rd and c not in ip_ready:
            ip_ready[c] = rd
        h = num(r[7] if len(r) > 7 else 0)
        if h > 0 or c not in ip_prod:
            ip_prod[c] = max(ip_prod.get(c, 0), h)
        if len(r) > 8 and str(r[8]).strip() != "":
            ip_potr.setdefault(c, num(r[8]))

    # Подстраховка prod из произв_стейт
    ps_prod: dict[str, int] = {}
    for pr in ps_rows:
        if pr and pr[0]:
            ka = canon(str(pr[0]).split("|")[0])
            if ka:
                ps_prod[ka] = ps_prod.get(ka, 0) + num(pr[2] if len(pr) > 2 else 0)
    for k, v in ps_prod.items():
        if v > ip_prod.get(k, 0):
            ip_prod[k] = v

    # Главный источник потребности и даты готовности ИП — вкладка «даты готовности»
    if dg_rows:
        dgh = [str(x or "").strip().lower() for x in dg_rows[0]]
        dg_ia = find_col(dgh, "артикул")
        dg_ip = find_col(dgh, "потребность")
        dg_id = find_col(dgh, "дата", "поступ")
        if dg_ia is not None and dg_ip is not None:
            seen_dg: set[str] = set()
            for r in dg_rows[1:]:
                art = str(r[dg_ia] if len(r) > dg_ia else "").strip()
                if not art or art.lower() == "тотал":
                    continue
                c = canon(art)
                if dg_id is not None and len(r) > dg_id:
                    rd = clean_ready_date(r[dg_id])
                    if rd:
                        ip_ready[c] = rd
                if c in seen_dg:
                    continue
                seen_dg.add(c)
                if len(r) > dg_ip and str(r[dg_ip]).strip() != "":
                    ip_potr[c] = num(r[dg_ip])

    # --- ЗЯ: остатки ЗЯ + поступило + потребность ЗЯ + дата ---
    zya_stamp = extract_stamp(str(zya_rows[0][0]) if (zya_rows and zya_rows[0]) else "")
    zya_stock: dict[str, int] = {}
    zya_prod: dict[str, int] = {}
    zya_potr: dict[str, int] = {}
    zya_ready: dict[str, str] = {}

    for r in zya_rows[2:]:
        art = str(r[1] if len(r) > 1 else "").strip()
        if not art or art.upper() == "ИТОГО":
            continue
        c = canon(art)
        zya_stock[c] = zya_stock.get(c, 0) + num(r[2] if len(r) > 2 else 0)
        rd = clean_ready_date(r[5] if len(r) > 5 else "")
        if rd and c not in zya_ready:
            zya_ready[c] = rd
        zya_prod[c] = max(zya_prod.get(c, 0), num(r[7] if len(r) > 7 else 0))
        if len(r) > 8 and str(r[8]).strip() != "":
            zya_potr[c] = num(r[8])

    for r in zya_potr_rows[2:]:
        art = str(r[0] if len(r) > 0 else "").strip()
        if not art or art.lower() == "тотал":
            continue
        c = canon(art)
        if c not in zya_potr and len(r) > 2 and str(r[2]).strip() != "":
            zya_potr[c] = num(r[2])

    ip_alerts: list[dict] = []
    zya_alerts: list[dict] = []

    for r in min_rows[1:]:
        art = str(r[0] if len(r) > 0 else "").strip()
        if not art or art.lower() in ("итого", "тотал"):
            continue
        c = canon(art)
        note_tag = " ".join(str(x or "").strip() for x in r[3:] if str(x or "").strip()).lower()
        is_new = "новинк" in note_tag

        min_ip = num(r[i_min_ip] if len(r) > i_min_ip else 0)
        if min_ip > 0:
            cur = ip_stock.get(c, 0)
            if cur < min_ip:
                prod = ip_prod.get(c, 0)
                potr = ip_potr.get(c, 0)
                remaining = max(0, potr - prod)
                projected = cur + remaining
                if remaining > 0 and projected >= min_ip:
                    action = "ask_pasha"
                elif remaining > 0:
                    action = "extra_demand_with_pending"
                else:
                    action = "extra_demand"
                ip_alerts.append({
                    "sku": art,
                    "stock": cur,
                    "min": min_ip,
                    "prod": prod,
                    "potr": potr,
                    "remaining": remaining,
                    "projected": projected,
                    "ready_date": ip_ready.get(c, ""),
                    "is_new": is_new,
                    "action": action,
                })

        min_zya = num(r[i_min_zya] if len(r) > i_min_zya else 0)
        if min_zya > 0:
            cur_z = zya_stock.get(c, 0)
            if cur_z < min_zya:
                prod_z = zya_prod.get(c, 0)
                potr_z = zya_potr.get(c, 0)
                remaining_z = max(0, potr_z - prod_z)
                projected_z = cur_z + remaining_z
                if remaining_z > 0 and projected_z >= min_zya:
                    action_z = "ask_pasha"
                elif remaining_z > 0:
                    action_z = "extra_demand_with_pending"
                else:
                    action_z = "extra_demand"
                zya_alerts.append({
                    "sku": art,
                    "stock": cur_z,
                    "min": min_zya,
                    "prod": prod_z,
                    "potr": potr_z,
                    "remaining": remaining_z,
                    "projected": projected_z,
                    "ready_date": zya_ready.get(c, ""),
                    "is_new": is_new,
                    "action": action_z,
                })

    ip_alerts.sort(key=lambda x: (x["stock"] / x["min"], x["sku"].lower()))
    zya_alerts.sort(key=lambda x: (x["stock"] / x["min"], x["sku"].lower()))

    return {
        "ip_stamp": ip_stamp,
        "zya_stamp": zya_stamp,
        "ip_alerts": ip_alerts,
        "zya_alerts": zya_alerts,
    }


def _item_snapshot(item: dict) -> dict:
    return {
        "stock": int(item["stock"]),
        "min": int(item["min"]),
        "prod": int(item["prod"]),
        "potr": int(item["potr"]),
        "action": str(item["action"]),
        "ready_date": str(item.get("ready_date") or ""),
    }


def _has_progressed(prev: dict, cur: dict) -> bool:
    """True, если за неделю есть реальное движение по позиции (не стоит на месте и не падает без действий)."""
    if cur["stock"] > prev.get("stock", 0):
        return True
    if cur["potr"] > prev.get("potr", 0):
        return True
    if cur["prod"] > prev.get("prod", 0):
        return True
    if cur["ready_date"] and cur["ready_date"] != str(prev.get("ready_date") or ""):
        return True
    if prev.get("action") in ("extra_demand", "extra_demand_with_pending") and cur["action"] == "ask_pasha":
        return True
    return False


def apply_weekly_filter(
    ev: dict,
    state: dict,
    today: datetime.date,
    cooldown_days: int = COOLDOWN_DAYS,
    force_all: bool = False,
) -> tuple[dict, dict, dict]:
    """Применяет правило 1 раз/неделю на артикул + пересмотр через 7 дней.

    Возвращает (filtered_ev, updated_items, stats).
    """
    today_iso = today.isoformat()
    prev_items: dict[str, dict] = copy.deepcopy(state.get("items") or {})
    updated_items: dict[str, dict] = {}
    due_ip: list[dict] = []
    due_zya: list[dict] = []
    stats = {"new": 0, "weekly_unchanged": 0, "cooldown_skip": 0, "changed_silence": 0, "recovered": 0}

    current_keys: set[str] = set()
    for contour, alerts, due_list in (
        ("ip", ev["ip_alerts"], due_ip),
        ("zya", ev["zya_alerts"], due_zya),
    ):
        for raw_item in alerts:
            item = dict(raw_item)
            key = f"{contour}:{canon(item['sku'])}"
            current_keys.add(key)
            cur_snap = _item_snapshot(item)
            rec = prev_items.get(key)

            if force_all or rec is None:
                item["alert_reason"] = "new"
                due_list.append(item)
                stats["new"] += 1
                updated_items[key] = {
                    "sku": item["sku"],
                    "contour": contour,
                    "first_alerted_at": (rec or {}).get("first_alerted_at") or today_iso,
                    "last_alerted_at": today_iso,
                    "last_reviewed_at": today_iso,
                    "snapshot": cur_snap,
                }
                continue

            rev_str = rec.get("last_reviewed_at") or rec.get("last_alerted_at") or today_iso
            try:
                last_rev = datetime.date.fromisoformat(rev_str[:10])
            except ValueError:
                last_rev = today
            elapsed = (today - last_rev).days

            if elapsed < cooldown_days:
                # Внутри 7-дневного окна — молчим и сохраняем исходный снимок до пересмотра
                stats["cooldown_skip"] += 1
                updated_items[key] = rec
                continue

            # Прошло >= 7 дней — пересматриваем
            prev_snap = rec.get("snapshot") or {}
            if _has_progressed(prev_snap, cur_snap):
                # Есть реальные изменения за неделю — молчим и двигаем окно пересмотра ещё на 7 дней
                stats["changed_silence"] += 1
                new_rec = dict(rec)
                new_rec["last_reviewed_at"] = today_iso
                new_rec["snapshot"] = cur_snap
                updated_items[key] = new_rec
            else:
                # Ничего не поменялось (или остаток упал ещё ниже без реакции) — повторный алерт
                item["alert_reason"] = "weekly_unchanged"
                due_list.append(item)
                stats["weekly_unchanged"] += 1
                new_rec = dict(rec)
                new_rec["last_alerted_at"] = today_iso
                new_rec["last_reviewed_at"] = today_iso
                new_rec["snapshot"] = cur_snap
                updated_items[key] = new_rec

    stats["recovered"] = len(set(prev_items.keys()) - current_keys)

    filtered_ev = {
        "ip_stamp": ev["ip_stamp"],
        "zya_stamp": ev["zya_stamp"],
        "ip_alerts": due_ip,
        "zya_alerts": due_zya,
    }
    return filtered_ev, updated_items, stats


def format_message(ev: dict) -> str:
    ip_alerts = ev["ip_alerts"]
    zya_alerts = ev["zya_alerts"]
    if not ip_alerts and not zya_alerts:
        return ""

    def render_line(item: dict) -> str:
        sku = html.escape(item["sku"])
        tags = []
        if item.get("is_new"):
            tags.append("новинка")
        if item.get("alert_reason") == "weekly_unchanged":
            tags.append("без изменений за неделю")
        tag = f" ({', '.join(tags)})" if tags else ""
        pct_str = f"{round(item['prod'] * 100 / item['potr'])}%" if item["potr"] > 0 else "0%"
        if item["action"] == "ask_pasha":
            tail = (
                f"ждём ещё {fmt_int(item['remaining'])} (вып. {pct_str}: {fmt_int(item['prod'])}/{fmt_int(item['potr'])}) "
                f"— запросить у @PashaTechnique01 дату готовности"
            )
        elif item["action"] == "extra_demand_with_pending":
            tail = (
                f"ждём ещё {fmt_int(item['remaining'])} (вып. {pct_str}), но с ними будет {fmt_int(item['projected'])} &lt; {fmt_int(item['min'])} "
                f"— передать доп потребность на производство"
            )
        elif item["potr"] > 0:
            tail = f"потребность выполнена ({fmt_int(item['prod'])}/{fmt_int(item['potr'])}) — передать доп потребность на производство"
        else:
            tail = "потребность не задана (0) — передать доп потребность на производство"
        return f"• <b>{sku}</b>{tag}: остаток {fmt_int(item['stock'])} (мин. {fmt_int(item['min'])}) · {tail}"

    parts = ["<b>Неснижаемый остаток — ниже минимума</b>"]
    if ip_alerts:
        st = f" (снимок {ev['ip_stamp']})" if ev.get("ip_stamp") else ""
        parts.append(f"\n<b>ИП</b>{st}:")
        parts.extend(render_line(it) for it in ip_alerts)
    if zya_alerts:
        st = f" (снимок {ev['zya_stamp']})" if ev.get("zya_stamp") else ""
        parts.append(f"\n<b>ЗЯ</b>{st}:")
        parts.extend(render_line(it) for it in zya_alerts)

    return "\n".join(parts)


def send_telegram(tg_tok: str, chat_id: str, text: str, silent: bool) -> dict:
    body = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": silent,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{tg_tok}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    res = json.loads(urllib.request.urlopen(req, context=CTX, timeout=30).read().decode("utf-8"))
    msg_id = (res.get("result") or {}).get("message_id")
    if res.get("ok") is not True or not msg_id:
        raise RuntimeError(f"Telegram sendMessage failed: {res}")
    return {"ok": True, "chat_id": chat_id, "message_id": msg_id, "silent": silent}


def run() -> dict:
    dry = os.environ.get("DRY") == "1"
    force = os.environ.get("FORCE_SEND") == "1"
    seed_weekly = os.environ.get("SEED_WEEKLY") == "1"
    now_msk = datetime.datetime.now(MSK)
    today = now_msk.date()
    today_iso = today.isoformat()

    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tok = get_token(cfg["GSHEETS_SA_JSON"])

    min_rows = gget(tok, DG, f"{MIN_TAB}!A1:G150")
    dg_rows = gget(tok, DG, f"{DG_TAB}!A1:I150")
    ost_rows = gget(tok, SID, f"{OST_TAB}!A1:K150")
    ps_rows = gget(tok, SID, "произв_стейт!A1:D500")
    zya_rows = gget(tok, SID, f"{ZYA_TAB}!A1:K100")
    zya_potr_rows = gget(tok, SID, f"{ZYA_POTR_TAB}!A1:D100")

    ev = evaluate(min_rows, dg_rows, ost_rows, ps_rows, zya_rows, zya_potr_rows)
    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}

    if seed_weekly:
        seed_date = (os.environ.get("SEED_DATE") or state.get("last_sent_date") or today_iso)[:10]
        seeded_items: dict[str, dict] = {}
        for contour, alerts in (("ip", ev["ip_alerts"]), ("zya", ev["zya_alerts"])):
            for item in alerts:
                key = f"{contour}:{canon(item['sku'])}"
                seeded_items[key] = {
                    "sku": item["sku"],
                    "contour": contour,
                    "first_alerted_at": seed_date,
                    "last_alerted_at": seed_date,
                    "last_reviewed_at": seed_date,
                    "snapshot": _item_snapshot(item),
                }
        new_state = dict(state)
        new_state["items"] = seeded_items
        new_state["weekly_seeded_at"] = now_msk.isoformat()
        if not dry:
            atomic_json(STATE_PATH, new_state)
        return {
            "ok": True,
            "action": "weekly_seeded",
            "seed_date": seed_date,
            "seeded_count": len(seeded_items),
            "ip_low": len(ev["ip_alerts"]),
            "zya_low": len(ev["zya_alerts"]),
            "checked_at": now_msk.isoformat(),
        }

    filtered_ev, updated_items, stats = apply_weekly_filter(ev, state, today, COOLDOWN_DAYS, force_all=force)
    text = format_message(filtered_ev)
    log(
        f"checked: total_low={len(ev['ip_alerts']) + len(ev['zya_alerts'])}, "
        f"due={len(filtered_ev['ip_alerts']) + len(filtered_ev['zya_alerts'])}, "
        f"stats={stats}, ip_stamp={ev['ip_stamp']}, zya_stamp={ev['zya_stamp']}"
    )

    if not text:
        if not dry and updated_items != (state.get("items") or {}):
            new_state = dict(state)
            new_state["items"] = updated_items
            new_state["updated_at"] = now_msk.isoformat()
            atomic_json(STATE_PATH, new_state)
        action_name = "all_ok" if (len(ev["ip_alerts"]) + len(ev["zya_alerts"]) == 0) else "weekly_quiet"
        return {
            "ok": True,
            "action": action_name,
            "dry": dry,
            "ip_low": len(ev["ip_alerts"]),
            "zya_low": len(ev["zya_alerts"]),
            "due_ip": 0,
            "due_zya": 0,
            "stats": stats,
            "checked_at": now_msk.isoformat(),
        }

    if dry:
        log("[DRY] preview:\n" + text)
        return {
            "ok": True,
            "action": "dry_preview",
            "dry": True,
            "ip_low": len(ev["ip_alerts"]),
            "zya_low": len(ev["zya_alerts"]),
            "due_ip": len(filtered_ev["ip_alerts"]),
            "due_zya": len(filtered_ev["zya_alerts"]),
            "stats": stats,
            "ip_stamp": ev["ip_stamp"],
            "zya_stamp": ev["zya_stamp"],
            "preview": text,
            "checked_at": now_msk.isoformat(),
        }

    sys.path.insert(0, str(ROOT))
    from notify import automatic_alert_silent

    tg_tok = str(cfg.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = str(os.environ.get("MIN_STOCK_CHAT_ID") or cfg.get("TELEGRAM_CHAT_ID") or "").strip()
    if not tg_tok or not chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")

    silent = automatic_alert_silent(now_msk)
    receipt = send_telegram(tg_tok, chat_id, text, silent)
    log(f"sent Telegram message_id={receipt['message_id']} chat={chat_id} silent={silent}")

    new_state = dict(state)
    new_state.update({
        "last_sent_date": today_iso,
        "last_message_id": receipt["message_id"],
        "ip_low": len(ev["ip_alerts"]),
        "zya_low": len(ev["zya_alerts"]),
        "due_ip": len(filtered_ev["ip_alerts"]),
        "due_zya": len(filtered_ev["zya_alerts"]),
        "sent_at": now_msk.isoformat(),
        "items": updated_items,
    })
    atomic_json(STATE_PATH, new_state)

    return {
        "ok": True,
        "action": "alert_sent",
        "dry": False,
        "ip_low": len(ev["ip_alerts"]),
        "zya_low": len(ev["zya_alerts"]),
        "due_ip": len(filtered_ev["ip_alerts"]),
        "due_zya": len(filtered_ev["zya_alerts"]),
        "stats": stats,
        "ip_stamp": ev["ip_stamp"],
        "zya_stamp": ev["zya_stamp"],
        "telegram": receipt,
        "checked_at": now_msk.isoformat(),
    }


def main() -> int:
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, "a") as lf:
        try:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            res = {"ok": True, "action": "locked_skip", "checked_at": datetime.datetime.now(MSK).isoformat()}
            print(json.dumps(res, ensure_ascii=False))
            return 0
        try:
            res = run()
            atomic_json(LAST_JSON, res)
            flush_log()
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except Exception as exc:
            err = f"{type(exc).__name__}: {str(exc)[:300]}"
            log("ERROR: " + err)
            log(traceback.format_exc()[-800:])
            res = {"ok": False, "error": err, "checked_at": datetime.datetime.now(MSK).isoformat()}
            atomic_json(LAST_JSON, res)
            flush_log()
            print(json.dumps(res, ensure_ascii=False))
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
