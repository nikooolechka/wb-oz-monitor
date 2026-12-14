#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автосинхронизация диапазонов цен Ozon с картой из Google-таблицы «цены АС фарм» (вкладка «Лист5»).

Как работает:
1. Читает «Лист5» таблицы PRICES_SHEET_ID (строка 1 — даты блоков, строка 2 — заголовки столбцов,
   столбец A с 3-й строки — артикулы Ozon).
2. Находит все блоки дат в строке 1 (поддерживает DD.MM, DD.MM.YY, DD.MM.YYYY, YYYY-MM-DD, объединённые
   и необъединённые ячейки) и внутри каждого блока находит столбец «диапазон» (исключая «старые диапазоны»).
3. Выбирает самую свежую дату, у которой заполнено ≥ MIN_ACTIVE_SKUS валидных коридоров (защита от
   полузаполненного нового столбца в момент редактирования таблицы).
4. Строго валидирует каждую непустую ячейку (`lo-hi`, `0 < lo <= hi <= 100000`). При опечатке в таблице
   НЕ перезаписывает действующие диапазоны и возвращает `ok: false` с точным адресом ячейки.
5. Если диапазоны изменились по сравнению с `/root/asfarm_jobs/source/oz_channel_ranges.json`:
   - делает бэкап, атомарно обновляет `oz_channel_ranges.json`, перечитывает и проверяет `oz_alert_ranges.read_ranges`;
   - зеркалирует `oz_channel_ranges.json` на GitHub `nikooolechka/wb-oz-monitor` (best-effort);
   - отправляет алерт в канал «АС Фарм изменения»: «Диапазоны Ozon обновлены от <дата>» со списком изменений.
6. Если ничего не изменилось — тихо подтверждает актуальность (`ok: true, updated: false, verified: true`),
   без лишних сообщений в канал.
"""
from __future__ import annotations

import base64
import datetime as dt
import fcntl
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
ROOT = Path(__file__).resolve().parent
# Поддержка запуска и из /root/asfarm_jobs/oz_ranges_sync.py, и локально из code/wb-oz-monitor/
SOURCE_DIR = ROOT / "source" if (ROOT / "source").is_dir() else ROOT
RANGES_PATH = SOURCE_DIR / "oz_channel_ranges.json"
STATE_PATH = ROOT / "oz-ranges-sync-state.json"
LAST_PATH = ROOT / "oz-ranges-sync-last.json"
LOCK_PATH = ROOT / "oz-ranges-sync.lock"
TAB_CANDIDATES = ("Лист5", "Лист 5")
MIN_ACTIVE_SKUS = 15
MAX_REASONABLE_PRICE = 100_000


def _atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        tmp.chmod(mode)
    tmp.replace(path)


def _col_letter(col_idx: int) -> str:
    col = ""
    n = col_idx + 1
    while n:
        n, rem = divmod(n - 1, 26)
        col = chr(65 + rem) + col
    return col


def parse_header_date(raw: str, today: dt.date) -> tuple[dt.date, str] | None:
    """Распознаёт дату в заголовке строки 1 (DD.MM.YY, DD.MM.YYYY, DD.MM, YYYY-MM-DD)."""
    s = str(raw or "").strip()
    if not s:
        return None
    # YYYY-MM-DD
    m_iso = re.search(r"(?<!\d)(20\d{2})[-./](\d{1,2})[-./](\d{1,2})(?!\d)", s)
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            parsed = dt.date(y, mo, d)
            return parsed, f"{d:02d}.{mo:02d}.{y % 100:02d}"
        except ValueError:
            return None

    # DD.MM.YYYY or DD.MM.YY
    m_full = re.search(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})(?!\d)", s)
    if m_full:
        d, mo, y_raw = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        y = 2000 + y_raw if y_raw < 100 else y_raw
        try:
            parsed = dt.date(y, mo, d)
            return parsed, f"{d:02d}.{mo:02d}.{y % 100:02d}"
        except ValueError:
            return None

    # DD.MM (без года — выбираем год, ближайший к today и не дальше +45 дней в будущее)
    m_short = re.search(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?!\d)", s)
    if m_short:
        d, mo = int(m_short.group(1)), int(m_short.group(2))
        cands = []
        for y in (today.year - 1, today.year, today.year + 1):
            try:
                cand = dt.date(y, mo, d)
            except ValueError:
                continue
            delta = (cand - today).days
            if delta <= 45:
                cands.append((abs(delta), cand))
        if cands:
            cands.sort(key=lambda x: x[0])
            best = cands[0][1]
            return best, f"{d:02d}.{mo:02d}.{best.year % 100:02d}"
    return None


def parse_range_cell(raw: str) -> list[int] | None:
    """Парсит ячейку вида '520-560', '1 330 – 1 390' в [lo, hi]. Пустая → None; кривая → ValueError."""
    s = str(raw or "").replace("\xa0", " ").replace("₽", "").strip()
    if not s or s in ("-", "—", "–"):
        return None
    m = re.fullmatch(r"(\d[\d\s]*)\s*[-–—]\s*(\d[\d\s]*)", s)
    if not m:
        raise ValueError(f"неверный формат диапазона {raw!r}")
    lo = int(re.sub(r"\s+", "", m.group(1)))
    hi = int(re.sub(r"\s+", "", m.group(2)))
    if not (0 < lo <= hi <= MAX_REASONABLE_PRICE):
        raise ValueError(f"некорректные границы {lo}–{hi}")
    return [lo, hi]


def extract_latest_ranges(
    values: list[list[str]],
    merges: list[dict] | None,
    today: dt.date,
) -> dict:
    """Извлекает самый свежий заполненный блок диапазонов Ozon из матрицы Лист5."""
    if len(values) < 3:
        raise ValueError("Лист5 содержит меньше 3 строк")
    row1 = values[0]
    row2 = values[1]
    max_cols = max(len(row1), len(row2))

    # Карта объединённых ячеек строки 1: startCol -> endCol (exclusive)
    row1_merges: dict[int, int] = {}
    for mg in merges or []:
        if mg.get("startRowIndex") == 0 and mg.get("endRowIndex", 0) >= 1:
            row1_merges[int(mg["startColumnIndex"])] = int(mg["endColumnIndex"])

    # 1. Находим все заголовки дат в строке 1 (начиная со столбца B = index 1)
    date_cols: list[tuple[int, dt.date, str, str]] = []
    for c in range(1, len(row1)):
        parsed = parse_header_date(row1[c], today)
        if parsed:
            date_cols.append((c, parsed[0], parsed[1], str(row1[c]).strip()))
    if not date_cols:
        raise ValueError("В строке 1 Лист5 не найдено ни одной даты")

    # 2. Для каждого блока даты определяем границы столбцов и ищем столбец «диапазон» в строке 2
    blocks = []
    for idx, (start_c, d_obj, d_label, raw_label) in enumerate(date_cols):
        next_date_c = date_cols[idx + 1][0] if idx + 1 < len(date_cols) else max_cols
        end_c = row1_merges.get(start_c, next_date_c)
        if end_c <= start_c:
            end_c = next_date_c
        # Если merge покрывает меньше, чем до следующей даты, но правее до следующей даты есть колонки,
        # доверяем merge, если внутри него найден «диапазон», иначе расширяем до next_date_c.
        def find_range_col(c0: int, c1: int) -> int | None:
            exact = None
            partial = None
            for col in range(c0, min(c1, len(row2))):
                hdr = re.sub(r"\s+", " ", str(row2[col] or "").strip().lower())
                if not hdr or "стар" in hdr:
                    continue
                if hdr in ("диапазон", "диапазоны", "новый диапазон", "новые диапазоны"):
                    exact = col
                    break
                if "диапазон" in hdr and partial is None:
                    partial = col
            return exact if exact is not None else partial

        rng_col = find_range_col(start_c, end_c)
        if rng_col is None and next_date_c > end_c:
            rng_col = find_range_col(start_c, next_date_c)
        if rng_col is None:
            continue

        # 3. Читаем строки артикулов (столбец A, с 3-й строки)
        ranges: dict[str, list[int] | None] = {}
        active_count = 0
        bad_cells = []
        for r_idx in range(2, len(values)):
            row = values[r_idx]
            sku = str(row[0]).strip() if row else ""
            if not sku:
                continue
            cell_val = row[rng_col] if rng_col < len(row) else ""
            try:
                bounds = parse_range_cell(cell_val)
            except ValueError as exc:
                bad_cells.append(f"{_col_letter(rng_col)}{r_idx + 1} ({sku}): {exc}")
                continue
            ranges[sku] = bounds
            if bounds is not None:
                active_count += 1

        blocks.append({
            "date": d_obj,
            "date_iso": d_obj.isoformat(),
            "date_label": d_label,
            "raw_label": raw_label,
            "date_col": _col_letter(start_c),
            "range_col": _col_letter(rng_col),
            "range_header": str(row2[rng_col]).strip(),
            "ranges": ranges,
            "active_count": active_count,
            "bad_cells": bad_cells,
        })

    if not blocks:
        raise ValueError("Под датами в строке 1 Лист5 не найдено ни одного столбца «диапазон»")

    # Сортируем: сначала самые свежие по дате, при равной дате — самый правый столбец
    blocks.sort(key=lambda b: (b["date"], b["range_col"]))
    newest = blocks[-1]

    # Если у самой новой даты вообще нет ошибок, но она ещё почти пустая (< MIN_ACTIVE_SKUS) —
    # значит таблицу только начали заполнять: берём предыдущую полную дату и помечаем draft_date.
    draft_date = None
    chosen = newest
    if newest["active_count"] < MIN_ACTIVE_SKUS and not newest["bad_cells"]:
        complete = [b for b in blocks[:-1] if b["active_count"] >= MIN_ACTIVE_SKUS]
        if complete:
            draft_date = f"{newest['date_label']} ({newest['active_count']} SKU — ещё не заполнена)"
            chosen = complete[-1]

    if chosen["bad_cells"]:
        raise ValueError(
            f"Ошибки формата в Лист5 ({chosen['date_label']}, столбец {chosen['range_col']}): "
            + "; ".join(chosen["bad_cells"][:5])
        )
    if chosen["active_count"] < MIN_ACTIVE_SKUS:
        raise ValueError(
            f"Слишком мало заполненных диапазонов в Лист5 ({chosen['date_label']}): "
            f"{chosen['active_count']} < {MIN_ACTIVE_SKUS}"
        )

    chosen["draft_date"] = draft_date
    chosen["all_dates"] = [f"{b['date_label']}({b['range_col']}:{b['active_count']})" for b in blocks]
    return chosen


def diff_ranges(
    old: dict[str, list[int] | None],
    new: dict[str, list[int] | None],
) -> list[dict]:
    """Возвращает упорядоченный список изменений между старыми и новыми диапазонами."""
    changes = []
    all_keys = list(new.keys()) + [k for k in old.keys() if k not in new]
    for sku in all_keys:
        ov = old.get(sku)
        nv = new.get(sku)
        if ov != nv:
            changes.append({"sku": sku, "old": ov, "new": nv})
    return changes


def _fmt_bounds(b: list[int] | None) -> str:
    return f"{b[0]}–{b[1]}" if b else "нет"


def format_channel_alert(date_label: str, active_count: int, changes: list[dict], range_col: str) -> str:
    lines = [
        f"✅ <b>Диапазоны Ozon обновлены от {html.escape(date_label)}</b>",
        f"Источник: «цены АС фарм» → Лист5 (столбец {range_col}, активных SKU: <b>{active_count}</b>)",
    ]
    if changes:
        lines.append(f"Изменено позиций: <b>{len(changes)}</b>")
        item_lines = [
            f"• <b>{html.escape(ch['sku'])}</b>: {_fmt_bounds(ch['old'])} → <b>{_fmt_bounds(ch['new'])} ₽</b>"
            for ch in changes
        ]
        if len(item_lines) > 6:
            lines.append("<blockquote expandable>" + "\n".join(item_lines) + "</blockquote>")
        else:
            lines.extend(item_lines)
    return "\n".join(lines)


def _load_sheet_data(sa_json: str, sheet_id: str) -> tuple[str, list[list[str]], list[dict]]:
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    cred = service_account.Credentials.from_service_account_info(
        json.loads(sa_json),
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"],
    )
    svc = build("sheets", "v4", credentials=cred, cache_discovery=False)
    meta = svc.spreadsheets().get(
        spreadsheetId=sheet_id,
        fields="sheets(properties(title),merges)",
    ).execute()

    tab_title = None
    merges = []
    for sh in meta.get("sheets", []):
        title = sh["properties"]["title"]
        if title.strip().lower() in {t.lower() for t in TAB_CANDIDATES}:
            tab_title = title
            merges = sh.get("merges") or []
            break
    if not tab_title:
        raise RuntimeError("Вкладка «Лист5» не найдена в таблице «цены АС фарм»")

    resp = svc.spreadsheets().values().get(
        spreadsheetId=sheet_id,
        range=f"'{tab_title}'!A1:ZZ200",
        valueRenderOption="FORMATTED_VALUE",
    ).execute()
    return tab_title, resp.get("values") or [], merges


def _sync_github(new_bytes: bytes, date_label: str) -> str:
    """Зеркалирует oz_channel_ranges.json в GitHub (best-effort, не ломает основной синк)."""
    sc_path = ROOT / "status-config.json"
    if not sc_path.is_file():
        return "skipped:no_status_config"
    pat = (json.loads(sc_path.read_text(encoding="utf-8")).get("STATUS_PAT") or "").strip()
    if not pat:
        return "skipped:no_pat"
    url = "https://api.github.com/repos/nikooolechka/wb-oz-monitor/contents/oz_channel_ranges.json"
    hdr = {
        "Authorization": "Bearer " + pat,
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "asfarm-oz-ranges-sync",
    }
    try:
        cur = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=20).read().decode("utf-8"))
        if base64.b64decode(cur["content"]) == new_bytes:
            return "unchanged"
        body = json.dumps({
            "message": f"Auto-sync Ozon price ranges from Лист5 ({date_label})",
            "content": base64.b64encode(new_bytes).decode("ascii"),
            "sha": cur["sha"],
            "branch": "main",
        }).encode("utf-8")
        res = json.loads(urllib.request.urlopen(
            urllib.request.Request(url, data=body, headers=hdr, method="PUT"), timeout=25
        ).read().decode("utf-8"))
        return "committed:" + res["commit"]["sha"][:10]
    except Exception as exc:
        return f"warn:{type(exc).__name__}:{str(exc)[:80]}"


def run(dry: bool = False) -> dict:
    cfg_path = ROOT / "config.json"
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        for k, v in cfg.items():
            os.environ.setdefault(k, str(v))

    sheet_id = (os.environ.get("PRICES_SHEET_ID") or "").strip()
    sa_json = (os.environ.get("GSHEETS_SA_JSON") or "").strip()
    if not sheet_id or not sa_json:
        raise RuntimeError("Не заданы PRICES_SHEET_ID или GSHEETS_SA_JSON")

    now_msk = dt.datetime.now(MSK)
    tab_title, values, merges = _load_sheet_data(sa_json, sheet_id)
    chosen = extract_latest_ranges(values, merges, now_msk.date())
    new_ranges = chosen["ranges"]

    old_ranges: dict[str, list[int] | None] = {}
    if RANGES_PATH.is_file():
        old_ranges = json.loads(RANGES_PATH.read_text(encoding="utf-8"))

    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.is_file() else {}
    prev_date_iso = state.get("date_iso")
    changes = diff_ranges(old_ranges, new_ranges)
    date_advanced = bool(prev_date_iso and chosen["date_iso"] > prev_date_iso)
    need_update = bool(changes) or date_advanced
    new_json_text = json.dumps(new_ranges, ensure_ascii=False, indent=2) + "\n"
    new_sha = hashlib.sha256(new_json_text.encode("utf-8")).hexdigest()[:12]

    gh_status = "unchanged"
    alert_sent = False
    if need_update and not dry:
        if RANGES_PATH.is_file():
            bak = RANGES_PATH.with_name(f"oz_channel_ranges.json.bak-{now_msk.strftime('%Y%m%d-%H%M%S')}")
            bak.write_bytes(RANGES_PATH.read_bytes())
        _atomic_write_text(RANGES_PATH, new_json_text)

        # Строгая верификация обратным чтением через боевой парсер oz_alert_ranges
        sys.path.insert(0, str(SOURCE_DIR))
        import oz_alert_ranges as oar
        verified_map = oar.read_ranges(RANGES_PATH)
        expected_active = {k: tuple(v) for k, v in new_ranges.items() if v is not None}
        if verified_map != expected_active:
            raise RuntimeError("Верификация oz_channel_ranges.json после записи не совпала")

        gh_status = _sync_github(new_json_text.encode("utf-8"), chosen["date_label"])

        # Алерт в канал «АС Фарм изменения» только при реальном обновлении
        import notify
        msg = format_channel_alert(chosen["date_label"], chosen["active_count"], changes, chosen["range_col"])
        notify.send(msg)
        alert_sent = True
    else:
        # Даже без изменений проверяем, что файл на диске валиден и читается oz_alert_ranges
        sys.path.insert(0, str(SOURCE_DIR))
        import oz_alert_ranges as oar
        verified_map = oar.read_ranges(RANGES_PATH)
        if len(verified_map) < MIN_ACTIVE_SKUS:
            raise RuntimeError(f"На диске слишком мало диапазонов Ozon: {len(verified_map)}")

    new_state = {
        "date_iso": chosen["date_iso"],
        "date_label": chosen["date_label"],
        "raw_label": chosen["raw_label"],
        "tab": tab_title,
        "range_col": chosen["range_col"],
        "active_count": chosen["active_count"],
        "sha256": new_sha,
        "last_checked": now_msk.isoformat(timespec="seconds"),
        "last_updated": now_msk.isoformat(timespec="seconds") if (need_update and not dry) else state.get("last_updated"),
        "last_changes_count": len(changes) if need_update else state.get("last_changes_count", 0),
    }
    if not dry:
        _atomic_write_text(STATE_PATH, json.dumps(new_state, ensure_ascii=False, indent=2) + "\n", mode=0o600)

    out = {
        "ok": True,
        "verified": True,
        "dry_run": dry,
        "checked_at": now_msk.isoformat(timespec="seconds"),
        "tab": tab_title,
        "date_iso": chosen["date_iso"],
        "date_label": chosen["date_label"],
        "range_col": chosen["range_col"],
        "active_count": chosen["active_count"],
        "all_dates": chosen["all_dates"],
        "draft_date": chosen["draft_date"],
        "updated": bool(need_update and not dry),
        "changes_count": len(changes),
        "changes": changes[:15],
        "alert_sent": alert_sent,
        "github": gh_status,
        "sha256": new_sha,
    }
    if not dry:
        _atomic_write_text(LAST_PATH, json.dumps(out, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return out


if __name__ == "__main__":
    dry_flag = ("--dry-run" in sys.argv) or (os.environ.get("DRY") == "1")
    try:
        with open(LOCK_PATH, "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = run(dry=dry_flag)
            print(json.dumps(res, ensure_ascii=False))
    except Exception as exc:
        err_out = {
            "ok": False,
            "verified": False,
            "checked_at": dt.datetime.now(MSK).isoformat(timespec="seconds"),
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
        print(json.dumps(err_out, ensure_ascii=False))
        raise SystemExit(1)
