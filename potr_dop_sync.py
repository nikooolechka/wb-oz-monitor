#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автоподхват доп. потребности («ДОП заказ») из «Заказ на производство» -> «даты готовности» + пересчёт шкал.

Вызывается ежечасно из dategot_fg_sync.py (n8n dXJlpENkRQ0CEpda) до dategot_scale.mirror():
  1. Читает текущий целевой месяц из «даты готовности!B1» (например ДЕКАБРЬ -> вкладка «декабрь»).
  2. Читает свод «Заказ на производство» (1SO8Oak6UHKCKVCMny9vUpxH96ZLrnw_EujIsfck4v6s) по этому месяцу:
     eff = max(ТОТАЛ [C], кратно коробу [D]) — ловит и прямую запись в блок «ДОП заказ» (C растёт сразу по SUMIF),
     и последующее округление до короба в D.
  3. Сверяет с базой уже учтённых значений в /root/asfarm_jobs/potr-dop-state.json:
     - Если eff <= applied_potr[sku] -> дельта 0, НЕ задваивает (в т.ч. когда менеджер позже впишет
       уже заранее учтённые +500 на OptikaSpray_new).
     - Если eff > applied_potr[sku] -> прибавляет (eff - applied_potr[sku]) к «даты готовности!E{row}».
     - При смене месяца в B1 (21-го числа) тихо переинициализирует базу нового месяца без лишних правок.
  4. Сверят «остатки!I» с «даты готовности!E» (и H с произв_стейт, если нужно) и обновляет I/J/D (SPARKLINE)
     там, где потребность изменилась — далее dategot_scale.mirror() зеркалит обновлённый SPARKLINE в «даты готовности!F».
"""
from __future__ import annotations

import datetime
import json
import re
import urllib.parse
from pathlib import Path
from zoneinfo import ZoneInfo

POTR = "1SO8Oak6UHKCKVCMny9vUpxH96ZLrnw_EujIsfck4v6s"
DG = "1pRT8ALdpE3JhJbstbigX2V48DyUMXX1awiBBnFOjChY"
DGTAB = "даты готовности"
OST = "1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"
OSTTAB = "остатки"
OSTGID = 1290662357
STATE_PATH = Path("/root/asfarm_jobs/potr-dop-state.json")
MSK = ZoneInfo("Europe/Moscow")

MONTHS = {
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
}
ALIAS = {"orallubrikant": "spraydlyapolostyrta"}


def _canon(a: str | None) -> str:
    a = (a or "").strip().lower()
    return ALIAS.get(a, a)


def _num(x) -> int:
    if x is None:
        return 0
    if isinstance(x, (int, float)):
        return int(round(x))
    s = str(x).strip().split(",")[0].split(".")[0]
    d = re.sub(r"[^\d]", "", s)
    return int(d) if d else 0


def _col_letter(i: int) -> str:
    s = ""
    i += 1
    while i > 0:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _gh(p: float) -> str:
    p = max(0.0, min(p, 1.2))
    st = [
        (0.0, (0.91, 0.37, 0.37)),
        (0.5, (1.0, 0.84, 0.42)),
        (0.8, (0.80, 0.84, 0.45)),
        (0.95, (0.52, 0.80, 0.47)),
        (1.2, (0.26, 0.74, 0.36)),
    ]
    for i in range(len(st) - 1):
        a, ca = st[i]
        b, cb = st[i + 1]
        if p <= b:
            t = (p - a) / (b - a) if b > a else 0.0
            return "#%02X%02X%02X" % (
                int((ca[0] + (cb[0] - ca[0]) * t) * 255),
                int((ca[1] + (cb[1] - ca[1]) * t) * 255),
                int((ca[2] + (cb[2] - ca[2]) * t) * 255),
            )
    c = st[-1][1]
    return "#%02X%02X%02X" % (int(c[0] * 255), int(c[1] * 255), int(c[2] * 255))


def sparkline_formula(prod: int, pot: int) -> tuple[str, float | str]:
    pct = (prod / pot) if pot else 1.0
    col = _gh(1.2 if (pot == 0 and prod > 0) else pct)
    bar = max(0, min(int(round(pct * 100)), 100))
    fml = '=SPARKLINE(' + str(bar) + ';{"charttype"\\"bar";"max"\\100;"color1"\\"' + col + '";"empty"\\"zero"})'
    return fml, (pct if pot else "")


def _atomic_write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def read_potr_month(gapi, month: str) -> dict[str, int]:
    meta = gapi("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{POTR}?fields=sheets(properties(title,hidden))")
    tabs = {p["properties"]["title"].strip().lower(): p["properties"]["title"] for p in meta.get("sheets", [])}
    tab_title = tabs.get(month.lower())
    if not tab_title:
        return {}
    rows = gapi(
        "GET",
        f"https://sheets.googleapis.com/v4/spreadsheets/{POTR}/values/{urllib.parse.quote(tab_title + '!A1:E40')}?valueRenderOption=UNFORMATTED_VALUE",
    ).get("values", [])
    out: dict[str, int] = {}
    for r in rows[1:]:
        bcol = str(r[1] if len(r) > 1 else "").strip()
        if not bcol or bcol.upper() == "ВБ" or bcol.lower() == "тотал":
            break
        c_val = _num(r[2] if len(r) > 2 else 0)
        d_val = _num(r[3] if len(r) > 3 else 0)
        out[_canon(bcol)] = max(c_val, d_val)
    return out


def sync_dop_and_scales(gapi, *, dry: bool = False) -> dict:
    # 1. Читаем «даты готовности»
    dg = gapi(
        "GET",
        f"https://sheets.googleapis.com/v4/spreadsheets/{DG}/values/{urllib.parse.quote(DGTAB + '!A1:L80')}?valueRenderOption=UNFORMATTED_VALUE",
    ).get("values", [])
    if not dg or len(dg[0]) < 5:
        return {"ok": False, "error": "empty даты готовности"}

    active_month = str(dg[0][1] if len(dg[0]) > 1 else "").strip().lower()
    dh = [str(x).lower() for x in dg[0]]

    def _find(*keys: str):
        for idx, h in enumerate(dh):
            if all(k in h for k in keys):
                return idx
        return None

    i_art = _find("артикул")
    i_potr = _find("потребность")
    if i_art is None or i_potr is None:
        return {"ok": False, "error": "missing headers in даты готовности"}

    dg_rows_by_art: dict[str, tuple[int, int | None]] = {}
    for idx in range(1, len(dg)):
        r = dg[idx]
        art = str(r[i_art] if len(r) > i_art else "").strip()
        if not art or art.lower() == "тотал":
            continue
        c = _canon(art)
        if c in dg_rows_by_art:
            continue
        raw_goal = "".join(str(r[i_potr]).split()) if len(r) > i_potr and r[i_potr] not in (None, "") else ""
        goal = int(re.split(r"[.,]", raw_goal)[0]) if re.fullmatch(r"[0-9]+(?:[.,]0+)?", raw_goal) else None
        dg_rows_by_art[c] = (idx + 1, goal)

    # 2. Проверяем доп. потребность в «Заказ на производство» для активного месяца
    dop_applied: list[dict] = []
    if active_month in MONTHS:
        live_potr = read_potr_month(gapi, active_month)
        if live_potr:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
            if state.get("month") != active_month:
                # Новый месяц (после перехода 21-го числа) — просто фиксируем базу без дозаписи
                new_state = {
                    "month": active_month,
                    "applied_potr": live_potr,
                    "updated_at": datetime.datetime.now(MSK).isoformat(),
                }
                if not dry:
                    _atomic_write(STATE_PATH, new_state)
            else:
                applied = dict(state.get("applied_potr") or {})
                dg_updates = []
                state_changed = False
                for sku, eff in live_potr.items():
                    prev = applied.get(sku)
                    if prev is None:
                        applied[sku] = eff
                        state_changed = True
                        continue
                    if eff > prev and sku in dg_rows_by_art:
                        row_num, cur_goal = dg_rows_by_art[sku]
                        delta = eff - prev
                        new_goal = (cur_goal or 0) + delta
                        dg_updates.append({
                            "range": f"{DGTAB}!{_col_letter(i_potr)}{row_num}",
                            "values": [[new_goal]],
                        })
                        dg_rows_by_art[sku] = (row_num, new_goal)
                        applied[sku] = eff
                        state_changed = True
                        dop_applied.append({
                            "sku": sku,
                            "row": row_num,
                            "delta": delta,
                            "old_goal": cur_goal,
                            "new_goal": new_goal,
                            "potr_prev": prev,
                            "potr_now": eff,
                        })
                if dg_updates and not dry:
                    gapi(
                        "POST",
                        f"https://sheets.googleapis.com/v4/spreadsheets/{DG}/values:batchUpdate",
                        {"valueInputOption": "USER_ENTERED", "data": dg_updates},
                    )
                if state_changed and not dry:
                    state["applied_potr"] = applied
                    state["updated_at"] = datetime.datetime.now(MSK).isoformat()
                    _atomic_write(STATE_PATH, state)

    # 3. Пересчёт I/J/D на листе «остатки» везде, где потребность в «даты готовности» отличается от I или нет шкалы
    ost_val = gapi(
        "GET",
        f"https://sheets.googleapis.com/v4/spreadsheets/{OST}/values/{urllib.parse.quote(OSTTAB + '!A1:K80')}?valueRenderOption=UNFORMATTED_VALUE",
    ).get("values", [])
    ost_frm = gapi(
        "GET",
        f"https://sheets.googleapis.com/v4/spreadsheets/{OST}/values/{urllib.parse.quote(OSTTAB + '!A1:D80')}?valueRenderOption=FORMULA",
    ).get("values", [])

    # Подстраховка prod из произв_стейт на случай если в H было 0 после исправления артикула
    ps_prod: dict[str, int] = {}
    try:
        ps_rows = gapi(
            "GET",
            f"https://sheets.googleapis.com/v4/spreadsheets/{OST}/values/{urllib.parse.quote('произв_стейт!A1:D300')}?valueRenderOption=UNFORMATTED_VALUE",
        ).get("values", [])
        for pr in ps_rows:
            if pr and pr[0]:
                ka = _canon(str(pr[0]).split("|")[0])
                if ka:
                    ps_prod[ka] = ps_prod.get(ka, 0) + _num(pr[2] if len(pr) > 2 else 0)
    except Exception:
        pass

    ost_updates = []
    ost_fmt = []
    scales_updated: list[dict] = []
    seen_art: set[str] = set()
    for i in range(2, len(ost_val)):
        r = ost_val[i]
        nm = str(r[0] if len(r) > 0 else "").strip()
        art = str(r[1] if len(r) > 1 else "").strip()
        if not art or art.upper() == "ИТОГО" or nm.upper() == "ИТОГО" or "нов" in art.lower():
            continue
        c = _canon(art)
        if c in seen_art:
            continue
        seen_art.add(c)
        pot = dg_rows_by_art[c][1] if c in dg_rows_by_art else None
        if pot is None:
            continue
        row_num = i + 1
        cur_h = _num(r[7] if len(r) > 7 else 0)
        prod = cur_h if cur_h > 0 else ps_prod.get(c, 0)
        cur_i_raw = r[8] if len(r) > 8 else ""
        cur_i = _num(cur_i_raw) if cur_i_raw not in ("", None) else None
        cur_d = str(ost_frm[i][3] if (i < len(ost_frm) and len(ost_frm[i]) > 3) else "")
        exp_d, exp_j = sparkline_formula(prod, pot)
        need_update = (cur_i != pot) or (cur_d != exp_d) or (cur_h != prod)
        if need_update:
            if cur_h != prod:
                ost_updates.append({"range": f"{OSTTAB}!H{row_num}", "values": [[prod]]})
            ost_updates.append({"range": f"{OSTTAB}!I{row_num}", "values": [[pot]]})
            ost_updates.append({"range": f"{OSTTAB}!J{row_num}", "values": [[exp_j]]})
            ost_updates.append({"range": f"{OSTTAB}!D{row_num}", "values": [[exp_d]]})
            ost_fmt.append(
                {
                    "repeatCell": {
                        "range": {"sheetId": OSTGID, "startRowIndex": i, "endRowIndex": i + 1, "startColumnIndex": 9, "endColumnIndex": 10},
                        "cell": {"userEnteredFormat": {"numberFormat": {"type": "PERCENT", "pattern": "0%"}}},
                        "fields": "userEnteredFormat.numberFormat",
                    }
                }
            )
            scales_updated.append({
                "sku": art,
                "row": row_num,
                "prod": prod,
                "old_pot": cur_i,
                "new_pot": pot,
                "pct": round(exp_j * 100) if isinstance(exp_j, float) else None,
            })

    if ost_updates and not dry:
        gapi(
            "POST",
            f"https://sheets.googleapis.com/v4/spreadsheets/{OST}/values:batchUpdate",
            {"valueInputOption": "USER_ENTERED", "data": ost_updates},
        )
        if ost_fmt:
            gapi("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{OST}:batchUpdate", {"requests": ost_fmt})

    return {
        "ok": True,
        "month": active_month,
        "dry": dry,
        "dop_applied": dop_applied,
        "scales_updated": scales_updated,
    }
