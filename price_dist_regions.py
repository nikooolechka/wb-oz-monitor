#!/usr/bin/env python3
"""Ежемесячный генератор и публикатор дашборда «Цены покупок по регионам (Ozon + WB)».

Собирает закрытый календарный месяц:
- Ozon: Seller API `/v1/report/postings/create` (FBO + FBS, границы месяца по МСК)
  + `/v3/posting/fbo/list` и `/v4/posting/fbs/list` (акции для фильтра «блогер»).
- Wildberries: Finance API `/api/finance/v1/sales-reports/list` + `/detailed`
  (строки `sellerOperName == "Продажа"`, цена `retailAmount` = «Вайлдберриз реализовал Товар (Пр)»,
  регион из `ppvzOfficeName`, только `country == "Россия"`, без фильтра выкупов и битого потолка).

Сохраняет компактный JSON месяца (точные медианы, мин–макс и 25 ₽ бины без потери точности),
пересобирает единый интерактивный дашборд `ceny-regiony.html` (переключение Ozon/WB, выбор
любого месяца и режим сравнения нескольких месяцев по регионам с таблицей сдвигов медиан и
наложенными гистограммами по 25 ₽), публикует в Yandex Object Storage (AWS SigV4, public-read)
с обязательной перепроверкой SHA-256 по публичному URL и обновляет `docs/automations.json`.

Логи выводятся в stderr; stdout — строго одна JSON-квитанция для n8n и gen_automations.py.
"""
from __future__ import annotations

import argparse
import base64
import calendar
import csv
import datetime as dt
import hashlib
import hmac
import html
import io
import json
import os
import re
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

MSK = dt.timezone(dt.timedelta(hours=3))
CTX = ssl._create_unverified_context()

WB_DASH_SHEET_ID = "1Uf4vxCEImkqDLJSOFSireJFX1srE_8H1QS3GfBr8RZw"
GITHUB_PAGES_REPO = "nikooolechka/nikooolechka.github.io"
GITHUB_AUTOMATIONS_PATH = "docs/automations.json"
DEFAULT_S3_BUCKET = "asfarm-analiz-pc"
S3_ENDPOINT = "https://storage.yandexcloud.net"
S3_REGION = "ru-central1"
DASHBOARD_FILENAME = "ceny-regiony.html"
BIN_WIDTH = 25

MONTH_NOM = {
    1: "январь", 2: "февраль", 3: "март", 4: "апрель",
    5: "май", 6: "июнь", 7: "июль", 8: "август",
    9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
}
MONTH_GEN = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}
MONTH_SHORT = {
    1: "янв", 2: "фев", 3: "мар", 4: "апр",
    5: "май", 6: "июн", 7: "июл", 8: "авг",
    9: "сент", 10: "окт", 11: "ноя", 12: "дек",
}

OZ_FOREIGN_CLUSTERS = {
    "Беларусь", "Астана", "Алматы", "Казахстан",
    "Узбекистан", "Кыргызстан", "Киргизия",
    "Армения", "Грузия", "Таджикистан", "Азербайджан",
}

WB_LEGACY_REGION_FIX = {
    "Республика Марий": "Республика Марий Эл",
    "Республика Северная": "Республика Северная Осетия — Алания",
    "федеральная территория": "Сириус (ФТ)",
}

WB_REGION_PATTERNS: list[tuple[str, str | None]] = [
    (r"^(?:г\.?\s*)?Москва\b", "Москва"),
    (r"^(?:г\.?\s*)?Санкт-Петербург\b", "Санкт-Петербург"),
    (r"^(?:г\.?\s*)?Севастополь\b", "Севастополь"),
    (r"^(?:Ф|ф)едеральная территория Сириус\b", "Сириус (ФТ)"),
    (r"^(?:Ф|ф)едеральная территория\b", "Сириус (ФТ)"),
    (r"^Республика Северная Осетия[\s\-—]*Алания\b", "Республика Северная Осетия — Алания"),
    (r"^Республика Марий Эл\b", "Республика Марий Эл"),
    (r"^Республика Саха\s*\(Якутия\)", "Республика Саха (Якутия)"),
    (r"^Республика Саха[\s\-—]*Якутия\b", "Республика Саха (Якутия)"),
    (r"^Ханты-Мансийский автономный округ(?:\s*[-—]\s*Югра)?", "Ханты-Мансийский автономный округ"),
    (r"^Ямало-Ненецкий автономный округ\b", "Ямало-Ненецкий автономный округ"),
    (r"^Чукотский автономный округ\b", "Чукотский автономный округ"),
    (r"^Ненецкий автономный округ\b", "Ненецкий автономный округ"),
    (r"^Еврейская автономная область\b", "Еврейская автономная область"),
    (r"^Кемеровская область(?:\s*[-—]\s*Кузбасс)?", "Кемеровская область"),
    (r"^Чувашская Республика(?:\s*[-—]\s*Чувашия)?", "Чувашская Республика"),
    (r"^Кабардино-Балкарская Республика\b", "Кабардино-Балкарская Республика"),
    (r"^Карачаево-Черкесская Республика\b", "Карачаево-Черкесская Республика"),
    (r"^Удмуртская Республика\b", "Удмуртская Республика"),
    (r"^Чеченская Республика\b", "Чеченская Республика"),
    (r"^Донецкая Народная Республика\b", "Донецкая Народная Республика"),
    (r"^Луганская Народная Республика\b", "Луганская Народная Республика"),
    (r"^([А-ЯЁа-яё\-]+)\s+область\b", None),
    (r"^([А-ЯЁа-яё\-]+)\s+край\b", None),
    (r"^Республика\s+([А-ЯЁа-яё\-]+)\b", None),
    (r"^([А-ЯЁа-яё\-]+)\s+[Рр]еспублика\b", None),
]


def log(msg: str) -> None:
    ts = dt.datetime.now(MSK).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def parse_ym(ym_str: str | None = None, now: dt.datetime | None = None) -> tuple[int, int]:
    if ym_str:
        m = re.fullmatch(r"(\d{4})-(\d{2})", ym_str.strip())
        if not m:
            raise ValueError(f"Неверный формат месяца '{ym_str}', ожидается YYYY-MM")
        y, mo = int(m.group(1)), int(m.group(2))
        if not (1 <= mo <= 12):
            raise ValueError(f"Неверный номер месяца: {mo}")
        return y, mo
    now = now or dt.datetime.now(MSK)
    if now.month == 1:
        return now.year - 1, 12
    return now.year, now.month - 1


def month_bounds(year: int, month: int) -> dict[str, Any]:
    last_d = calendar.monthrange(year, month)[1]
    first_date = dt.date(year, month, 1)
    last_date = dt.date(year, month, last_d)
    start_msk = dt.datetime(year, month, 1, 0, 0, 0, tzinfo=MSK)
    end_msk = dt.datetime(year, month, last_d, 23, 59, 59, tzinfo=MSK)
    start_utc = start_msk.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end_utc = end_msk.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    ym = f"{year:04d}-{month:02d}"
    return {
        "year": year,
        "month": month,
        "ym": ym,
        "label_nom": f"{MONTH_NOM[month]} {year}",
        "label_cap": f"{MONTH_NOM[month].capitalize()} {year}",
        "label_short": f"{MONTH_SHORT[month].capitalize()} {year}",
        "label_short_low": f"{MONTH_SHORT[month]} {year}",
        "label_gen": f"{MONTH_GEN[month]} {year}",
        "first_date": first_date.isoformat(),
        "last_date": last_date.isoformat(),
        "oz_from_utc": start_utc,
        "oz_to_utc": end_utc,
        "filename": f"ceny-regiony-{ym}.html",
    }


def load_config(config_dir: Path) -> dict[str, str]:
    cfg: dict[str, str] = {}
    for fn in ("config.json", "status-config.json", "price-regions-s3.json"):
        p = config_dir / fn
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                for k, v in data.items():
                    if isinstance(v, str) and v.strip():
                        cfg[k] = v.strip()
                    elif isinstance(v, (int, float)):
                        cfg[k] = str(v)
            except Exception as e:
                log(f"Предупреждение при чтении {p}: {e}")
    for k in (
        "OZON_CLIENT_ID", "OZON_API_KEY", "WB_FIN_TOKEN",
        "WB_FIN_TOKEN_SHEET_ID", "WB_FIN_TOKEN_RANGE",
        "GSHEETS_SA_JSON", "GSHEETS_SA_FILE",
        "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_BUCKET",
        "STATUS_PAT", "TELEGRAM_BOT_TOKEN", "OWNER_DM_CHAT_ID", "TELEGRAM_CHAT_ID",
    ):
        v = os.environ.get(k, "").strip()
        if v:
            cfg[k] = v
    cfg.setdefault("S3_BUCKET", DEFAULT_S3_BUCKET)
    return cfg


def resolve_wb_fin_token(cfg: dict[str, str]) -> str:
    tok = cfg.get("WB_FIN_TOKEN", "").strip()
    if tok:
        return tok
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    sa_file = cfg.get("GSHEETS_SA_FILE", "").strip()
    sa_json = cfg.get("GSHEETS_SA_JSON", "").strip()
    if sa_file and Path(sa_file).exists():
        creds = service_account.Credentials.from_service_account_file(
            sa_file, scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
        )
    elif sa_json:
        creds = service_account.Credentials.from_service_account_info(
            json.loads(sa_json), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
        )
    else:
        raise RuntimeError("Нет WB_FIN_TOKEN и нет GSHEETS_SA_JSON/GSHEETS_SA_FILE для чтения токена WB Dashboard")
    svc = build("sheets", "v4", credentials=creds, cache_discovery=False)
    sheet_id = cfg.get("WB_FIN_TOKEN_SHEET_ID", WB_DASH_SHEET_ID).strip()
    token_range = cfg.get("WB_FIN_TOKEN_RANGE", "").strip()
    if not token_range:
        raise RuntimeError("Нет WB_FIN_TOKEN и не задан WB_FIN_TOKEN_RANGE в конфиге")
    vals = svc.spreadsheets().values().get(spreadsheetId=sheet_id, range=token_range).execute().get("values", [])
    if not vals or not vals[0] or not str(vals[0][0]).strip():
        raise RuntimeError("Не удалось прочитать WB Finance токен из настроенной таблицы")
    return str(vals[0][0]).strip()


def _http_json(url: str, headers: dict[str, str], body: Any = None, method: str | None = None,
               timeout: int = 120, retries: int = 4) -> tuple[int, Any, dict[str, str]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    meth = method or ("POST" if body is not None else "GET")
    last_err = ""
    for att in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers, method=meth)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                raw = r.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else None
                return r.status, parsed, dict(r.headers)
        except urllib.error.HTTPError as e:
            err_txt = e.read().decode("utf-8", "ignore")[:500]
            hdrs = dict(e.headers or {})
            if e.code in (500, 502, 503, 504) and att + 1 < retries:
                time.sleep(3 * (att + 1))
                last_err = f"HTTP {e.code}: {err_txt}"
                continue
            return e.code, err_txt, hdrs
        except Exception as e:
            last_err = str(e)[:200]
            if att + 1 < retries:
                time.sleep(3 * (att + 1))
                continue
            raise RuntimeError(f"HTTP error {url}: {last_err}") from e
    raise RuntimeError(f"HTTP retries exhausted {url}: {last_err}")


# ── OZON COLLECTOR & PROCESSOR ───────────────────────────────────────────────

def oz_post(path: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
    for att in range(5):
        st, data, _ = _http_json("https://api-seller.ozon.ru" + path, headers, body=body, timeout=90, retries=2)
        if st == 200:
            return data
        if st == 429 and att < 4:
            time.sleep(4 * (att + 1))
            continue
        raise RuntimeError(f"Ozon {path} HTTP {st}: {str(data)[:400]}")
    raise RuntimeError(f"Ozon {path} rate-limited")


def fetch_ozon_report_csv(date_from_utc: str, date_to_utc: str, schema: str,
                          headers: dict[str, str]) -> list[dict[str, str]]:
    body = {
        "filter": {
            "processed_at_from": date_from_utc,
            "processed_at_to": date_to_utc,
            "delivery_schema": [schema],
        },
        "language": "DEFAULT",
        "with": {"analytics_data": True, "financial_data": True},
    }
    res = oz_post("/v1/report/postings/create", body, headers)
    code = (res.get("result") or {}).get("code")
    if not code:
        raise RuntimeError(f"Ozon report/create ({schema}) не вернул code: {res}")
    for _ in range(75):
        time.sleep(2.5)
        info = oz_post("/v1/report/info", {"code": code}, headers).get("result") or {}
        status = info.get("status")
        if status == "success" and info.get("file"):
            req = urllib.request.Request(info["file"])
            with urllib.request.urlopen(req, timeout=120, context=CTX) as r:
                raw = r.read().decode("utf-8-sig", "ignore")
            return list(csv.DictReader(io.StringIO(raw), delimiter=";"))
        if status == "failed":
            raise RuntimeError(f"Ozon report ({schema}) failed: {info}")
    raise TimeoutError(f"Ozon report ({schema}) timeout")


def fetch_ozon_actions(date_from_utc: str, date_to_utc: str,
                       headers: dict[str, str]) -> dict[str, list[str]]:
    actions_map: dict[str, list[str]] = {}
    for path in ("/v3/posting/fbo/list", "/v4/posting/fbs/list"):
        cursor = ""
        pages = 0
        seen_cursors: set[str] = set()
        while True:
            b: dict[str, Any] = {
                "dir": "ASC",
                "filter": {"since": date_from_utc, "to": date_to_utc},
                "limit": 100,
                "with": {"analytics_data": False, "financial_data": True},
            }
            if cursor:
                b["cursor"] = cursor
            res = oz_post(path, b, headers)
            posts = res.get("postings") or (res.get("result") or {}).get("postings") or []
            for p in posts:
                pn = str(p.get("posting_number") or "").strip()
                for fp in ((p.get("financial_data") or {}).get("products") or []):
                    acts = fp.get("actions") or []
                    if acts:
                        sku = str(fp.get("product_id") or "").strip()
                        actions_map[f"{pn}|{sku}"] = [str(a) for a in acts]
            pages += 1
            if not posts:
                break
            has_next = res.get("has_next")
            if has_next is None and isinstance(res.get("result"), dict):
                has_next = res["result"].get("has_next")
            next_cur = res.get("cursor") or (
                res["result"].get("cursor") if isinstance(res.get("result"), dict) else ""
            )
            if not has_next or not next_cur or next_cur in seen_cursors:
                break
            seen_cursors.add(next_cur)
            cursor = next_cur
        log(f"Ozon {path}: {pages} стр., actions={len(actions_map)}")
    return actions_map


def collect_ozon_raw(bounds: dict[str, Any], cfg: dict[str, str], cache_file: Path,
                     refresh: bool = False) -> dict[str, Any]:
    if cache_file.exists() and not refresh:
        log(f"Ozon кэш: {cache_file}")
        return json.loads(cache_file.read_text(encoding="utf-8"))
    cid = cfg.get("OZON_CLIENT_ID", "").strip()
    akey = cfg.get("OZON_API_KEY", "").strip()
    if not cid or not akey:
        raise RuntimeError("Нет OZON_CLIENT_ID / OZON_API_KEY")
    headers = {"Client-Id": cid, "Api-Key": akey, "Content-Type": "application/json"}
    log(f"Ozon: выгрузка FBO CSV за {bounds['ym']} ({bounds['oz_from_utc']} .. {bounds['oz_to_utc']})")
    fbo = fetch_ozon_report_csv(bounds["oz_from_utc"], bounds["oz_to_utc"], "fbo", headers)
    time.sleep(2.5)
    log(f"Ozon: выгрузка FBS CSV за {bounds['ym']}")
    fbs = fetch_ozon_report_csv(bounds["oz_from_utc"], bounds["oz_to_utc"], "fbs", headers)
    log(f"Ozon CSV: FBO={len(fbo)}, FBS={len(fbs)}; собираю акции для фильтра блогеров...")
    acts = fetch_ozon_actions(bounds["oz_from_utc"], bounds["oz_to_utc"], headers)
    payload = {"fbo": fbo, "fbs": fbs, "acts": acts}
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return payload


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace("\xa0", "").replace(" ", "").replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _int_median(sorted_prices: list[int]) -> int:
    n = len(sorted_prices)
    if n == 0:
        return 0
    m = n // 2
    if n % 2 == 1:
        return sorted_prices[m]
    return int(round((sorted_prices[m - 1] + sorted_prices[m]) / 2))


def _bins_from_prices(sorted_prices: list[int], binw: int = BIN_WIDTH) -> list[int]:
    """Плоский массив [bin_lo_0, cnt_0, bin_lo_1, cnt_1, ...] — экономит ~45% объёма JSON."""
    cnt: Counter[int] = Counter()
    for p in sorted_prices:
        cnt[(p // binw) * binw] += 1
    out: list[int] = []
    for k in sorted(cnt.keys()):
        out.append(k)
        out.append(cnt[k])
    return out


def _summarize_prices(prices: list[int], binw: int = BIN_WIDTH) -> list[Any]:
    """Компактный кортеж [n, med, min, max, flat_bins] с точными значениями."""
    sp = sorted(prices)
    return [
        len(sp),
        _int_median(sp),
        sp[0] if sp else 0,
        sp[-1] if sp else 0,
        _bins_from_prices(sp, binw),
    ]


def build_ozon_dataset(raw: dict[str, Any]) -> dict[str, Any]:
    rows = (raw.get("fbo") or []) + (raw.get("fbs") or [])
    acts = raw.get("acts") or {}
    excl: Counter[str] = Counter()
    stage1: list[tuple[str, str, str, float, float, int]] = []

    for r in rows:
        cur = (r.get("Код валюты покупателя") or "").strip().upper()
        cluster = (r.get("Кластер доставки") or "").strip()
        if (cur and cur != "RUB") or cluster in OZ_FOREIGN_CLUSTERS:
            excl["Валюта не рубли / СНГ"] += 1
            continue

        pn = (r.get("Номер отправления") or "").strip()
        sku = (r.get("SKU") or "").strip()
        row_acts = acts.get(f"{pn}|{sku}", [])
        if any("блогер" in a.lower() for a in row_acts):
            excl["Промокоды для блогеров"] += 1
            continue

        paid = _to_float(r.get("Оплачено покупателем"))
        ceil = _to_float(r.get("Сумма для расчета тарифа")) or 0.0
        qty_f = _to_float(r.get("Количество"))
        qty = max(1, int(round(qty_f))) if qty_f and qty_f > 0 else 1

        if paid is None or paid <= 0:
            excl["Нет цены оплаты"] += 1
            continue

        # В Ozon CSV «Оплачено покупателем» — цена за 1 шт, а «Сумма для расчета тарифа» — сумма за qty шт
        unit_paid = paid
        unit_ceil = (ceil / qty) if (qty > 1 and ceil > 0) else ceil

        if unit_paid <= 1.0:
            excl["Выкупы по 1 рубль"] += 1
            continue

        if unit_ceil > 0:
            spp = (unit_ceil - unit_paid) / unit_ceil
            if spp > 0.70:
                excl["Аномальный СПП выше 70%"] += 1
                continue
            if spp < 0:
                excl["Оплата выше предельной цены (СПП < 0)"] += 1
                continue

        art = (r.get("Артикул") or "").strip() or sku or "(без артикула)"
        name = (r.get("Название товара") or "").strip() or art
        reg = (r.get("Регион доставки") or "").strip() or "(не указан)"
        stage1.append((art, name, reg, unit_paid, unit_ceil, qty))

    by_art_ceil: dict[str, list[float]] = defaultdict(list)
    for art, _name, _reg, _paid, ceil, _qty in stage1:
        if ceil > 0:
            by_art_ceil[art].append(ceil)
    med_ceil = {a: statistics.median(v) for a, v in by_art_ceil.items() if v}

    prod_names: dict[str, Counter[str]] = defaultdict(Counter)
    prod_regs: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    kept_rows = 0
    all_regions: set[str] = set()
    max_qty_seen = 1

    for art, name, reg, unit_paid, unit_ceil, qty in stage1:
        if art in med_ceil and unit_ceil > 0 and unit_ceil < 0.5 * med_ceil[art]:
            excl["Битая предельная цена (выброс по товару)"] += 1
            continue
        kept_rows += 1
        max_qty_seen = max(max_qty_seen, qty)
        prod_names[art][name] += 1
        all_regions.add(reg)
        pr = int(round(unit_paid))
        for _ in range(qty):
            prod_regs[art][reg].append(pr)

    prods = []
    for art, rmap in prod_regs.items():
        regs_list = []
        all_prices: list[int] = []
        for reg, plist in rmap.items():
            plist.sort()
            all_prices.extend(plist)
            regs_list.append({
                "r": reg,
                "n": len(plist),
                "med": _int_median(plist),
                "p": plist,
            })
        regs_list.sort(key=lambda x: (-x["n"], x["r"]))
        best_name = prod_names[art].most_common(1)[0][0] if prod_names[art] else art
        prods.append({"art": art, "name": best_name, "n": len(all_prices), "regs": regs_list})
    prods.sort(key=lambda x: (-x["n"], x["art"]))

    excl_ordered = dict(sorted(excl.items(), key=lambda kv: -kv[1]))
    return {
        "total": len(rows),
        "kept": kept_rows,
        "excl": excl_ordered,
        "binw": BIN_WIDTH,
        "prods": prods,
        "regions_count": len(all_regions),
        "max_qty_seen": max_qty_seen,
    }


# ── WB COLLECTOR & PROCESSOR ─────────────────────────────────────────────────

def parse_wb_region(office: str | None) -> str:
    s = re.sub(r"\s+", " ", (office or "").strip())
    if not s:
        return "(не указан)"
    for pat, fixed in WB_REGION_PATTERNS:
        m = re.match(pat, s, re.I)
        if m:
            return fixed if fixed else m.group(0)
    for pat, fixed in WB_REGION_PATTERNS:
        m = re.search(pat.lstrip("^"), s, re.I)
        if m:
            return fixed if fixed else m.group(0)
    return "(не указан)"


def check_wb_month_closed(bounds: dict[str, Any], wb_fin_tok: str) -> tuple[bool, str, int]:
    last_d = dt.date.fromisoformat(bounds["last_date"])
    today = dt.datetime.now(MSK).date()
    check_to = min(today, last_d + dt.timedelta(days=10)).isoformat()
    headers = {"Authorization": wb_fin_tok, "Content-Type": "application/json"}
    st, data, hdrs = _http_json(
        "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/list",
        headers,
        body={"dateFrom": bounds["first_date"], "dateTo": check_to},
        timeout=90,
        retries=2,
    )
    if st == 429:
        retry = hdrs.get("X-Ratelimit-Retry") or hdrs.get("Retry-After") or "?"
        raise RuntimeError(f"WB_RATE_LIMITED: /sales-reports/list 429 (retry={retry}s)")
    if st != 200:
        raise RuntimeError(f"WB /sales-reports/list HTTP {st}: {str(data)[:300]}")
    reps = data if isinstance(data, list) else (data.get("reports") or data.get("data") or [])
    r1 = [r for r in reps if r.get("reportType") == 1 and r.get("dateTo")]
    if not r1:
        return False, "", 0
    max_to = max(str(r["dateTo"])[:10] for r in r1)
    intersect = [
        r for r in r1
        if str(r.get("dateFrom", ""))[:10] <= bounds["last_date"]
        and str(r.get("dateTo", ""))[:10] >= bounds["first_date"]
    ]
    return max_to >= bounds["last_date"], max_to, len(intersect)


def _fetch_wb_detailed_range(date_from: str, date_to: str, wb_fin_tok: str,
                             period: str | None = None) -> list[dict[str, Any]]:
    headers = {"Authorization": wb_fin_tok, "Content-Type": "application/json"}
    all_rows: list[dict[str, Any]] = []
    seen_rrd: set[int] = set()
    rrd_id = 0
    page = 0

    while True:
        page += 1
        body: dict[str, Any] = {
            "dateFrom": date_from,
            "dateTo": date_to,
            "limit": 100000,
            "rrdId": rrd_id,
        }
        if period:
            body["period"] = period
        log(f"WB Finance /detailed ({period or 'weekly'}) стр.{page} за {date_from}..{date_to} (rrdId={rrd_id})")
        st, data, hdrs = _http_json(
            "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/detailed",
            headers,
            body=body,
            timeout=150,
            retries=2,
        )
        if st == 429:
            retry_s = int(hdrs.get("X-Ratelimit-Retry") or hdrs.get("Retry-After") or 0)
            if 0 < retry_s <= 75 and page > 1:
                log(f"WB 429 на стр.{page}, жду {retry_s + 3}с...")
                time.sleep(retry_s + 3)
                continue
            raise RuntimeError(f"WB_RATE_LIMITED: /sales-reports/detailed 429 (retry={retry_s}s)")
        if st != 200:
            raise RuntimeError(f"WB /sales-reports/detailed HTTP {st}: {str(data)[:400]}")

        batch = data if isinstance(data, list) else (data.get("data") or data.get("rows") or [])
        if not isinstance(batch, list) or not batch:
            break
        added = 0
        max_rrd = rrd_id
        for row in batch:
            rid = int(row.get("rrdId") or 0)
            if rid and rid in seen_rrd:
                continue
            if rid:
                seen_rrd.add(rid)
                if rid > max_rrd:
                    max_rrd = rid
            all_rows.append(row)
            added += 1
        log(f"WB Finance ({period or 'weekly'}) стр.{page}: получено {len(batch)}, новых {added}, всего {len(all_rows)}")
        if len(batch) < 100000 or added == 0 or max_rrd == rrd_id:
            break
        rrd_id = max_rrd
        time.sleep(62)

    return all_rows


def plan_wb_fetch_windows(first_date: str, last_date: str, max_weekly_date_to: str) -> list[tuple[str, str, str]]:
    """Строит план выгрузки WB за месяц: закрытые недели через weekly + незакрытый хвост месяца через daily."""
    if max_weekly_date_to and max_weekly_date_to >= last_date:
        return [(first_date, last_date, "weekly")]
    windows: list[tuple[str, str, str]] = []
    if max_weekly_date_to and max_weekly_date_to >= first_date:
        windows.append((first_date, max_weekly_date_to, "weekly"))
        tail_start = (dt.date.fromisoformat(max_weekly_date_to) + dt.timedelta(days=1)).isoformat()
    else:
        tail_start = first_date
    if tail_start <= last_date:
        windows.append((tail_start, last_date, "daily"))
    return windows


def collect_wb_raw(bounds: dict[str, Any], wb_fin_tok: str, cache_file: Path,
                   refresh: bool = False, max_weekly_date_to: str = "") -> list[dict[str, Any]]:
    if cache_file.exists() and not refresh:
        log(f"WB кэш: {cache_file}")
        return json.loads(cache_file.read_text(encoding="utf-8"))

    windows = plan_wb_fetch_windows(bounds["first_date"], bounds["last_date"], max_weekly_date_to)
    merged: list[dict[str, Any]] = []
    seen_rrd: set[int] = set()
    for idx, (d_from, d_to, period) in enumerate(windows):
        if idx > 0:
            log("Пауза 62с между weekly и daily выгрузкой WB Finance API...")
            time.sleep(62)
        chunk = _fetch_wb_detailed_range(
            d_from, d_to, wb_fin_tok,
            period=("daily" if period == "daily" else None),
        )
        for row in chunk:
            rid = int(row.get("rrdId") or 0)
            if rid and rid in seen_rrd:
                continue
            if rid:
                seen_rrd.add(rid)
            merged.append(row)

    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
    return merged


def build_wb_dataset(rows: list[dict[str, Any]]) -> dict[str, Any]:
    all_sales = [r for r in rows if r.get("sellerOperName") == "Продажа"]
    rf_report_sales = [r for r in all_sales if r.get("reportType") == 1]
    base_sales = all_sales

    excl_countries: Counter[str] = Counter()
    excl: Counter[str] = Counter()
    prod_names: dict[str, Counter[str]] = defaultdict(Counter)
    prod_regs: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    all_regions: set[str] = set()
    kept_rows = 0
    max_spp = 0.0
    max_qty_seen = 1

    for r in base_sales:
        country = (r.get("country") or "").strip()
        if country != "Россия":
            excl_countries[country or "(не указана)"] += 1
            continue
        ra = _to_float(r.get("retailAmount"))
        if ra is None or ra <= 0:
            excl["Нулевая или пустая цена реализации"] += 1
            continue
        qty_f = _to_float(r.get("quantity"))
        qty = max(1, int(round(qty_f))) if qty_f and qty_f > 0 else 1
        unit_price = ra / qty if qty > 1 else ra
        spp_v = _to_float(r.get("spp"))
        if spp_v is not None and spp_v > max_spp:
            max_spp = spp_v

        art = (r.get("vendorCode") or "").strip().lower() or str(r.get("nmId") or "(без артикула)")
        title = (r.get("title") or "").strip() or art
        reg = parse_wb_region(r.get("ppvzOfficeName"))

        kept_rows += 1
        max_qty_seen = max(max_qty_seen, qty)
        prod_names[art][title] += 1
        all_regions.add(reg)
        pr = int(round(unit_price))
        for _ in range(qty):
            prod_regs[art][reg].append(pr)

    if excl_countries:
        top_c = "/".join(c for c, _ in excl_countries.most_common(4))
        suffix = " и др." if len(excl_countries) > 4 else ""
        excl[f"Не Россия ({top_c}{suffix})"] = sum(excl_countries.values())

    prods = []
    for art, rmap in prod_regs.items():
        regs_list = []
        tot_n = 0
        for reg, plist in rmap.items():
            plist.sort()
            regs_list.append({
                "r": reg,
                "n": len(plist),
                "med": _int_median(plist),
                "p": plist,
            })
            tot_n += len(plist)
        regs_list.sort(key=lambda x: (-x["n"], x["r"]))
        best_name = prod_names[art].most_common(1)[0][0] if prod_names[art] else art
        prods.append({"art": art, "name": best_name, "n": tot_n, "regs": regs_list})
    prods.sort(key=lambda x: (-x["n"], x["art"]))

    excl_ordered = dict(sorted(excl.items(), key=lambda kv: -kv[1]))
    return {
        "total": len(base_sales),
        "rf_report_sales": len(rf_report_sales),
        "kept": kept_rows,
        "excl": excl_ordered,
        "binw": BIN_WIDTH,
        "prods": prods,
        "regions_count": len(all_regions),
        "max_spp": round(max_spp, 1),
        "max_qty_seen": max_qty_seen,
    }


# ── COMPACT MONTH PACKING (EXACT STATS + 25 ₽ BINS, ~38 KB / MONTH) ─────────

def compact_market_dataset(ds: dict[str, Any], *, footer: str = "", hint: str = "",
                           region_fix: dict[str, str] | None = None) -> dict[str, Any]:
    """Сжимает датасет в таблицу имён регионов `rn` + компактные кортежи `[ri, n, med, min, max, flat_bins]`."""
    binw = int(ds.get("binw") or BIN_WIDTH)
    rn_list: list[str] = []
    rn_idx: dict[str, int] = {}

    def get_ri(name: str) -> int:
        idx = rn_idx.get(name)
        if idx is None:
            idx = len(rn_list)
            rn_idx[name] = idx
            rn_list.append(name)
        return idx

    prods_out = []
    for p in ds.get("prods", []):
        merged_regs: dict[str, list[int]] = defaultdict(list)
        all_prices: list[int] = []
        for rg in p.get("regs", []):
            rname = rg["r"]
            if region_fix:
                rname = region_fix.get(rname, rname)
            plist = rg.get("p") or []
            merged_regs[rname].extend(int(x) for x in plist)
            all_prices.extend(int(x) for x in plist)
        regs_compact = []
        for rname, plist in merged_regs.items():
            s = _summarize_prices(plist, binw)
            regs_compact.append([get_ri(rname), s[0], s[1], s[2], s[3], s[4]])
        regs_compact.sort(key=lambda x: (-x[1], rn_list[x[0]]))
        prods_out.append({
            "art": p["art"],
            "name": p["name"],
            "n": len(all_prices),
            "all": _summarize_prices(all_prices, binw),
            "regs": regs_compact,
        })

    prods_out.sort(key=lambda x: (-x["n"], x["art"]))
    return {
        "total": int(ds.get("total") or 0),
        "kept": int(ds.get("kept") or 0),
        "excl": ds.get("excl") or {},
        "binw": binw,
        "regions_count": len(rn_list),
        "rn": rn_list,
        "footer": footer,
        "hint": hint,
        "prods": prods_out,
    }


def build_compact_month_record(bounds: dict[str, Any], oz_ds: dict[str, Any], wb_ds: dict[str, Any],
                               wb_reports_count: int = 0) -> dict[str, Any]:
    label_nom = bounds["label_nom"]
    oz_qty_note = (
        "Количество во всех заказах = 1 шт."
        if oz_ds.get("max_qty_seen", 1) == 1
        else "Заказы с количеством >1 шт приведены к цене за 1 шт."
    )
    wb_qty_note = (
        "Количество во всех продажах = 1 шт."
        if wb_ds.get("max_qty_seen", 1) == 1
        else "Продажи с количеством >1 шт приведены к цене за 1 шт."
    )
    wb_rep_note = f" ({wb_reports_count} еженед. отч.)" if wb_reports_count else ""
    oz_footer = (
        f"Источник: Ozon Seller API (заказы FBO+FBS за {label_nom}, границы месяца по МСК). "
        f"Регион = «Регион доставки». Ширина диапазона 25 ₽. {oz_qty_note}"
    )
    wb_footer = (
        f"Источник: Wildberries Finance API (детализированные отчёты реализации за {label_nom}{wb_rep_note}). "
        f"Регион = адрес пункта выдачи. Ширина диапазона 25 ₽. {wb_qty_note}"
    )
    wb_hint = (
        f"В отчётах реализации WB за {label_nom} выкупы не удаляются (по правилу владелицы), "
        f"фильтр «битого потолка» не применяется (чтобы не терять живые промо-продажи), "
        f"максимальный СПП — {wb_ds.get('max_spp', 0)}%. Исключены только зарубежные доставки (не Россия)."
    )
    return {
        "ym": bounds["ym"],
        "label": bounds["label_nom"],
        "label_cap": bounds["label_cap"],
        "label_short": bounds["label_short"],
        "label_gen": bounds["label_gen"],
        "binw": BIN_WIDTH,
        "oz": compact_market_dataset(oz_ds, footer=oz_footer, hint=""),
        "wb": compact_market_dataset(wb_ds, footer=wb_footer, hint=wb_hint),
    }


def extract_month_from_legacy_html(html_path: Path, ym: str) -> dict[str, Any]:
    """Импортирует исторический standalone HTML (напр. ceny-regiony-sentyabr.html) в компактный JSON месяца."""
    txt = html_path.read_text(encoding="utf-8")
    m_oz = re.search(r"oz:\{data:(\{.*?\}),eyebrow:", txt)
    m_wb = re.search(r"wb:\{data:(\{.*?\}),eyebrow:", txt)
    if not m_oz or not m_wb:
        raise ValueError(f"Не найдены данные oz/wb в {html_path}")
    oz_raw = json.loads(m_oz.group(1))
    wb_raw = json.loads(m_wb.group(1))
    y, mo = parse_ym(ym)
    b = month_bounds(y, mo)
    oz_footer = f"Источник: orders.csv (выгрузка заказов Ozon за {b['label_nom']}). Регион = «Регион доставки». Ширина диапазона 25 ₽."
    wb_footer = f"Источник: 5 еженедельных детализированных отчётов реализации Wildberries за {b['label_nom']}. Регион = адрес пункта выдачи. Ширина диапазона 25 ₽."
    wb_hint = (
        f"В отчётах WB за {b['label_nom']} нет промокодов блогеров, нет аномального СПП выше 70% "
        f"(максимум 43%) и выкупы не удаляются — исключены только зарубежные доставки (не Россия)."
    )
    return {
        "ym": b["ym"],
        "label": b["label_nom"],
        "label_cap": b["label_cap"],
        "label_short": b["label_short"],
        "label_gen": b["label_gen"],
        "binw": BIN_WIDTH,
        "oz": compact_market_dataset(oz_raw, footer=oz_footer, hint=""),
        "wb": compact_market_dataset(wb_raw, footer=wb_footer, hint=wb_hint, region_fix=WB_LEGACY_REGION_FIX),
    }


# ── UNIFIED MULTI-MONTH DASHBOARD RENDERER ───────────────────────────────────

def _fmt_num(n: int) -> str:
    return f"{n:,}"


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def render_unified_dashboard_html(months: list[dict[str, Any]]) -> str:
    """Рендерит единый интерактивный дашборд: выбор любого месяца + сравнение нескольких месяцев."""
    ordered = sorted(months, key=lambda x: x["ym"])
    if not ordered:
        raise ValueError("Нет ни одного месяца для сборки дашборда")
    span_label = (
        ordered[0]["label"]
        if len(ordered) == 1
        else f"{ordered[0]['label_short']} – {ordered[-1]['label_short']}"
    )
    payload_json = _safe_json_for_script(ordered)

    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>АС-Фарм · цены покупок по регионам ({html.escape(span_label)} · Ozon + WB)</title>
<style>
:root{{
  --bg:#eef1f4; --panel:#fff; --ink:#1a2630; --muted:#5e727f; --line:#d6dde3;
  --accent:#0e8f86; --peak:#e0922b; --track:#e4e9ed; --chip:#f3f6f8;
  --up:#0f8a5f; --up-bg:rgba(15,138,95,.12);
  --dn:#c93d5a; --dn-bg:rgba(201,61,90,.12);
  --flat:#5e727f; --flat-bg:rgba(94,114,127,.12);
}}
@media (prefers-color-scheme:dark){{:root{{
  --bg:#0f161b; --panel:#182028; --ink:#e6edf1; --muted:#8ba0ac; --line:#2a353e;
  --accent:#2fb9ad; --peak:#e8a84a; --track:#222c34; --chip:#202a32;
  --up:#36d19a; --up-bg:rgba(54,209,154,.16);
  --dn:#ff6b86; --dn-bg:rgba(255,107,134,.16);
  --flat:#95aab6; --flat-bg:rgba(149,170,182,.14);
}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;line-height:1.5;-webkit-font-smoothing:antialiased;font-variant-numeric:tabular-nums}}
.wrap{{max-width:1200px;margin:0 auto;padding:34px 22px 68px}}
.topbar{{display:flex;flex-wrap:wrap;gap:12px 18px;align-items:center;justify-content:space-between;margin:0 0 14px}}
.seg{{display:inline-flex;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--panel)}}
.seg button{{appearance:none;border:0;background:transparent;color:var(--ink);font:inherit;font-size:13.5px;font-weight:600;padding:8px 16px;cursor:pointer;opacity:.62;transition:.15s}}
.seg button:hover{{opacity:.9}}
.seg button.on{{background:var(--accent);color:#fff;opacity:1}}
.monthbar{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0 0 18px;padding:12px 16px;background:var(--panel);border:1px solid var(--line);border-radius:12px}}
.monthbar .mlbl{{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);font-weight:600;margin-right:4px}}
.mpill{{appearance:none;border:1px solid var(--line);background:var(--chip);color:var(--ink);font:inherit;font-size:13px;font-weight:600;padding:6px 13px;border-radius:999px;cursor:pointer;display:inline-flex;align-items:center;gap:7px;transition:.15s}}
.mpill:hover{{border-color:var(--accent)}}
.mpill.on{{background:var(--accent);border-color:var(--accent);color:#fff}}
.mpill.cmp-on{{background:var(--panel);border-width:2px;color:var(--ink)}}
.mdot{{width:9px;height:9px;border-radius:50%;display:inline-block;flex-shrink:0}}
.mquick{{margin-left:auto;display:inline-flex;gap:6px;flex-wrap:wrap}}
.mquick button{{appearance:none;border:1px dashed var(--line);background:transparent;color:var(--muted);font:inherit;font-size:12px;font-weight:600;padding:5px 10px;border-radius:8px;cursor:pointer}}
.mquick button:hover{{border-color:var(--accent);color:var(--ink)}}
.eyebrow{{font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:var(--accent);font-weight:600;margin:0 0 6px}}
h1{{font-size:26px;margin:0 0 6px;letter-spacing:-.01em;text-wrap:balance;font-weight:650}}
.lede{{color:var(--muted);margin:0;max-width:74ch;font-size:14.5px}}
.meta{{display:flex;flex-wrap:wrap;gap:10px 28px;margin:18px 0 0;padding:15px 20px;background:var(--panel);border:1px solid var(--line);border-radius:12px}}
.meta .m{{display:flex;flex-direction:column;gap:2px}}
.meta .mk{{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}}
.meta .mv{{font-size:20px;font-weight:650}}
.cmp-meta{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin:18px 0 0}}
.cm-card{{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--accent);border-radius:12px;padding:12px 16px}}
.cm-card .cm-h{{display:flex;justify-content:space-between;align-items:center;font-size:13px;font-weight:700;margin-bottom:6px}}
.cm-card .cm-med{{font-size:21px;font-weight:700;display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}}
.cm-card .cm-sub{{font-size:12px;color:var(--muted);margin-top:4px}}
.delta{{display:inline-block;font-size:11.5px;font-weight:700;padding:2px 7px;border-radius:6px;white-space:nowrap}}
.delta.up{{color:var(--up);background:var(--up-bg)}}
.delta.dn{{color:var(--dn);background:var(--dn-bg)}}
.delta.flat{{color:var(--flat);background:var(--flat-bg)}}
details.excl{{margin:14px 0 0;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:0 20px}}
details.excl summary{{cursor:pointer;padding:13px 0;font-size:13.5px;color:var(--muted);font-weight:500}}
details.excl summary b{{color:var(--ink)}}
details.excl table{{width:100%;border-collapse:collapse;margin:0 0 12px;font-size:13.5px}}
details.excl td{{padding:6px 0;border-top:1px solid var(--line)}}
details.excl td.num{{text-align:right;font-weight:600}}
details.excl .hint{{font-size:12.5px;color:var(--muted);margin:0 0 14px}}
.controls{{position:sticky;top:0;z-index:5;margin:20px 0 0;padding:14px 18px;background:var(--panel);border:1px solid var(--line);border-radius:12px;display:flex;flex-wrap:wrap;gap:14px 20px;align-items:flex-end;box-shadow:0 2px 10px rgba(0,0,0,.05)}}
.ctl{{display:flex;flex-direction:column;gap:4px}}
.ctl label{{font-size:11px;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);font-weight:600}}
.ctl select,.ctl input{{font:inherit;font-size:13.5px;padding:7px 11px;border:1px solid var(--line);border-radius:8px;background:var(--chip);color:var(--ink)}}
.ctl select{{min-width:200px}}
.ctl input{{min-width:170px}}
.pname{{font-size:13px;color:var(--muted);align-self:center;max-width:44ch}}
.summary{{margin:20px 2px 6px;font-size:14px;color:var(--muted)}}
.summary b{{color:var(--ink)}}
.cmp-table-wrap{{margin:14px 0 18px;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:hidden}}
.cmp-table-wrap summary{{cursor:pointer;padding:12px 18px;font-size:13.5px;font-weight:600;color:var(--ink);user-select:none}}
.cmp-table-scroll{{overflow-x:auto;max-height:400px;overflow-y:auto;border-top:1px solid var(--line)}}
table.cmpt{{width:100%;border-collapse:collapse;font-size:13px}}
table.cmpt th{{position:sticky;top:0;background:var(--chip);text-align:left;padding:9px 14px;font-size:11px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);border-bottom:1px solid var(--line);white-space:nowrap}}
table.cmpt th.num,table.cmpt td.num{{text-align:right}}
table.cmpt td{{padding:8px 14px;border-bottom:1px solid var(--line);white-space:nowrap}}
table.cmpt tbody tr{{cursor:pointer;transition:background .1s}}
table.cmpt tbody tr:hover{{background:var(--chip)}}
table.cmpt tbody tr.allrow{{font-weight:700;background:var(--chip)}}
table.cmpt .subn{{font-size:11px;color:var(--muted);margin-left:4px;font-weight:400}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(350px,1fr));gap:16px;margin-top:10px}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px 18px 14px;display:flex;flex-direction:column;scroll-margin-top:96px}}
.card.all{{border-color:var(--accent);border-width:1.5px}}
.card header{{margin-bottom:10px;display:flex;justify-content:space-between;align-items:baseline;gap:10px}}
.card h3{{margin:0;font-size:15px;font-weight:650;letter-spacing:-.005em}}
.card .cn{{font-size:12px;color:var(--muted);white-space:nowrap}}
.stats{{display:flex;gap:18px;margin:0 0 12px;padding:9px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);flex-wrap:wrap}}
.stat{{display:flex;flex-direction:column;gap:1px}}
.stat .k{{font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}}
.stat .v{{font-size:15px;font-weight:650}}
.cstats{{display:flex;flex-wrap:wrap;gap:6px 12px;margin:0 0 12px;padding:9px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}}
.cstat{{display:flex;align-items:center;gap:6px;font-size:12.5px}}
.cstat .cv{{font-weight:700}}
.cstat .cn2{{color:var(--muted);font-size:11.5px}}
.hist{{display:flex;flex-direction:column;gap:3px}}
.row{{display:grid;grid-template-columns:76px 1fr auto;align-items:center;gap:8px;font-size:11.5px}}
.row .rng{{color:var(--muted);text-align:right;white-space:nowrap}}
.row .track{{height:13px;background:var(--track);border-radius:3px;overflow:hidden}}
.row .fill{{display:block;height:100%;background:var(--accent);border-radius:3px}}
.row.peak .fill{{background:var(--peak)}}
.row.peak .rng{{color:var(--ink);font-weight:600}}
.row .val{{color:var(--muted);white-space:nowrap;min-width:62px;text-align:right}}
.crow{{display:grid;grid-template-columns:72px 1fr auto;align-items:center;gap:8px;font-size:11px;padding:2px 0}}
.crow .rng{{color:var(--muted);text-align:right;white-space:nowrap}}
.crow .bars{{display:flex;flex-direction:column;gap:2px}}
.crow .btrack{{height:7px;background:var(--track);border-radius:3px;overflow:hidden}}
.crow .bfill{{display:block;height:100%;border-radius:3px}}
.crow .cvals{{display:flex;gap:5px;white-space:nowrap;font-variant-numeric:tabular-nums;font-size:10.5px}}
.crow .cvals span{{font-weight:600}}
.rest{{margin-top:14px;font-size:13px;color:var(--muted);padding:12px 2px 0;border-top:1px dashed var(--line)}}
footer{{margin-top:36px;font-size:12px;color:var(--muted);border-top:1px solid var(--line);padding-top:16px}}
.hint-banner{{margin:14px 0 0;padding:10px 14px;border-radius:10px;background:var(--chip);border:1px solid var(--line);font-size:13px;color:var(--muted)}}
@media(max-width:640px){{.wrap{{padding:20px 14px 48px}}.grid{{grid-template-columns:minmax(0,1fr)}}.ctl select,.ctl input{{min-width:140px;width:100%}}.mquick{{margin-left:0}}}}
</style>
</head>
<body>
<div class="wrap">
<div class="topbar">
  <div class="seg" id="mkt">
    <button data-m="oz" class="on">Ozon</button>
    <button data-m="wb">Wildberries</button>
  </div>
  <div class="seg" id="mode">
    <button data-mode="single" class="on">Один месяц</button>
    <button data-mode="compare">Сравнить месяцы</button>
  </div>
</div>

<div class="monthbar" id="monthbar"></div>

<p class="eyebrow" id="eyebrow"></p>
<h1>Цены покупок по регионам — распределение заказов</h1>
<p class="lede" id="lede"></p>
<div id="metabox"></div>
<div id="exclbox"></div>

<div class="controls">
  <div class="ctl"><label for="prod">Товар</label><select id="prod"></select></div>
  <div class="ctl"><label for="minn">Регионы с заказами от</label><select id="minn">
    <option value="1">1 (все регионы)</option><option value="5">5</option>
    <option value="10">10</option><option value="20" selected>20</option>
    <option value="30">30</option><option value="50">50</option>
  </select></div>
  <div class="ctl" id="sortwrap" style="display:none"><label for="sortby">Сортировка регионов</label><select id="sortby">
    <option value="orders">По числу заказов</option>
    <option value="up">По росту медианы ↑</option>
    <option value="dn">По падению медианы ↓</option>
    <option value="abs">По наибольшему сдвигу Δ</option>
  </select></div>
  <div class="ctl"><label for="regq">Поиск региона</label><input id="regq" type="search" placeholder="Например: Москва"></div>
  <div class="pname" id="pname"></div>
</div>

<div class="summary" id="summary"></div>
<div id="cmptable"></div>
<div class="grid" id="grid"></div>
<div class="rest" id="rest"></div>
<footer id="footer"></footer>
</div>

<script>
const MONTHS={payload_json};
// Распаковка компактного формата [n,med,min,max,flatBins] и таблицы имён регионов rn в памяти браузера
function unpackStat(a){{
  if(!Array.isArray(a))return a;
  const b=[];const fb=a[4]||[];
  for(let i=0;i<fb.length;i+=2) b.push([fb[i],fb[i+1]]);
  return {{n:a[0],med:a[1],min:a[2],max:a[3],b}};
}}
MONTHS.forEach(m=>{{
  ['oz','wb'].forEach(k=>{{
    const ds=m[k]; const rn=ds.rn||[];
    ds.prods.forEach(p=>{{
      p.all=unpackStat(p.all);
      p.regs=p.regs.map(rg=>Array.isArray(rg)?{{r:rn[rg[0]]||'(не указан)',...unpackStat(rg.slice(1))}}:rg);
    }});
  }});
}});
const PALETTE=['#0e8f86','#e0922b','#5b6ef5','#d94878','#18a957','#8b5cf6','#0284c7','#c2410c'];

let CUR_MKT='oz';
let MODE='single'; // 'single' | 'compare'
let SINGLE_YM=MONTHS[MONTHS.length-1].ym;
let CMP_YMS=MONTHS.slice(-Math.min(3,MONTHS.length)).map(x=>x.ym);
let CUR_ART='';

const prodSel=document.getElementById('prod');
const minSel=document.getElementById('minn');
const sortSel=document.getElementById('sortby');
const regQ=document.getElementById('regq');

function esc(s){{return String(s||'').replace(/[&<>"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));}}
function fmtN(n){{return Number(n||0).toLocaleString('ru-RU');}}
function monthByYm(ym){{return MONTHS.find(x=>x.ym===ym)||MONTHS[MONTHS.length-1];}}
function colorForIdx(i){{return PALETTE[i%PALETTE.length];}}

function readHash(){{
  const h=(location.hash||'').replace(/^#/,'');
  if(!h)return;
  const p=new URLSearchParams(h);
  if(p.get('m')==='wb'||p.get('m')==='oz') CUR_MKT=p.get('m');
  if(p.get('art')) CUR_ART=p.get('art');
  if(p.get('cmp')){{
    const list=p.get('cmp').split(',').filter(y=>MONTHS.some(x=>x.ym===y));
    if(list.length){{ MODE='compare'; CMP_YMS=[...new Set(list)].sort(); }}
  }}else if(p.get('ym')&&MONTHS.some(x=>x.ym===p.get('ym'))){{
    MODE='single'; SINGLE_YM=p.get('ym');
  }}
}}

function writeHash(){{
  const p=new URLSearchParams();
  p.set('m',CUR_MKT);
  if(MODE==='compare') p.set('cmp',CMP_YMS.join(','));
  else p.set('ym',SINGLE_YM);
  if(CUR_ART) p.set('art',CUR_ART);
  const nh='#'+p.toString();
  if(location.hash!==nh) history.replaceState(null,'',nh);
}}

function renderMonthBar(){{
  const bar=document.getElementById('monthbar');
  const lbl=MODE==='single'?'Месяц:':'Сравнить (отметь 2+):';
  let h=`<span class="mlbl">${{lbl}}</span>`;
  MONTHS.forEach(m=>{{
    if(MODE==='single'){{
      const on=m.ym===SINGLE_YM?' on':'';
      h+=`<button class="mpill${{on}}" data-ym="${{m.ym}}">${{esc(m.label_cap)}}</button>`;
    }}else{{
      const idx=CMP_YMS.indexOf(m.ym);
      const col=idx>=0?colorForIdx(idx):'transparent';
      const cls=idx>=0?' cmp-on':'';
      const st=idx>=0?` style="border-color:${{col}}"` : '';
      const dot=idx>=0?`<span class="mdot" style="background:${{col}}"></span>`:`<span class="mdot" style="background:var(--line)"></span>`;
      h+=`<button class="mpill${{cls}}" data-ym="${{m.ym}}"${{st}}>${{dot}}${{esc(m.label_cap)}}</button>`;
    }}
  }});
  if(MODE==='compare'){{
    h+=`<span class="mquick">`+
      `<button data-q="all">Все (${{MONTHS.length}})</button>`+
      (MONTHS.length>=2?`<button data-q="last2">Последние 2</button>`:'')+
      (MONTHS.length>=3?`<button data-q="last3">Последние 3</button>`:'')+
      `</span>`;
  }}
  bar.innerHTML=h;
  bar.querySelectorAll('.mpill').forEach(b=>b.addEventListener('click',()=>{{
    const ym=b.dataset.ym;
    if(MODE==='single'){{
      SINGLE_YM=ym;
    }}else{{
      if(CMP_YMS.includes(ym)){{
        if(CMP_YMS.length>1) CMP_YMS=CMP_YMS.filter(x=>x!==ym);
      }}else{{
        CMP_YMS=[...CMP_YMS,ym].sort();
      }}
    }}
    updateAll();
  }}));
  bar.querySelectorAll('.mquick button').forEach(b=>b.addEventListener('click',()=>{{
    const q=b.dataset.q;
    if(q==='all') CMP_YMS=MONTHS.map(x=>x.ym);
    else if(q==='last2') CMP_YMS=MONTHS.slice(-2).map(x=>x.ym);
    else if(q==='last3') CMP_YMS=MONTHS.slice(-3).map(x=>x.ym);
    updateAll();
  }}));
}}

function fillProds(){{
  const prev=CUR_ART||prodSel.value;
  prodSel.innerHTML='';
  if(MODE==='single'){{
    const ds=monthByYm(SINGLE_YM)[CUR_MKT];
    ds.prods.forEach(p=>{{
      const o=document.createElement('option');
      o.value=p.art;
      o.textContent=`${{p.art}} — ${{fmtN(p.n)}} зак.`;
      prodSel.appendChild(o);
    }});
    if(prev&&ds.prods.some(p=>p.art===prev)) prodSel.value=prev;
    else if(ds.prods.length) prodSel.value=ds.prods[0].art;
  }}else{{
    const agg=new Map();
    CMP_YMS.forEach(ym=>{{
      const ds=monthByYm(ym)[CUR_MKT];
      ds.prods.forEach(p=>{{
        const cur=agg.get(p.art)||{{art:p.art,name:p.name,n:0,mc:0}};
        cur.n+=p.n; cur.mc+=1; cur.name=p.name||cur.name;
        agg.set(p.art,cur);
      }});
    }});
    const list=[...agg.values()].sort((a,b)=>b.n-a.n||a.art.localeCompare(b.art));
    list.forEach(p=>{{
      const o=document.createElement('option');
      o.value=p.art;
      const tag=p.mc<CMP_YMS.length?` (${{p.mc}} из ${{CMP_YMS.length}} мес.)`:'';
      o.textContent=`${{p.art}} — ${{fmtN(p.n)}} зак.${{tag}}`;
      prodSel.appendChild(o);
    }});
    if(prev&&agg.has(prev)) prodSel.value=prev;
    else if(list.length) prodSel.value=list[0].art;
  }}
  CUR_ART=prodSel.value||'';
}}

function exclHTML(ds,isWb){{
  const entries=Object.entries(ds.excl||{{}});
  const tot=entries.reduce((s,[,v])=>s+v,0);
  const title=isWb?'Что исключено':'Что исключено (как просила)';
  const rows=entries.map(([k,v])=>`<tr><td>${{esc(k)}}</td><td class="num">${{fmtN(v)}}</td></tr>`).join('');
  const hint=ds.hint?`<p class="hint">${{esc(ds.hint)}}</p>`:'';
  return `<details class="excl"><summary>${{title}} — <b>${{fmtN(tot)}}</b> строк</summary>`+
    (rows?`<table><tbody>${{rows}}</tbody></table>`:'')+`${{hint}}</details>`;
}}

function singleHistHTML(stat,W){{
  const bmap=new Map(stat.b||[]);
  if(!bmap.size)return '';
  const keys=[...bmap.keys()];
  const lo=Math.min(...keys), hi=Math.max(...keys);
  const n=stat.n||0;
  let ser=[], pkk=lo, pkc=-1, maxpct=1;
  for(let k=lo;k<=hi;k+=W){{
    const c=bmap.get(k)||0;
    const pct=n?c/n*100:0;
    ser.push({{lo:k,hi:k+W-1,c,pct}});
    if(c>pkc){{pkc=c;pkk=k;}}
    if(pct>maxpct) maxpct=pct;
  }}
  return ser.map(s=>{{
    if(s.c===0)return `<div class="row" style="opacity:.45"><span class="rng">${{s.lo}}–${{s.hi}}</span><span class="track"></span><span class="val"></span></div>`;
    const w=(s.pct/maxpct*100).toFixed(1);
    const peak=s.lo===pkk?' peak':'';
    return `<div class="row${{peak}}"><span class="rng">${{s.lo}}–${{s.hi}}</span><span class="track"><span class="fill" style="width:${{w}}%"></span></span><span class="val">${{s.pct.toFixed(1)}}% · ${{s.c}}</span></div>`;
  }}).join('');
}}

function singleCard(title,cls,stat,W){{
  return `<article class="card ${{cls}}"><header><h3>${{esc(title)}}</h3><span class="cn">${{fmtN(stat.n)}} зак.</span></header>`+
    `<div class="stats"><div class="stat"><span class="k">медиана</span><span class="v">${{stat.med}}&#8202;₽</span></div>`+
    `<div class="stat"><span class="k">мин–макс</span><span class="v">${{stat.min}}–${{stat.max}}</span></div></div>`+
    `<div class="hist">${{singleHistHTML(stat,W)}}</div></article>`;
}}

function deltaBadge(firstMed,lastMed){{
  if(firstMed==null||lastMed==null) return '';
  const d=lastMed-firstMed;
  const pct=firstMed?(d/firstMed*100):0;
  const cls=d>0?'up':(d<0?'dn':'flat');
  const sign=d>0?'+':(d<0?'−':'');
  const absd=Math.abs(d);
  const pstr=d===0?'0%':`${{d>0?'+':'−'}}${{Math.abs(pct).toFixed(1)}}%`;
  return `<span class="delta ${{cls}}">${{sign}}${{absd}}&#8202;₽ (${{pstr}})</span>`;
}}

function cmpHistHTML(statsByMonth,W){{
  let lo=Infinity, hi=-Infinity, maxpct=1;
  const maps=statsByMonth.map(st=>{{
    const m=new Map();
    if(st&&st.b){{
      st.b.forEach(([k,c])=>{{
        m.set(k,c);
        if(k<lo)lo=k;
        if(k>hi)hi=k;
        const pct=st.n?c/st.n*100:0;
        if(pct>maxpct)maxpct=pct;
      }});
    }}
    return m;
  }});
  if(!isFinite(lo))return '';
  let out='';
  for(let k=lo;k<=hi;k+=W){{
    const anyNonZero=maps.some(m=>(m.get(k)||0)>0);
    if(!anyNonZero){{
      out+=`<div class="crow" style="opacity:.4"><span class="rng">${{k}}–${{k+W-1}}</span><div class="bars"><div class="btrack"></div></div><div class="cvals"></div></div>`;
      continue;
    }}
    let bars='', vals='';
    statsByMonth.forEach((st,i)=>{{
      const c=maps[i].get(k)||0;
      const pct=st&&st.n?(c/st.n*100):0;
      const w=(pct/maxpct*100).toFixed(1);
      const col=colorForIdx(i);
      const mObj=monthByYm(CMP_YMS[i]);
      const tip=`${{mObj.label_cap}}: ${{pct.toFixed(1)}}% (${{c}} зак.)`;
      bars+=`<div class="btrack" title="${{esc(tip)}}"><span class="bfill" style="width:${{w}}%;background:${{col}}"></span></div>`;
      vals+=`<span style="color:${{c?col:'var(--muted)'}};opacity:${{c?1:.4}}" title="${{esc(tip)}}">${{c?pct.toFixed(0)+'%':'·'}}</span>`;
    }});
    out+=`<div class="crow"><span class="rng">${{k}}–${{k+W-1}}</span><div class="bars">${{bars}}</div><div class="cvals">${{vals}}</div></div>`;
  }}
  return out;
}}

function cmpCard(id,title,cls,statsByMonth,W){{
  const valid=statsByMonth.filter(Boolean);
  const first=valid[0], last=valid[valid.length-1];
  const badge=(valid.length>=2)?deltaBadge(first.med,last.med):'';
  const cstats=statsByMonth.map((st,i)=>{{
    const m=monthByYm(CMP_YMS[i]);
    const col=colorForIdx(i);
    if(!st)return `<div class="cstat"><span class="mdot" style="background:${{col}};opacity:.35"></span><span>${{esc(m.label_short)}}:</span><span class="cn2">—</span></div>`;
    return `<div class="cstat"><span class="mdot" style="background:${{col}}"></span><span>${{esc(m.label_short)}}:</span><span class="cv">${{st.med}}&#8202;₽</span><span class="cn2">(${{fmtN(st.n)}})</span></div>`;
  }}).join('');
  return `<article class="card ${{cls}}" id="${{id}}"><header><h3>${{esc(title)}}</h3>${{badge}}</header>`+
    `<div class="cstats">${{cstats}}</div>`+
    `<div class="hist">${{cmpHistHTML(statsByMonth,W)}}</div></article>`;
}}

function renderSingle(){{
  const mObj=monthByYm(SINGLE_YM);
  const ds=mObj[CUR_MKT];
  const isWb=CUR_MKT==='wb';
  const mktLabel=isWb?'Wildberries':'Ozon';
  const exclSum=Object.values(ds.excl||{{}}).reduce((a,b)=>a+b,0);

  document.getElementById('eyebrow').textContent=`${{mktLabel}} · АС-Фарм · ${{mObj.label}}`;
  document.getElementById('lede').innerHTML=isWb
    ? `Отчёт за все числа ${{mObj.label_gen}}. Цена = «Вайлдберриз реализовал Товар» — итоговая цена покупателя с СПП. Выбери товар и месяц сверху — или переключись на «Сравнить месяцы».`
    : `Отчёт за все числа ${{mObj.label_gen}}. Цена = «Оплачено покупателем» (итог с СПП). Выбери товар и месяц сверху — или переключись на «Сравнить месяцы».`;

  document.getElementById('metabox').innerHTML=`<div class="meta">`+
    `<div class="m"><span class="mk">${{isWb?'Всего продаж':'Всего строк'}}</span><span class="mv">${{fmtN(ds.total)}}</span></div>`+
    `<div class="m"><span class="mk">В анализе</span><span class="mv">${{fmtN(ds.kept)}}</span></div>`+
    `<div class="m"><span class="mk">Отфильтровано</span><span class="mv">${{fmtN(exclSum)}}</span></div>`+
    `<div class="m"><span class="mk">Товаров</span><span class="mv">${{ds.prods.length}}</span></div>`+
    `<div class="m"><span class="mk">Регионов</span><span class="mv">${{ds.regions_count}}</span></div></div>`;
  document.getElementById('exclbox').innerHTML=exclHTML(ds,isWb);
  document.getElementById('cmptable').innerHTML='';
  document.getElementById('footer').textContent=ds.footer||'';

  const p=ds.prods.find(x=>x.art===CUR_ART)||ds.prods[0];
  if(!p){{
    document.getElementById('pname').textContent='';
    document.getElementById('summary').textContent='Нет данных за выбранный месяц.';
    document.getElementById('grid').innerHTML='';
    document.getElementById('rest').textContent='';
    return;
  }}
  document.getElementById('pname').textContent=p.name;
  const minn=+minSel.value;
  const q=(regQ.value||'').trim().toLowerCase();
  const matching=p.regs.filter(r=>!q||r.r.toLowerCase().includes(q));
  const shown=matching.filter(r=>q||r.n>=minn);
  const rest=matching.filter(r=>!q&&r.n<minn);

  let html=singleCard('Все регионы','all',p.all,ds.binw||25);
  shown.forEach(r=>{{html+=singleCard(r.r,'',r,ds.binw||25);}});
  document.getElementById('grid').innerHTML=html;
  document.getElementById('summary').innerHTML=`<b>${{esc(p.art)}}</b> (${{esc(mObj.label)}}): ${{fmtN(p.n)}} заказов в ${{p.regs.length}} регионах. Показано регионов с заказами от ${{minn}}: <b>${{shown.length}}</b>.`;
  const restN=rest.reduce((s,r)=>s+r.n,0);
  document.getElementById('rest').textContent=rest.length?`Ещё ${{rest.length}} регион(ов) с заказами меньше ${{minn}} — суммарно ${{fmtN(restN)}} заказов (скрыты, слишком мало данных для распределения).`:'';
}}

function renderCompare(){{
  const isWb=CUR_MKT==='wb';
  const mktLabel=isWb?'Wildberries':'Ozon';
  const mObjs=CMP_YMS.map(monthByYm);
  const names=mObjs.map(m=>m.label_short).join(' · ');

  document.getElementById('eyebrow').textContent=`${{mktLabel}} · АС-Фарм · сравнение: ${{names}}`;
  document.getElementById('lede').innerHTML=`Сравнение цен покупок по выбранным месяцам на единой шкале 25&#8202;₽. Сдвиг Δ показывает изменение медианы от первого выбранного месяца к последнему. Нажми на строку в сводной таблице, чтобы перейти к гистограмме региона.`;
  document.getElementById('exclbox').innerHTML=CMP_YMS.length<2
    ? `<div class="hint-banner">Выбран только 1 месяц — отметь сверху ещё хотя бы один месяц, чтобы увидеть динамику и сдвиг медиан Δ.</div>`
    : '';

  const prodByMonth=mObjs.map(m=>m[CUR_MKT].prods.find(x=>x.art===CUR_ART)||null);
  const anyProd=prodByMonth.find(Boolean);
  document.getElementById('pname').textContent=anyProd?anyProd.name:'';

  // Period summary cards
  let prevMed=null;
  const cmHtml=mObjs.map((m,i)=>{{
    const ds=m[CUR_MKT];
    const p=prodByMonth[i];
    const col=colorForIdx(i);
    const curMed=p?p.all.med:null;
    const badge=(prevMed!=null&&curMed!=null)?deltaBadge(prevMed,curMed):'';
    if(curMed!=null) prevMed=curMed;
    return `<div class="cm-card" style="border-left-color:${{col}}">`+
      `<div class="cm-h"><span>${{esc(m.label_cap)}}</span><span class="mdot" style="background:${{col}}"></span></div>`+
      `<div class="cm-med">${{curMed!=null?curMed+'&#8202;₽':'нет продаж'}} ${{badge}}</div>`+
      `<div class="cm-sub">${{p?`По товару: <b>${{fmtN(p.n)}}</b> зак. · `+p.regs.length+' рег.':'По товару: 0 зак.'}} · всего ${{fmtN(ds.kept)}}</div>`+
      `</div>`;
  }}).join('');
  document.getElementById('metabox').innerHTML=`<div class="cmp-meta">${{cmHtml}}</div>`;

  // Collect union of regions
  const regMap=new Map();
  prodByMonth.forEach((p,mi)=>{{
    if(!p)return;
    p.regs.forEach(rg=>{{
      let row=regMap.get(rg.r);
      if(!row){{row={{r:rg.r,stats:Array(mObjs.length).fill(null),totN:0,maxN:0}};regMap.set(rg.r,row);}}
      row.stats[mi]=rg;
      row.totN+=rg.n;
      if(rg.n>row.maxN) row.maxN=rg.n;
    }});
  }});

  const allStats=prodByMonth.map(p=>p?p.all:null);
  const minn=+minSel.value;
  const q=(regQ.value||'').trim().toLowerCase();
  const sortBy=sortSel.value;

  const allRegRows=[...regMap.values()].map(row=>{{
    const v=row.stats.filter(Boolean);
    row.delta=(v.length>=2)?(v[v.length-1].med - v[0].med):null;
    return row;
  }});

  const matching=allRegRows.filter(r=>!q||r.r.toLowerCase().includes(q));
  const shown=matching.filter(r=>q||r.maxN>=minn);
  const rest=matching.filter(r=>!q&&r.maxN<minn);

  shown.sort((a,b)=>{{
    if(sortBy==='up') return (b.delta??-1e9)-(a.delta??-1e9)||b.totN-a.totN;
    if(sortBy==='dn') return (a.delta??1e9)-(b.delta??1e9)||b.totN-a.totN;
    if(sortBy==='abs') return Math.abs(b.delta??-1)-Math.abs(a.delta??-1)||b.totN-a.totN;
    return b.totN-a.totN||a.r.localeCompare(b.r);
  }});

  // Summary table across regions
  const thMonths=mObjs.map((m,i)=>`<th class="num"><span class="mdot" style="background:${{colorForIdx(i)}};margin-right:5px;vertical-align:middle"></span>${{esc(m.label_short)}}</th>`).join('');
  function trRow(id,name,stats,isAll){{
    const v=stats.filter(Boolean);
    const badge=v.length>=2?deltaBadge(v[0].med,v[v.length-1].med):'<span style="color:var(--muted)">—</span>';
    const tds=stats.map(st=>st
      ? `<td class="num"><b>${{st.med}}&#8202;₽</b><span class="subn">(${{fmtN(st.n)}})</span></td>`
      : `<td class="num" style="color:var(--muted)">—</td>`
    ).join('');
    return `<tr class="${{isAll?'allrow':''}}" data-target="${{id}}"><td>${{esc(name)}}</td>${{tds}}<td class="num">${{badge}}</td></tr>`;
  }}
  const tbRows=[trRow('card-all','Все регионы',allStats,true)]
    .concat(shown.map((r,idx)=>trRow(`card-r-${{idx}}`,r.r,r.stats,false))).join('');
  document.getElementById('cmptable').innerHTML=
    `<details class="cmp-table-wrap" open><summary>Сводная таблица медиан по регионам (${{shown.length}} рег. + Все регионы)</summary>`+
    `<div class="cmp-table-scroll"><table class="cmpt"><thead><tr><th>Регион</th>${{thMonths}}<th class="num">Δ (перв→посл)</th></tr></thead>`+
    `<tbody>${{tbRows}}</tbody></table></div></details>`;
  document.querySelectorAll('#cmptable tbody tr').forEach(tr=>tr.addEventListener('click',()=>{{
    const el=document.getElementById(tr.dataset.target);
    if(el) el.scrollIntoView({{behavior:'smooth',block:'start'}});
  }}));

  // Cards grid
  const W=25;
  let cardsHtml=cmpCard('card-all','Все регионы','all',allStats,W);
  shown.forEach((r,idx)=>{{cardsHtml+=cmpCard(`card-r-${{idx}}`,r.r,'',r.stats,W);}});
  document.getElementById('grid').innerHTML=cardsHtml;

  const totOrders=prodByMonth.reduce((s,p)=>s+(p?p.n:0),0);
  document.getElementById('summary').innerHTML=`<b>${{esc(CUR_ART)}}</b>: ${{fmtN(totOrders)}} заказов суммарно за ${{mObjs.length}} мес. в ${{allRegRows.length}} регионах. Показано регионов (от ${{minn}} зак. хотя бы в одном месяце): <b>${{shown.length}}</b>.`;
  const restN=rest.reduce((s,r)=>s+r.totN,0);
  document.getElementById('rest').textContent=rest.length?`Ещё ${{rest.length}} регион(ов) с заказами меньше ${{minn}} в каждом месяце — суммарно ${{fmtN(restN)}} заказов (скрыты).`:'';
  document.getElementById('footer').textContent=mObjs.map(m=>`${{m.label_short}}: ${{m[CUR_MKT].footer}}`).join(' · ');
}}

function updateAll(){{
  [...document.querySelectorAll('#mkt button')].forEach(b=>b.classList.toggle('on',b.dataset.m===CUR_MKT));
  [...document.querySelectorAll('#mode button')].forEach(b=>b.classList.toggle('on',b.dataset.mode===MODE));
  document.getElementById('sortwrap').style.display=MODE==='compare'?'':'none';
  renderMonthBar();
  fillProds();
  writeHash();
  if(MODE==='single') renderSingle();
  else renderCompare();
}}

document.querySelectorAll('#mkt button').forEach(b=>b.addEventListener('click',()=>{{
  CUR_MKT=b.dataset.m;
  updateAll();
}}));
document.querySelectorAll('#mode button').forEach(b=>b.addEventListener('click',()=>{{
  MODE=b.dataset.mode;
  if(MODE==='compare'&&CMP_YMS.length<2&&MONTHS.length>=2){{
    CMP_YMS=MONTHS.slice(-Math.min(3,MONTHS.length)).map(x=>x.ym);
  }}
  updateAll();
}}));
prodSel.addEventListener('change',()=>{{CUR_ART=prodSel.value;writeHash();MODE==='single'?renderSingle():renderCompare();}});
minSel.addEventListener('change',()=>{{MODE==='single'?renderSingle():renderCompare();}});
sortSel.addEventListener('change',()=>{{if(MODE==='compare')renderCompare();}});
regQ.addEventListener('input',()=>{{MODE==='single'?renderSingle():renderCompare();}});

readHash();
updateAll();
</script>
</body>
</html>
"""


# ── YANDEX OBJECT STORAGE (PURE-PYTHON AWS SIGV4 + READBACK SHA-256) ─────────

def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def s3_put_public(bucket: str, key: str, content_bytes: bytes,
                  access_key: str, secret_key: str, *,
                  content_type: str = "text/html; charset=utf-8",
                  cache_control: str = "public, max-age=300",
                  verify_readback: bool = True) -> tuple[str, str]:
    """Загружает объект в Yandex Object Storage (AWS SigV4) и проверяет публичный readback по SHA-256."""
    local_sha = hashlib.sha256(content_bytes).hexdigest()
    now_utc = dt.datetime.now(dt.timezone.utc)
    amz_date = now_utc.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now_utc.strftime("%Y%m%d")

    host = "storage.yandexcloud.net"
    canonical_uri = "/" + urllib.parse.quote(f"{bucket}/{key}", safe="/-_.~")
    acl = "public-read"

    signed_headers_dict = {
        "cache-control": cache_control,
        "content-type": content_type,
        "host": host,
        "x-amz-acl": acl,
        "x-amz-content-sha256": local_sha,
        "x-amz-date": amz_date,
    }
    sorted_keys = sorted(signed_headers_dict.keys())
    canonical_headers = "".join(f"{k}:{signed_headers_dict[k]}\n" for k in sorted_keys)
    signed_headers_str = ";".join(sorted_keys)

    canonical_request = "\n".join([
        "PUT",
        canonical_uri,
        "",
        canonical_headers,
        signed_headers_str,
        local_sha,
    ])
    credential_scope = f"{date_stamp}/{S3_REGION}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, S3_REGION)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers_str}, Signature={signature}"
    )

    url = f"{S3_ENDPOINT}{canonical_uri}"
    req_headers = {
        "Authorization": auth_header,
        "Content-Type": content_type,
        "Cache-Control": cache_control,
        "x-amz-acl": acl,
        "x-amz-content-sha256": local_sha,
        "x-amz-date": amz_date,
        "Content-Length": str(len(content_bytes)),
    }
    req = urllib.request.Request(url, data=content_bytes, headers=req_headers, method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=90, context=CTX) as r:
            if r.status not in (200, 201, 204):
                raise RuntimeError(f"S3 PUT unexpected status {r.status}")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", "ignore")[:400]
        raise RuntimeError(f"S3 PUT HTTP {e.code} on {url}: {err_body}") from e

    if verify_readback:
        verify_url = f"{url}?v={int(time.time())}"
        with urllib.request.urlopen(urllib.request.Request(verify_url), timeout=60, context=CTX) as r:
            remote_bytes = r.read()
            remote_ct = r.headers.get("Content-Type", "")
        remote_sha = hashlib.sha256(remote_bytes).hexdigest()
        if remote_sha != local_sha:
            raise RuntimeError(f"S3 readback SHA-256 mismatch: local={local_sha[:12]} remote={remote_sha[:12]}")
        log(f"S3 readback OK: {url} ({len(remote_bytes)} байт, ct={remote_ct}, sha256={local_sha[:12]})")
    return url, local_sha


def s3_delete(bucket: str, key: str, access_key: str, secret_key: str) -> int:
    """Удаляет объект из Yandex Object Storage (AWS SigV4 DELETE)."""
    empty_sha = hashlib.sha256(b"").hexdigest()
    now_utc = dt.datetime.now(dt.timezone.utc)
    amz_date = now_utc.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now_utc.strftime("%Y%m%d")
    host = "storage.yandexcloud.net"
    canonical_uri = "/" + urllib.parse.quote(f"{bucket}/{key}", safe="/-_.~")
    signed_headers_dict = {
        "host": host,
        "x-amz-content-sha256": empty_sha,
        "x-amz-date": amz_date,
    }
    sorted_keys = sorted(signed_headers_dict.keys())
    canonical_headers = "".join(f"{k}:{signed_headers_dict[k]}\n" for k in sorted_keys)
    signed_headers_str = ";".join(sorted_keys)
    canonical_request = "\n".join(["DELETE", canonical_uri, "", canonical_headers, signed_headers_str, empty_sha])
    credential_scope = f"{date_stamp}/{S3_REGION}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, S3_REGION)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers_str}, Signature={signature}"
    )
    url = f"{S3_ENDPOINT}{canonical_uri}"
    req = urllib.request.Request(url, headers={
        "Authorization": auth_header,
        "x-amz-content-sha256": empty_sha,
        "x-amz-date": amz_date,
    }, method="DELETE")
    with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
        return r.status


# ── GITHUB DASHBOARD AUTO-UPDATER ────────────────────────────────────────────

def build_dashboard_link_label(months: list[dict[str, Any]]) -> str:
    ordered = sorted(months, key=lambda x: x["ym"])
    if not ordered:
        return "Открыть дашборд (все месяцы и сравнение)"
    if len(ordered) == 1:
        return f"Дашборд ({ordered[0]['label']})"
    y0, m0 = parse_ym(ordered[0]["ym"])
    y1, m1 = parse_ym(ordered[-1]["ym"])
    if y0 == y1:
        span = f"{MONTH_SHORT[m0]}–{MONTH_SHORT[m1]} {y1}"
    else:
        span = f"{MONTH_SHORT[m0]} {y0} – {MONTH_SHORT[m1]} {y1}"
    return f"Дашборд ({span} · все месяцы и сравнение)"


def update_dashboard_card_link(pat: str, dash_url: str, months: list[dict[str, Any]], ym: str) -> dict[str, Any]:
    api_url = f"https://api.github.com/repos/{GITHUB_PAGES_REPO}/contents/{GITHUB_AUTOMATIONS_PATH}"
    headers = {
        "Authorization": f"token {pat}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "asfarm-price-dist-regions",
    }
    label = build_dashboard_link_label(months)
    new_links = [{"url": dash_url, "label": label}]
    for _ in range(3):
        st, d, _ = _http_json(api_url, headers, method="GET", timeout=30)
        if st != 200 or not isinstance(d, dict):
            raise RuntimeError(f"GitHub GET automations.json HTTP {st}: {str(d)[:300]}")
        doc = json.loads(base64.b64decode(d["content"]).decode("utf-8"))
        card = next((it for it in doc.get("items", []) if it.get("id") == "price_dist_regions"), None)
        if not card:
            raise RuntimeError("Карточка price_dist_regions не найдена в automations.json")
        if card.get("links") == new_links:
            log("Дашборд: ссылка и подпись уже актуальны, коммит не нужен")
            return {"updated": False, "label": label}
        card["links"] = new_links
        payload_bytes = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        put_body = {
            "message": f"price_dist_regions: update unified dashboard ({ym})",
            "content": base64.b64encode(payload_bytes).decode("ascii"),
            "sha": d["sha"],
        }
        st2, res, _ = _http_json(api_url, headers, body=put_body, method="PUT", timeout=30)
        if st2 == 409:
            continue
        if st2 not in (200, 201):
            raise RuntimeError(f"GitHub PUT automations.json HTTP {st2}: {str(res)[:300]}")
        commit_sha = (res.get("commit") or {}).get("sha", "")
        log(f"Дашборд обновлён: commit={commit_sha[:10]}, label='{label}'")
        return {"updated": True, "commit": commit_sha, "label": label}
    raise RuntimeError("GitHub PUT automations.json: 3 конфликта 409 подряд")


# ── TELEGRAM NOTIFICATION (CHANNEL «АС ФАРМ ИЗМЕНЕНИЯ», QUIET HOURS RESPECTED) ─

def send_telegram_msg(cfg: dict[str, str], text: str, *, to_channel: bool = True) -> bool:
    bot = cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = (
        cfg.get("TELEGRAM_CHAT_ID", "").strip()
        if to_channel
        else (cfg.get("OWNER_DM_CHAT_ID", "").strip() or "339473235")
    )
    if not bot or not chat:
        return False
    now = dt.datetime.now(MSK)
    quiet = not (now.weekday() < 5 and 9 <= now.hour < 20)
    body = {
        "chat_id": chat,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "disable_notification": quiet,
    }
    st, _, _ = _http_json(
        f"https://api.telegram.org/bot{bot}/sendMessage",
        {"Content-Type": "application/json"},
        body=body,
        timeout=30,
        retries=2,
    )
    return st == 200


def send_owner_telegram(cfg: dict[str, str], text: str) -> bool:
    return send_telegram_msg(cfg, text, to_channel=False)


def send_channel_telegram(cfg: dict[str, str], text: str) -> bool:
    return send_telegram_msg(cfg, text, to_channel=True)


def format_channel_report_message(bounds: dict[str, Any], oz_kept: int, oz_prods: int, oz_regs: int,
                                  wb_kept: int, wb_prods: int, wb_regs: int,
                                  dash_url: str, all_yms: list[str]) -> str:
    """Аккуратный пост в канал «АС Фарм изменения» со ссылками, вшитыми в слова (без сырых URL)."""
    ym = bounds["ym"]
    direct_month_url = f"{dash_url}#m=oz&ym={ym}"
    cmp_yms = ",".join(all_yms[-3:])
    cmp_url = f"{dash_url}#m=oz&cmp={cmp_yms}"
    cmp_part = (
        f' · <a href="{cmp_url}">сравнить месяцы</a>'
        if len(all_yms) >= 2
        else ""
    )
    return (
        f"📊 <b>Цены покупок по регионам (Ozon + WB) — собран отчёт за {bounds['label_nom']}</b>\n"
        f"Отчёт показывает, по каким фактическим ценам (с СПП) покупали товары в каждом регионе.\n\n"
        f"• Ozon: {_fmt_num(oz_kept).replace(',', ' ')} зак. · {oz_prods} тов. · {oz_regs} рег.\n"
        f"• WB: {_fmt_num(wb_kept).replace(',', ' ')} прод. · {wb_prods} тов. · {wb_regs} рег.\n\n"
        f'👉 <a href="{direct_month_url}">Открыть дашборд за {bounds["label_nom"]}</a>{cmp_part}'
    )


# ── STATE, MONTHS STORE & MAIN ───────────────────────────────────────────────

def load_state(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"months": {}}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_all_months(months_dir: Path) -> list[dict[str, Any]]:
    out = []
    if months_dir.exists():
        for p in sorted(months_dir.glob("????-??.json")):
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
                if rec.get("ym") and rec.get("oz") and rec.get("wb"):
                    out.append(rec)
            except Exception as e:
                log(f"Ошибка чтения месяца {p}: {e}")
    return out


def verify_live_url(url: str) -> bool:
    try:
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
            return r.status == 200
    except Exception:
        return False


def run(args: argparse.Namespace) -> dict[str, Any]:
    config_dir = Path(args.config_dir or os.environ.get("CONFIG_DIR", "/root/asfarm_jobs"))
    cfg = load_config(config_dir)
    state_path = Path(args.state_path or os.environ.get("STATE_PATH", str(config_dir / "price-dist-regions-state.json")))
    cache_dir = Path(args.cache_dir or os.environ.get("CACHE_DIR", str(config_dir / "price-dist-cache")))
    months_dir = Path(args.months_dir or os.environ.get("MONTHS_DIR", str(config_dir / "price-dist-months")))
    months_dir.mkdir(parents=True, exist_ok=True)

    # Mode 1: Rebuild unified dashboard only from existing months_dir JSONs
    if args.rebuild_dashboard:
        months = load_all_months(months_dir)
        if not months:
            raise RuntimeError(f"В {months_dir} нет ни одного файла месяца YYYY-MM.json")
        dash_html = render_unified_dashboard_html(months)
        dash_bytes = dash_html.encode("utf-8")
        dash_sha = hashlib.sha256(dash_bytes).hexdigest()
        out_p = Path(args.output) if args.output else (months_dir / DASHBOARD_FILENAME)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(dash_bytes)
        res: dict[str, Any] = {
            "ok": True,
            "status": "dry_run" if args.dry_run else "dashboard_rebuilt",
            "months": [m["ym"] for m in months],
            "output_path": str(out_p),
            "bytes": len(dash_bytes),
            "sha256": dash_sha,
        }
        if not args.dry_run:
            s3_ak = cfg.get("S3_ACCESS_KEY", "").strip()
            s3_sk = cfg.get("S3_SECRET_KEY", "").strip()
            s3_bucket = cfg.get("S3_BUCKET", DEFAULT_S3_BUCKET).strip()
            if not s3_ak or not s3_sk:
                raise RuntimeError("Нет S3_ACCESS_KEY / S3_SECRET_KEY")
            dash_url, dash_sha = s3_put_public(
                s3_bucket, DASHBOARD_FILENAME, dash_bytes, s3_ak, s3_sk,
                content_type="text/html; charset=utf-8", cache_control="public, max-age=300",
            )
            res["url"] = dash_url
            res["sha256"] = dash_sha
            if not args.skip_dashboard:
                pat = cfg.get("STATUS_PAT", "").strip()
                if pat:
                    res["dashboard"] = update_dashboard_card_link(pat, dash_url, months, months[-1]["ym"])
        return res

    year, month = parse_ym(args.month)
    bounds = month_bounds(year, month)
    ym = bounds["ym"]
    state = load_state(state_path)
    prev = (state.get("months") or {}).get(ym)
    s3_bucket = cfg.get("S3_BUCKET", DEFAULT_S3_BUCKET).strip()
    dash_expected_url = f"{S3_ENDPOINT}/{s3_bucket}/{DASHBOARD_FILENAME}"

    if prev and (months_dir / f"{ym}.json").exists() and not args.force and not args.dry_run:
        if verify_live_url(dash_expected_url):
            log(f"Месяц {ym} уже в дашборде и доступен: {dash_expected_url}")
            return {
                "ok": True,
                "status": "already_published",
                "month": ym,
                "label": bounds["label_nom"],
                "url": dash_expected_url,
                "dashboard_sha256": state.get("dashboard_sha256", ""),
                "months": sorted(state.get("months", {}).keys()),
                "oz_kept": prev.get("oz_kept", 0),
                "wb_kept": prev.get("wb_kept", 0),
            }
        log(f"Дашборд {dash_expected_url} недоступен — пересобираю с {ym}")

    wb_cache = cache_dir / ym / "wb_detailed.json"
    oz_cache = cache_dir / ym / "oz_raw.json"

    wb_fin_tok = ""
    wb_reports_count = 0
    max_weekly_to = ""
    if not wb_cache.exists() or args.refresh:
        wb_fin_tok = resolve_wb_fin_token(cfg)
        closed, max_weekly_to, wb_reports_count = check_wb_month_closed(bounds, wb_fin_tok)
        log(f"WB weekly статус {ym}: weekly_closed={closed}, max_weekly_dateTo={max_weekly_to}, weekly_отчётов={wb_reports_count}")

    oz_raw = collect_ozon_raw(bounds, cfg, oz_cache, refresh=args.refresh)
    wb_raw = collect_wb_raw(bounds, wb_fin_tok, wb_cache, refresh=args.refresh, max_weekly_date_to=max_weekly_to)

    # Проверяем, что WB-выгрузка реально покрыла последний день месяца (учитывая weekly + daily хвост!)
    wb_sales_dates = [str(r.get("rrDate") or "")[:10] for r in wb_raw if r.get("sellerOperName") == "Продажа" and r.get("rrDate")]
    wb_max_rr = max(wb_sales_dates) if wb_sales_dates else ""
    if wb_max_rr < bounds["last_date"] and not args.allow_partial:
        # Не оставляем неполный кэш на диске, чтобы завтрашний запуск (3-го/4-го) спокойно добрал полный месяц
        if wb_cache.exists():
            wb_cache.unlink(missing_ok=True)
        log(f"WB данные за {ym} ещё не закрыли {bounds['last_date']} (макс rrDate={wb_max_rr}) — ждём следующий запуск")
        return {
            "ok": True,
            "status": "waiting_wb_close",
            "month": ym,
            "label": bounds["label_nom"],
            "wb_max_rr_date": wb_max_rr,
            "expected_last_date": bounds["last_date"],
        }

    oz_ds = build_ozon_dataset(oz_raw)
    wb_ds = build_wb_dataset(wb_raw)

    if oz_ds["kept"] == 0 or wb_ds["kept"] == 0:
        raise RuntimeError(
            f"Пустая выборка за {ym}: Ozon kept={oz_ds['kept']} (total={oz_ds['total']}), "
            f"WB kept={wb_ds['kept']} (total={wb_ds['total']})"
        )

    month_rec = build_compact_month_record(bounds, oz_ds, wb_ds, wb_reports_count=wb_reports_count)
    month_json_path = months_dir / f"{ym}.json"
    month_json_bytes = json.dumps(month_rec, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    month_json_path.write_bytes(month_json_bytes)
    log(f"Компактный JSON месяца сохранён: {month_json_path} ({len(month_json_bytes)} байт)")

    all_months = load_all_months(months_dir)
    dash_html = render_unified_dashboard_html(all_months)
    dash_bytes = dash_html.encode("utf-8")
    dash_sha = hashlib.sha256(dash_bytes).hexdigest()

    out_path = Path(args.output) if args.output else (months_dir / DASHBOARD_FILENAME)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(dash_bytes)
    log(f"Единый дашборд собран ({len(all_months)} мес.): {out_path} ({len(dash_bytes)} байт, sha256={dash_sha[:12]})")

    receipt: dict[str, Any] = {
        "ok": True,
        "status": "dry_run" if args.dry_run else "published",
        "month": ym,
        "label": bounds["label_nom"],
        "months": [m["ym"] for m in all_months],
        "output_path": str(out_path),
        "bytes": len(dash_bytes),
        "sha256": dash_sha,
        "oz_total": oz_ds["total"],
        "oz_kept": oz_ds["kept"],
        "oz_prods": len(oz_ds["prods"]),
        "oz_regions": oz_ds["regions_count"],
        "wb_total": wb_ds["total"],
        "wb_kept": wb_ds["kept"],
        "wb_prods": len(wb_ds["prods"]),
        "wb_regions": wb_ds["regions_count"],
    }

    if args.dry_run:
        return receipt

    s3_ak = cfg.get("S3_ACCESS_KEY", "").strip()
    s3_sk = cfg.get("S3_SECRET_KEY", "").strip()
    if not s3_ak or not s3_sk:
        raise RuntimeError("Нет S3_ACCESS_KEY / S3_SECRET_KEY для загрузки в Яндекс Облако")

    # Backup compact month JSON in S3 + publish unified dashboard HTML with SHA-256 readback
    s3_put_public(
        s3_bucket, f"ceny-regiony-data-{ym}.json", month_json_bytes, s3_ak, s3_sk,
        content_type="application/json; charset=utf-8", cache_control="public, max-age=3600",
        verify_readback=False,
    )
    dash_url, dash_sha = s3_put_public(
        s3_bucket, DASHBOARD_FILENAME, dash_bytes, s3_ak, s3_sk,
        content_type="text/html; charset=utf-8", cache_control="public, max-age=300",
        verify_readback=True,
    )
    receipt["url"] = dash_url
    receipt["sha256"] = dash_sha

    if not args.skip_dashboard:
        pat = cfg.get("STATUS_PAT", "").strip()
        if not pat:
            raise RuntimeError("Нет STATUS_PAT для обновления дашборда automations.json")
        receipt["dashboard"] = update_dashboard_card_link(pat, dash_url, all_months, ym)

    channel_notified = False
    if not args.no_notify:
        msg = format_channel_report_message(
            bounds,
            oz_ds["kept"], len(oz_ds["prods"]), oz_ds["regions_count"],
            wb_ds["kept"], len(wb_ds["prods"]), wb_ds["regions_count"],
            dash_url, [m["ym"] for m in all_months],
        )
        channel_notified = send_channel_telegram(cfg, msg)
        receipt["channel_notified"] = channel_notified

    prev_entry = (state.get("months") or {}).get(ym) or {}
    state.setdefault("months", {})[ym] = {
        "label": bounds["label_nom"],
        "oz_kept": oz_ds["kept"],
        "wb_kept": wb_ds["kept"],
        "generated_at": dt.datetime.now(MSK).isoformat(timespec="seconds"),
        "channel_notified": bool(channel_notified or prev_entry.get("channel_notified")),
        "channel_notified_at": (
            dt.datetime.now(MSK).isoformat(timespec="seconds")
            if channel_notified
            else prev_entry.get("channel_notified_at", "")
        ),
    }
    state["dashboard_url"] = dash_url
    state["dashboard_sha256"] = dash_sha
    save_state(state_path, state)

    return receipt


def main() -> int:
    ap = argparse.ArgumentParser(description="Сборка и публикация единого дашборда цен по регионам (Ozon + WB)")
    ap.add_argument("--month", help="Целевой месяц YYYY-MM (по умолчанию прошлый закрытый месяц по МСК)")
    ap.add_argument("--rebuild-dashboard", action="store_true", help="Пересобрать единый дашборд из уже сохранённых YYYY-MM.json")
    ap.add_argument("--config-dir", help="Папка с config.json / status-config.json / price-regions-s3.json")
    ap.add_argument("--state-path", help="Путь к state JSON")
    ap.add_argument("--cache-dir", help="Папка кэша сырых выгрузок")
    ap.add_argument("--months-dir", help="Папка компактных помесячных JSON (YYYY-MM.json)")
    ap.add_argument("--output", help="Путь сохранения локального HTML дашборда")
    ap.add_argument("--dry-run", action="store_true", help="Собрать локально без заливки в S3 и без правки дашборда")
    ap.add_argument("--force", action="store_true", help="Пересобрать и перезалить даже если месяц уже в state")
    ap.add_argument("--refresh", action="store_true", help="Перекачать сырые данные API поверх кэша")
    ap.add_argument("--allow-partial", action="store_true", help="Не ждать закрытия последнего недельного отчёта WB")
    ap.add_argument("--skip-dashboard", action="store_true", help="Не обновлять docs/automations.json")
    ap.add_argument("--no-notify", action="store_true", help="Не отправлять уведомление в Telegram")
    args = ap.parse_args()

    try:
        lock_fd = None
        if not args.dry_run:
            try:
                import fcntl
                cfg_dir = Path(args.config_dir or os.environ.get("CONFIG_DIR", "/root/asfarm_jobs"))
                if cfg_dir.exists():
                    lock_fd = open(cfg_dir / "price-dist-regions.lock", "a")
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(json.dumps({"ok": True, "status": "already_running"}, ensure_ascii=False))
                return 0
            except Exception:
                lock_fd = None
        res = run(args)
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except Exception as e:
        err_str = str(e)
        status = "waiting_api_window" if "WB_RATE_LIMITED" in err_str else "error"
        out = {"ok": False, "status": status, "error": err_str[:400]}
        print(json.dumps(out, ensure_ascii=False))
        return 1
    finally:
        if "lock_fd" in locals() and lock_fd is not None:
            try:
                lock_fd.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
