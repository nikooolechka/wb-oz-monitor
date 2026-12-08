#!/usr/bin/env python3
"""Ежемесячный генератор и публикатор отчёта «Цены покупок по регионам (Ozon + WB)».

Собирает закрытый календарный месяц:
- Ozon: Seller API `/v1/report/postings/create` (FBO + FBS, границы месяца по МСК)
  + `/v3/posting/fbo/list` и `/v4/posting/fbs/list` (акции для фильтра «блогер»).
- Wildberries: Finance API `/api/finance/v1/sales-reports/list` + `/detailed`
  (строки `sellerOperName == "Продажа"`, цена `retailAmount` = «Вайлдберриз реализовал Товар (Пр)»,
  регион из `ppvzOfficeName`, только `country == "Россия"`, без фильтра выкупов и битого потолка).

Собирает единый standalone HTML с переключателем Ozon / Wildberries (гистограммы по 25 ₽),
публикует в Yandex Object Storage (AWS SigV4, public-read) с обязательной перепроверкой
SHA-256 по публичному URL, и обновляет `docs/automations.json` в `nikooolechka/nikooolechka.github.io`.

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

OZ_FOREIGN_CLUSTERS = {
    "Беларусь", "Астана", "Алматы", "Казахстан",
    "Узбекистан", "Кыргызстан", "Киргизия",
    "Армения", "Грузия", "Таджикистан", "Азербайджан",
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
    # MSK (UTC+3) boundaries converted to UTC ISO-8601 for Ozon API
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
    # Environment variables take precedence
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
    """Проверяет по /sales-reports/list, вышел ли недельный отчёт реализации, покрывающий конец месяца."""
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
    # Count reports intersecting the target month
    intersect = [
        r for r in r1
        if str(r.get("dateFrom", ""))[:10] <= bounds["last_date"]
        and str(r.get("dateTo", ""))[:10] >= bounds["first_date"]
    ]
    return max_to >= bounds["last_date"], max_to, len(intersect)


def collect_wb_raw(bounds: dict[str, Any], wb_fin_tok: str, cache_file: Path,
                   refresh: bool = False) -> list[dict[str, Any]]:
    if cache_file.exists() and not refresh:
        log(f"WB кэш: {cache_file}")
        return json.loads(cache_file.read_text(encoding="utf-8"))

    headers = {"Authorization": wb_fin_tok, "Content-Type": "application/json"}
    all_rows: list[dict[str, Any]] = []
    seen_rrd: set[int] = set()
    rrd_id = 0
    page = 0

    while True:
        page += 1
        body = {
            "dateFrom": bounds["first_date"],
            "dateTo": bounds["last_date"],
            "limit": 100000,
            "rrdId": rrd_id,
        }
        log(f"WB Finance /detailed стр.{page} за {bounds['first_date']}..{bounds['last_date']} (rrdId={rrd_id})")
        st, data, hdrs = _http_json(
            "https://finance-api.wildberries.ru/api/finance/v1/sales-reports/detailed",
            headers,
            body=body,
            timeout=150,
            retries=2,
        )
        if st == 429:
            retry_s = int(hdrs.get("X-Ratelimit-Retry") or hdrs.get("Retry-After") or 0)
            # Only wait if short window (<= 75s), never spam on multi-hour cooldown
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
        log(f"WB Finance стр.{page}: получено {len(batch)}, новых {added}, всего {len(all_rows)}")
        if len(batch) < 100000 or added == 0 or max_rrd == rrd_id:
            break
        rrd_id = max_rrd
        time.sleep(62)

    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(all_rows, ensure_ascii=False), encoding="utf-8")
    return all_rows


def build_wb_dataset(rows: list[dict[str, Any]]) -> dict[str, Any]:
    # Фильтр отчётов реализации РФ (reportType == 1) + Обоснование для оплаты == Продажа
    # (reportType == 2 — отдельный отчёт ЕАЭС: Беларусь/Казахстан/Армения/Киргизия, все не РФ)
    all_sales = [r for r in rows if r.get("sellerOperName") == "Продажа"]
    rf_report_sales = [r for r in all_sales if r.get("reportType") == 1]
    # Если reportType == 1 есть — считаем базой все продажи, исключая все не-РФ с честной разбивкой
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


# ── HTML RENDERER ────────────────────────────────────────────────────────────

def _fmt_num(n: int) -> str:
    return f"{n:,}"


def _build_excl_html(excl: dict[str, int], summary_prefix: str, hint: str = "") -> str:
    tot = sum(excl.values())
    if not tot:
        return (
            f'<details class="excl"><summary>{summary_prefix} — <b>0</b> строк</summary>'
            f'{f"<p class=hint>{html.escape(hint)}</p>" if hint else ""}</details>'
        )
    rows_html = "".join(
        f'<tr><td>{html.escape(k)}</td><td class="num">{v}</td></tr>'
        for k, v in excl.items()
    )
    hint_html = f'\n<p class="hint">{html.escape(hint)}</p>' if hint else ""
    return (
        f'<details class="excl"><summary>{summary_prefix} — <b>{_fmt_num(tot)}</b> строк</summary>\n'
        f"<table><tbody>{rows_html}</tbody></table>{hint_html}\n</details>"
    )


def _safe_json_for_script(obj: Any) -> str:
    # Escape </ to prevent breaking out of <script>
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def _js_template_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")


def render_html(bounds: dict[str, Any], oz: dict[str, Any], wb: dict[str, Any],
                wb_reports_count: int = 0) -> str:
    label_nom = bounds["label_nom"]
    label_gen = bounds["label_gen"]
    oz_excl_sum = sum(oz["excl"].values())
    wb_excl_sum = sum(wb["excl"].values())

    oz_data = {
        "total": oz["total"], "kept": oz["kept"], "excl": oz["excl"],
        "binw": oz["binw"], "prods": oz["prods"],
    }
    wb_data = {
        "total": wb["total"], "kept": wb["kept"], "excl": wb["excl"],
        "binw": wb["binw"], "prods": wb["prods"],
    }

    oz_meta = (
        f'<div class="m"><span class="mk">Всего строк</span><span class="mv">{_fmt_num(oz["total"])}</span></div>\n'
        f'<div class="m"><span class="mk">В анализе</span><span class="mv">{_fmt_num(oz["kept"])}</span></div>\n'
        f'<div class="m"><span class="mk">Отфильтровано</span><span class="mv">{_fmt_num(oz_excl_sum)}</span></div>\n'
        f'<div class="m"><span class="mk">Товаров</span><span class="mv">{len(oz["prods"])}</span></div>\n'
        f'<div class="m"><span class="mk">Регионов</span><span class="mv">{oz["regions_count"]}</span></div>'
    )
    wb_meta = (
        f'<div class="m"><span class="mk">Всего продаж</span><span class="mv">{_fmt_num(wb["total"])}</span></div>\n'
        f'<div class="m"><span class="mk">В анализе</span><span class="mv">{_fmt_num(wb["kept"])}</span></div>\n'
        f'<div class="m"><span class="mk">Отфильтровано</span><span class="mv">{_fmt_num(wb_excl_sum)}</span></div>\n'
        f'<div class="m"><span class="mk">Товаров</span><span class="mv">{len(wb["prods"])}</span></div>\n'
        f'<div class="m"><span class="mk">Регионов</span><span class="mv">{wb["regions_count"]}</span></div>'
    )

    oz_excl_html = _build_excl_html(oz["excl"], "Что исключено (как просила)")
    wb_hint = (
        f"В отчётах реализации WB за {label_nom} выкупы не удаляются (по правилу владелицы), "
        f"фильтр «битого потолка» не применяется (чтобы не терять живые промо-продажи), "
        f"максимальный СПП — {wb.get('max_spp', 0)}%. Исключены только зарубежные доставки (не Россия)."
    )
    wb_excl_html = _build_excl_html(wb["excl"], "Что исключено", hint=wb_hint)

    oz_eyebrow = f"Ozon · АС-Фарм · {label_nom}"
    oz_lede = (
        f"Отчёт за все числа {label_gen}. Цена = «Оплачено покупателем» "
        f"(итог со скидкой постоянного покупателя). Выбери товар — увидишь, по каким ценам покупают "
        f"в каждом регионе, в диапазонах по 25&#8202;₽. Доля — процент заказов товара в этом регионе, попавших в диапазон."
    )
    oz_qty_note = "Количество во всех заказах = 1 шт." if oz.get("max_qty_seen", 1) == 1 else "Заказы с количеством >1 шт приведены к цене за 1 шт."
    oz_footer = (
        f"Источник: Ozon Seller API (заказы FBO+FBS за {label_nom}, границы месяца по МСК). "
        f"Регион = «Регион доставки». Ширина диапазона 25&#8202;₽. {oz_qty_note}"
    )

    wb_eyebrow = f"Wildberries · АС-Фарм · {label_nom}"
    wb_rep_note = f" ({wb_reports_count} еженед. отч. реализации WB)" if wb_reports_count else " (еженедельные детализированные отчёты реализации WB)"
    wb_lede = (
        f"Отчёт за все числа {label_gen}{wb_rep_note}. "
        f"Цена = «Вайлдберриз реализовал Товар» — итоговая цена, которую заплатил покупатель "
        f"с учётом скидки постоянного покупателя (СПП). Выбери товар — увидишь, по каким ценам покупают "
        f"в каждом регионе, в диапазонах по 25&#8202;₽. Доля — процент продаж товара в этом регионе, "
        f"попавших в диапазон. Регион — из адреса пункта выдачи."
    )
    wb_qty_note = "Количество во всех продажах = 1 шт." if wb.get("max_qty_seen", 1) == 1 else "Продажи с количеством >1 шт приведены к цене за 1 шт."
    wb_footer = (
        f"Источник: Wildberries Finance API (детализированные отчёты реализации за {label_nom}). "
        f"Регион = адрес пункта выдачи. Ширина диапазона 25&#8202;₽. {wb_qty_note}"
    )

    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>АС-Фарм · цены покупок по регионам — {html.escape(label_nom)} (Ozon + WB)</title>
<style>
:root{{
  --bg:#eef1f4; --panel:#fff; --ink:#1a2630; --muted:#5e727f; --line:#d6dde3;
  --accent:#0e8f86; --peak:#e0922b; --track:#e4e9ed; --chip:#f3f6f8;
}}
@media (prefers-color-scheme:dark){{:root{{
  --bg:#0f161b; --panel:#182028; --ink:#e6edf1; --muted:#8ba0ac; --line:#2a353e;
  --accent:#2fb9ad; --peak:#e8a84a; --track:#222c34; --chip:#202a32;}}}}
:root[data-theme="light"]{{--bg:#eef1f4;--panel:#fff;--ink:#1a2630;--muted:#5e727f;--line:#d6dde3;--accent:#0e8f86;--peak:#e0922b;--track:#e4e9ed;--chip:#f3f6f8;}}
:root[data-theme="dark"]{{--bg:#0f161b;--panel:#182028;--ink:#e6edf1;--muted:#8ba0ac;--line:#2a353e;--accent:#2fb9ad;--peak:#e8a84a;--track:#222c34;--chip:#202a32;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;line-height:1.5;-webkit-font-smoothing:antialiased;font-variant-numeric:tabular-nums}}
.wrap{{max-width:1160px;margin:0 auto;padding:40px 24px 64px}}
.eyebrow{{font-size:12px;letter-spacing:.14em;text-transform:uppercase;color:var(--accent);font-weight:600;margin:0 0 8px}}
h1{{font-size:27px;margin:0 0 6px;letter-spacing:-.01em;text-wrap:balance;font-weight:650}}
.lede{{color:var(--muted);margin:0;max-width:66ch;font-size:15px}}
.meta{{display:flex;flex-wrap:wrap;gap:10px 28px;margin:22px 0 0;padding:16px 20px;background:var(--panel);border:1px solid var(--line);border-radius:12px}}
.meta .m{{display:flex;flex-direction:column;gap:2px}}
.meta .mk{{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted)}}
.meta .mv{{font-size:20px;font-weight:650}}
details.excl{{margin:14px 0 0;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:0 20px}}
details.excl summary{{cursor:pointer;padding:14px 0;font-size:13.5px;color:var(--muted);font-weight:500}}
details.excl summary b{{color:var(--ink)}}
details.excl table{{width:100%;border-collapse:collapse;margin:0 0 12px;font-size:13.5px}}
details.excl td{{padding:6px 0;border-top:1px solid var(--line)}}
details.excl td.num{{text-align:right;font-weight:600}}
details.excl .hint{{font-size:12.5px;color:var(--muted);margin:0 0 14px}}
.controls{{position:sticky;top:0;z-index:5;margin:24px 0 0;padding:16px 20px;background:var(--panel);border:1px solid var(--line);border-radius:12px;display:flex;flex-wrap:wrap;gap:18px 26px;align-items:flex-end;box-shadow:0 2px 10px rgba(0,0,0,.04)}}
.ctl{{display:flex;flex-direction:column;gap:5px}}
.ctl label{{font-size:11px;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);font-weight:600}}
.ctl select{{font:inherit;font-size:14px;padding:8px 12px;border:1px solid var(--line);border-radius:8px;background:var(--chip);color:var(--ink);min-width:220px}}
.pname{{font-size:13px;color:var(--muted);align-self:center;max-width:40ch}}
.summary{{margin:22px 2px 6px;font-size:14px;color:var(--muted)}}
.summary b{{color:var(--ink)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:16px;margin-top:10px}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px 18px 14px;display:flex;flex-direction:column}}
.card.all{{border-color:var(--accent);border-width:1.5px}}
.card header{{margin-bottom:10px;display:flex;justify-content:space-between;align-items:baseline;gap:10px}}
.card h3{{margin:0;font-size:15px;font-weight:650;letter-spacing:-.005em}}
.card .cn{{font-size:12px;color:var(--muted);white-space:nowrap}}
.stats{{display:flex;gap:18px;margin:0 0 12px;padding:9px 0;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}}
.stat{{display:flex;flex-direction:column;gap:1px}}
.stat .k{{font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}}
.stat .v{{font-size:15px;font-weight:650}}
.hist{{display:flex;flex-direction:column;gap:3px}}
.row{{display:grid;grid-template-columns:76px 1fr auto;align-items:center;gap:8px;font-size:11.5px}}
.row .rng{{color:var(--muted);text-align:right;white-space:nowrap}}
.row .track{{height:13px;background:var(--track);border-radius:3px;overflow:hidden}}
.row .fill{{display:block;height:100%;background:var(--accent);border-radius:3px}}
.row.peak .fill{{background:var(--peak)}}
.row.peak .rng{{color:var(--ink);font-weight:600}}
.row .val{{color:var(--muted);white-space:nowrap;min-width:62px;text-align:right}}
.rest{{margin-top:14px;font-size:13px;color:var(--muted);padding:12px 2px 0;border-top:1px dashed var(--line)}}
footer{{margin-top:36px;font-size:12px;color:var(--muted);border-top:1px solid var(--line);padding-top:16px}}
.mkt{{display:inline-flex;gap:0;border:1px solid var(--line,#2a3550);border-radius:10px;overflow:hidden;margin:0 0 14px}}
.mkt button{{appearance:none;border:0;background:transparent;color:inherit;font:inherit;font-weight:600;padding:9px 20px;cursor:pointer;opacity:.6}}
.mkt button.on{{background:var(--accent,#3b82f6);color:#fff;opacity:1}}
</style>
</head>
<body>
<div class="wrap">
<div class="mkt" id="mkt">
  <button data-m="oz" class="on">Ozon</button>
  <button data-m="wb">Wildberries</button>
</div>
<p class="eyebrow" id="eyebrow"></p>
<h1>Цены покупок по регионам — распределение заказов</h1>
<p class="lede" id="lede"></p>
<div class="meta" id="meta"></div>
<div id="exclbox"></div>
<div class="controls">
<div class="ctl"><label for="prod">Товар</label><select id="prod"></select></div>
<div class="ctl"><label for="minn">Регионы с заказами от</label><select id="minn">
<option value="1">1 (все регионы)</option><option value="5">5</option>
<option value="10">10</option><option value="20" selected>20</option>
<option value="30">30</option><option value="50">50</option></select></div>
<div class="pname" id="pname"></div>
</div>
<div class="summary" id="summary"></div>
<div class="grid" id="grid"></div>
<div class="rest" id="rest"></div>
<footer id="footer"></footer>
</div>
<script>
const M={{oz:{{data:{_safe_json_for_script(oz_data)},eyebrow:`{_js_template_escape(oz_eyebrow)}`,lede:`{_js_template_escape(oz_lede)}`,meta:`{_js_template_escape(oz_meta)}`,excl:`{_js_template_escape(oz_excl_html)}`,footer:`{_js_template_escape(oz_footer)}`}},wb:{{data:{_safe_json_for_script(wb_data)},eyebrow:`{_js_template_escape(wb_eyebrow)}`,lede:`{_js_template_escape(wb_lede)}`,meta:`{_js_template_escape(wb_meta)}`,excl:`{_js_template_escape(wb_excl_html)}`,footer:`{_js_template_escape(wb_footer)}`}}}};
let CUR='oz', DATA=M.oz.data, W=DATA.binw;
const prodSel=document.getElementById('prod'), minSel=document.getElementById('minn');
function esc(s){{return String(s||'').replace(/[&<>"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));}}
function med(a){{const b=[...a].sort((x,y)=>x-y);const m=b.length>>1;return b.length%2?b[m]:Math.round((b[m-1]+b[m])/2);}}
function bins(prices){{
  const b={{}};let lo=Infinity,hi=-Infinity;
  prices.forEach(p=>{{const k=Math.floor(p/W)*W;b[k]=(b[k]||0)+1;if(k<lo)lo=k;if(k>hi)hi=k;}});
  const n=prices.length,ser=[];let pkk=lo,pkc=-1;
  for(let k=lo;k<=hi;k+=W){{const c=b[k]||0;ser.push({{lo:k,hi:k+W-1,c,pct:n?c/n*100:0}});if(c>pkc){{pkc=c;pkk=k;}}}}
  return {{ser,pk:pkk,maxpct:Math.max(...ser.map(s=>s.pct),1)}};
}}
function histHTML(prices){{
  const {{ser,pk,maxpct}}=bins(prices);
  return ser.map(s=>{{
    if(s.c===0)return `<div class="row" style="opacity:.45"><span class="rng">${{s.lo}}–${{s.hi}}</span><span class="track"></span><span class="val"></span></div>`;
    const w=(s.pct/maxpct*100).toFixed(1);
    const peak=s.lo===pk?' peak':'';
    return `<div class="row${{peak}}"><span class="rng">${{s.lo}}–${{s.hi}}</span><span class="track"><span class="fill" style="width:${{w}}%"></span></span><span class="val">${{s.pct.toFixed(1)}}% · ${{s.c}}</span></div>`;
  }}).join('');
}}
function card(title,cls,n,prices){{
  return `<article class="card ${{cls}}"><header><h3>${{esc(title)}}</h3><span class="cn">${{n}} зак.</span></header>`+
    `<div class="stats"><div class="stat"><span class="k">медиана</span><span class="v">${{med(prices)}}&#8202;₽</span></div>`+
    `<div class="stat"><span class="k">мин–макс</span><span class="v">${{Math.min(...prices)}}–${{Math.max(...prices)}}</span></div></div>`+
    `<div class="hist">${{histHTML(prices)}}</div></article>`;
}}
function render(){{
  if(!DATA.prods.length){{
    document.getElementById('pname').textContent='';
    document.getElementById('grid').innerHTML='<p class="summary">Нет данных за этот период.</p>';
    document.getElementById('summary').textContent='';
    document.getElementById('rest').textContent='';
    return;
  }}
  const p=DATA.prods[+prodSel.value], minn=+minSel.value;
  document.getElementById('pname').textContent=p.name;
  const all=p.regs.flatMap(r=>r.p);
  let html=card('Все регионы','all',p.n,all);
  const shown=p.regs.filter(r=>r.n>=minn);
  const rest=p.regs.filter(r=>r.n<minn);
  shown.forEach(r=>{{html+=card(r.r,'',r.n,r.p);}});
  document.getElementById('grid').innerHTML=html;
  document.getElementById('summary').innerHTML=`<b>${{esc(p.art)}}</b>: ${{p.n}} заказов в ${{p.regs.length}} регионах. Показано регионов с заказами от ${{minn}}: <b>${{shown.length}}</b>.`;
  const restN=rest.reduce((s,r)=>s+r.n,0);
  document.getElementById('rest').textContent=rest.length?`Ещё ${{rest.length}} регион(ов) с заказами меньше ${{minn}} — суммарно ${{restN}} заказов (скрыты, слишком мало данных для распределения).`:'';
}}
function fillProds(){{
  prodSel.innerHTML='';
  DATA.prods.forEach((p,i)=>{{const o=document.createElement('option');o.value=i;o.textContent=`${{p.art}} — ${{p.n}} зак.`;prodSel.appendChild(o);}});
}}
function applyMarket(m){{
  CUR=m; DATA=M[m].data; W=DATA.binw;
  document.getElementById('eyebrow').innerHTML=M[m].eyebrow;
  document.getElementById('lede').innerHTML=M[m].lede;
  document.getElementById('meta').innerHTML=M[m].meta;
  document.getElementById('exclbox').innerHTML=M[m].excl;
  document.getElementById('footer').innerHTML=M[m].footer;
  [...document.querySelectorAll('#mkt button')].forEach(b=>b.classList.toggle('on',b.dataset.m===m));
  fillProds(); prodSel.value=0; render();
}}
document.querySelectorAll('#mkt button').forEach(b=>b.addEventListener('click',()=>applyMarket(b.dataset.m)));
prodSel.addEventListener('change',render);
minSel.addEventListener('change',render);
applyMarket('oz');
</script>
</body>
</html>
"""


# ── YANDEX OBJECT STORAGE (PURE-PYTHON AWS SIGV4 + READBACK SHA-256) ─────────

def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def s3_put_public_html(bucket: str, key: str, content_bytes: bytes,
                       access_key: str, secret_key: str) -> tuple[str, str]:
    """Загружает HTML в Yandex Object Storage (AWS SigV4) и проверяет публичный readback по SHA-256."""
    local_sha = hashlib.sha256(content_bytes).hexdigest()
    now_utc = dt.datetime.now(dt.timezone.utc)
    amz_date = now_utc.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now_utc.strftime("%Y%m%d")

    host = "storage.yandexcloud.net"
    canonical_uri = "/" + urllib.parse.quote(f"{bucket}/{key}", safe="/-_.~")
    content_type = "text/html; charset=utf-8"
    cache_control = "public, max-age=3600"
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

    # Mandatory public readback SHA-256 verification!
    verify_url = f"{url}?v={int(time.time())}"
    with urllib.request.urlopen(urllib.request.Request(verify_url), timeout=60, context=CTX) as r:
        remote_bytes = r.read()
        remote_ct = r.headers.get("Content-Type", "")
    remote_sha = hashlib.sha256(remote_bytes).hexdigest()
    if remote_sha != local_sha:
        raise RuntimeError(f"S3 readback SHA-256 mismatch: local={local_sha[:12]} remote={remote_sha[:12]}")
    log(f"S3 readback OK: {url} ({len(remote_bytes)} байт, ct={remote_ct}, sha256={local_sha[:12]})")
    return url, local_sha


# ── GITHUB DASHBOARD AUTO-UPDATER ────────────────────────────────────────────

def merge_month_link(links: list[dict[str, str]], url: str, label: str) -> list[dict[str, str]]:
    """Вставляет или обновляет ссылку месяца в хронологическом порядке без дублей."""
    mon_inv = {v: k for k, v in MONTH_NOM.items()}

    def sort_key(item: dict[str, str]) -> tuple[int, int, str]:
        lbl = (item.get("label") or "").strip().lower()
        parts = lbl.split()
        if len(parts) == 2 and parts[0] in mon_inv and parts[1].isdigit():
            return (int(parts[1]), mon_inv[parts[0]], lbl)
        return (9999, 99, lbl)

    out = []
    replaced = False
    for it in links:
        if (it.get("label") or "").strip().lower() == label.lower() or (it.get("url") or "").strip() == url:
            if not replaced:
                out.append({"url": url, "label": label})
                replaced = True
        else:
            out.append(it)
    if not replaced:
        out.append({"url": url, "label": label})
    out.sort(key=sort_key)
    return out


def update_dashboard_links(pat: str, url: str, label: str, ym: str) -> dict[str, Any]:
    api_url = f"https://api.github.com/repos/{GITHUB_PAGES_REPO}/contents/{GITHUB_AUTOMATIONS_PATH}"
    headers = {
        "Authorization": f"token {pat}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "asfarm-price-dist-regions",
    }
    for _ in range(3):
        st, d, _ = _http_json(api_url, headers, method="GET", timeout=30)
        if st != 200 or not isinstance(d, dict):
            raise RuntimeError(f"GitHub GET automations.json HTTP {st}: {str(d)[:300]}")
        doc = json.loads(base64.b64decode(d["content"]).decode("utf-8"))
        card = next((it for it in doc.get("items", []) if it.get("id") == "price_dist_regions"), None)
        if not card:
            raise RuntimeError("Карточка price_dist_regions не найдена в automations.json")
        old_links = card.get("links") or []
        new_links = merge_month_link(old_links, url, label)
        if new_links == old_links:
            log("Дашборд: ссылка уже актуальна, коммит не нужен")
            return {"updated": False, "links_count": len(new_links)}
        card["links"] = new_links
        payload_bytes = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        put_body = {
            "message": f"price_dist_regions: add {ym} ({label})",
            "content": base64.b64encode(payload_bytes).decode("ascii"),
            "sha": d["sha"],
        }
        st2, res, _ = _http_json(api_url, headers, body=put_body, method="PUT", timeout=30)
        if st2 == 409:
            continue
        if st2 not in (200, 201):
            raise RuntimeError(f"GitHub PUT automations.json HTTP {st2}: {str(res)[:300]}")
        commit_sha = (res.get("commit") or {}).get("sha", "")
        log(f"Дашборд обновлён: commit={commit_sha[:10]}, ссылок={len(new_links)}")
        return {"updated": True, "commit": commit_sha, "links_count": len(new_links)}
    raise RuntimeError("GitHub PUT automations.json: 3 конфликта 409 подряд")


# ── TELEGRAM NOTIFICATION (QUIET HOURS RESPECTED) ────────────────────────────

def send_owner_telegram(cfg: dict[str, str], text: str) -> bool:
    bot = cfg.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = cfg.get("OWNER_DM_CHAT_ID", "").strip() or "339473235"
    if not bot or not chat:
        return False
    now = dt.datetime.now(MSK)
    # Будни 09:00–19:59 МСК со звуком, иначе тихо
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


# ── STATE & MAIN ─────────────────────────────────────────────────────────────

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

    year, month = parse_ym(args.month)
    bounds = month_bounds(year, month)
    ym = bounds["ym"]
    state = load_state(state_path)
    prev = (state.get("months") or {}).get(ym)

    if prev and not args.force and not args.dry_run:
        prev_url = prev.get("url", "")
        if prev_url and verify_live_url(prev_url):
            log(f"Месяц {ym} уже опубликован и доступен: {prev_url}")
            return {
                "ok": True,
                "status": "already_published",
                "month": ym,
                "label": bounds["label_nom"],
                "url": prev_url,
                "sha256": prev.get("sha256", ""),
                "oz_kept": prev.get("oz_kept", 0),
                "wb_kept": prev.get("wb_kept", 0),
            }
        log(f"Предыдущий URL {prev_url} недоступен — пересобираю {ym}")

    wb_cache = cache_dir / ym / "wb_detailed.json"
    oz_cache = cache_dir / ym / "oz_raw.json"

    wb_fin_tok = ""
    wb_reports_count = 0
    if not wb_cache.exists() or args.refresh:
        wb_fin_tok = resolve_wb_fin_token(cfg)
        closed, max_to, wb_reports_count = check_wb_month_closed(bounds, wb_fin_tok)
        log(f"WB готовность {ym}: closed={closed}, max_dateTo={max_to}, отчётов={wb_reports_count}")
        if not closed and not args.allow_partial:
            return {
                "ok": True,
                "status": "waiting_wb_close",
                "month": ym,
                "label": bounds["label_nom"],
                "wb_max_date_to": max_to,
                "expected_last_date": bounds["last_date"],
            }

    oz_raw = collect_ozon_raw(bounds, cfg, oz_cache, refresh=args.refresh)
    wb_raw = collect_wb_raw(bounds, wb_fin_tok, wb_cache, refresh=args.refresh)

    oz_ds = build_ozon_dataset(oz_raw)
    wb_ds = build_wb_dataset(wb_raw)

    if oz_ds["kept"] == 0 or wb_ds["kept"] == 0:
        raise RuntimeError(
            f"Пустая выборка за {ym}: Ozon kept={oz_ds['kept']} (total={oz_ds['total']}), "
            f"WB kept={wb_ds['kept']} (total={wb_ds['total']})"
        )

    html_text = render_html(bounds, oz_ds, wb_ds, wb_reports_count=wb_reports_count)
    html_bytes = html_text.encode("utf-8")
    local_sha = hashlib.sha256(html_bytes).hexdigest()

    out_path = Path(args.output) if args.output else (cache_dir / ym / bounds["filename"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(html_bytes)
    log(f"HTML собран: {out_path} ({len(html_bytes)} байт, sha256={local_sha[:12]})")

    receipt: dict[str, Any] = {
        "ok": True,
        "status": "dry_run" if args.dry_run else "published",
        "month": ym,
        "label": bounds["label_nom"],
        "output_path": str(out_path),
        "bytes": len(html_bytes),
        "sha256": local_sha,
        "oz_total": oz_ds["total"],
        "oz_kept": oz_ds["kept"],
        "oz_prods": len(oz_ds["prods"]),
        "oz_regions": oz_ds["regions_count"],
        "oz_excl": oz_ds["excl"],
        "wb_total": wb_ds["total"],
        "wb_kept": wb_ds["kept"],
        "wb_prods": len(wb_ds["prods"]),
        "wb_regions": wb_ds["regions_count"],
        "wb_excl": wb_ds["excl"],
    }

    if args.dry_run:
        return receipt

    s3_ak = cfg.get("S3_ACCESS_KEY", "").strip()
    s3_sk = cfg.get("S3_SECRET_KEY", "").strip()
    s3_bucket = cfg.get("S3_BUCKET", DEFAULT_S3_BUCKET).strip()
    if not s3_ak or not s3_sk:
        raise RuntimeError("Нет S3_ACCESS_KEY / S3_SECRET_KEY для загрузки в Яндекс Облако")

    pub_url, pub_sha = s3_put_public_html(s3_bucket, bounds["filename"], html_bytes, s3_ak, s3_sk)
    receipt["url"] = pub_url
    receipt["sha256"] = pub_sha

    if not args.skip_dashboard:
        pat = cfg.get("STATUS_PAT", "").strip()
        if not pat:
            raise RuntimeError("Нет STATUS_PAT для обновления дашборда automations.json")
        dash_res = update_dashboard_links(pat, pub_url, bounds["label_nom"], ym)
        receipt["dashboard"] = dash_res

    state.setdefault("months", {})[ym] = {
        "url": pub_url,
        "label": bounds["label_nom"],
        "sha256": pub_sha,
        "bytes": len(html_bytes),
        "oz_kept": oz_ds["kept"],
        "wb_kept": wb_ds["kept"],
        "generated_at": dt.datetime.now(MSK).isoformat(timespec="seconds"),
    }
    save_state(state_path, state)

    if not args.no_notify:
        msg = (
            f"📊 <b>Цены покупок по регионам — {bounds['label_nom']}</b>\n"
            f"• Ozon: {_fmt_num(oz_ds['kept']).replace(',', ' ')} зак. ({len(oz_ds['prods'])} тов., {oz_ds['regions_count']} рег.)\n"
            f"• WB: {_fmt_num(wb_ds['kept']).replace(',', ' ')} прод. ({len(wb_ds['prods'])} тов., {wb_ds['regions_count']} рег.)\n"
            f"🔗 <a href=\"{pub_url}\">Открыть отчёт</a> · дашборд обновлён."
        )
        receipt["notified"] = send_owner_telegram(cfg, msg)

    return receipt


def main() -> int:
    ap = argparse.ArgumentParser(description="Сборка и публикация помесячного отчёта цен по регионам (Ozon + WB)")
    ap.add_argument("--month", help="Целевой месяц YYYY-MM (по умолчанию прошлый закрытый месяц по МСК)")
    ap.add_argument("--config-dir", help="Папка с config.json / status-config.json / price-regions-s3.json")
    ap.add_argument("--state-path", help="Путь к state JSON")
    ap.add_argument("--cache-dir", help="Папка кэша сырых выгрузок")
    ap.add_argument("--output", help="Путь сохранения локального HTML")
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
