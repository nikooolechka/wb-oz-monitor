#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Монитор раздела Ozon «Заявки на вывоз и утилизацию» (все 4 вкладки).

Гибридная сверка:
  1. Ночной снимок всех 4 вкладок из ЛК Ozon (AF-BOT, профиль ozseller):
     - Черновики (StockDraft)
     - Вывоз со склада (Stock)
     - Вывоз с поставки (Supply)
     - Утилизация (Utilization — включая статус «Утилизируется» и «Утилизировано»)
  2. Перепроверка по официальному Ozon Seller API:
     - POST /v1/removal/from-stock/list
     - POST /v1/removal/from-supply/list
     - POST /v1/analytics/decommissioned-goods (FBO AUTODISPOSAL* / SELLER_UTILIZATION)

Режимы:
  - SEED=1: фиксирует текущие заявки всех 4 вкладок + API как стартовую базу без отправки в канал.
  - DRAFT_DM=1: отправляет черновик-образец на реальных последних заявках владелице в личку.
  - Штатный режим (n8n, пн–пт 10:20 МСК): шлёт одним сообщением только НОВЫЕ заявки в канал
    «АС Фарм изменения» с тегом @GiuliaK и соблюдением тихих часов.
"""
from __future__ import annotations

import datetime
import fcntl
import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
CTX = ssl._create_unverified_context()

ROOT = Path(os.environ.get("OZ_RETURNS_ROOT") or "/root/asfarm_jobs")
LOCK_PATH = ROOT / "oz-returns-monitor.lock"
STATE_PATH = Path(os.environ.get("OZ_RETURNS_STATE") or (ROOT / "oz-returns-state.json"))
AFBOT_SNAP_PATH = Path(os.environ.get("OZ_RETURNS_AFBOT_SNAP") or (ROOT / "oz_returns_latest.json"))
LAST_JSON = ROOT / "oz-returns-monitor-last.json"
LAST_LOG = ROOT / "oz-returns-monitor-last.log"

OWNER_DM_CHAT_ID = os.environ.get("OWNER_DM_CHAT_ID", "")
RETURNS_URL = "https://seller.ozon.ru/app/fbo-operations/returns"

SKU_TO_OFFER = {
    "4426028510": "Oral_cherry",
    "3571493450": "Dental_40_zemlyanika",
    "1420874181": "Dental_100",
    "4569739061": "makeup_30",
    "503580135": "Cryolipolysis50",
    "503580134": "Cryolipolysis50",
    "1220498824": "Crio_L25(new)",
    "1220498823": "Crio_L25(new)",
    "1560047806": "Irrigator_500",
    "5755297098": "makeup_50",
    "718873591": "CrioL50",
    "718873592": "CrioL50",
    "736267319": "OptikaSpray_new",
    "736267318": "OptikaSpray_new",
    "5935269049": "irrigator_new_05",
    "4946629934": "extract_romashka",
    "5935273352": "irrigator_new_1",
    "1938973353": "Irrigator_1000",
    "643672053": "CrioGel1l",
    "643672052": "CrioGel1l",
    "3571496840": "Dental_20_zemlyanika",
    "823756780": "Dental_40",
    "823756781": "Dental_40",
    "4945955292": "extract_pihta",
    "3044396307": "Dental_100_zemlyanika",
    "534413276": "cryolipolysis25",
    "534413277": "cryolipolysis25",
    "3731025845": "Dental_40_natural",
    "735634625": "Dental50",
    "735634624": "Dental50",
    "3761797186": "Zub_pasta_det",
    "3044386906": "Dental_100_banan",
    "1661801318": "spraydlyapolostyrta",
    "562217973": "Dental20",
    "562217972": "Dental20",
    "6346290628": "Dental_100_natural",
    "2046358494": "CrioGel_5",
}

STATE_RU = {
    "DeliveryPointDraftEditable": "Черновик (можно редактировать)",
    "OzonDeliveryDraftEditable": "Черновик (можно редактировать)",
    "DeliveryPointReturnNew": "Обрабатывается",
    "DeliveryPointReturnFormed": "Сформирована",
    "DeliveryPointReturnPrepareToShipping": "Готовится к отправке",
    "DeliveryPointReturnSentToLogistic": "В пути",
    "DeliveryPointReturnPartiallyArrivedToDeliveryPoint": "Частично в пункте вывоза",
    "DeliveryPointReturnArrivedToDeliveryPoint": "Готова к получению",
    "DeliveryPointReturnCompleted": "Завершена",
    "DeliveryPointReturnClosedUnshipped": "Закрыта без отгрузки",
    "DeliveryPointReturnCancelled": "Отменена",
    "DeliveryPointReturnCancelledBySupplier": "Отменена продавцом",
    "OzonDeliveryNew": "Новая",
    "OzonDeliveryPrepareToShipping": "Готовится к отправке",
    "OzonDeliverySentToLogistic": "В пути",
    "OzonDeliveryCompleted": "Завершена",
    "OzonDeliveryCancelled": "Отменена",
    "OzonDeliveryCancelledBySupplier": "Отменена продавцом",
    "SelfPickupCancelledBySupplier": "Отменена продавцом",
    "Cancelled": "Отменена",
    "AwaitingForShipmentInfo": "Ожидает данных об отгрузке",
    "ReadyToShipping": "Готова к отгрузке",
    "Shipping": "В пути",
    "Utilizing": "Утилизируется",
    "Utilized": "Утилизировано",
}

SHIPMENT_RU = {
    "DeliveryPoint": "Из ПВЗ",
    "OzonDelivery": "Курьером Ozon",
    "SelfPickup": "Самовывоз",
}

REASON_RU = {
    "AutoUtilization": "Автоутилизация",
    "AUTODISPOSAL_STOCK": "Автоутилизация",
    "SELLER_UTILIZATION": "Утилизация по заявке",
}

_LOGS: list[str] = []


def log(msg: str) -> None:
    ts = datetime.datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S")
    _LOGS.append(f"[{ts}] {msg}")


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except Exception:
        pass
    tmp.replace(path)


def fmt_date_short(iso_str: str | None) -> str:
    s = str(iso_str or "").strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if not m:
        return s[:10]
    return f"{m.group(3)}.{m.group(2)}"


def fmt_items_summary(items: dict[str, int]) -> str:
    if not items:
        return ""
    parts = [f"{k} ({v} шт.)" for k, v in sorted(items.items(), key=lambda kv: (-kv[1], kv[0]))]
    if len(parts) > 3:
        return ", ".join(parts[:3]) + f" и ещё {len(parts) - 3}"
    return ", ".join(parts)


def oz_post(cid: str, key: str, path: str, body: dict) -> dict:
    for attempt in range(5):
        time.sleep(2.0 if attempt == 0 else 3.5 * attempt)
        req = urllib.request.Request(
            "https://api-seller.ozon.ru" + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Client-Id": str(cid), "Api-Key": str(key), "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, context=CTX, timeout=30) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 4:
                continue
            raise
    raise RuntimeError(f"Ozon API rate limit on {path}")


def fetch_seller_api(cid: str, key: str, days: int = 88) -> dict:
    today = datetime.datetime.now(MSK).date()
    d_from = (today - datetime.timedelta(days=days)).isoformat()
    d_to = today.isoformat()

    def fetch_removal(ep: str) -> list[dict]:
        rows: list[dict] = []
        last_id = 0
        for _ in range(20):
            body: dict = {"date_from": d_from, "date_to": d_to, "limit": 500}
            if last_id:
                body["last_id"] = last_id
            d = oz_post(cid, key, ep, body)
            chunk = d.get("returns_summary_report_rows") or []
            rows.extend(chunk)
            nxt = d.get("last_id") or 0
            if not chunk or len(chunk) < 500 or not nxt or nxt == last_id:
                break
            last_id = nxt
        return rows

    stock_rows = fetch_removal("/v1/removal/from-stock/list")
    supply_rows = fetch_removal("/v1/removal/from-supply/list")

    decomm_rows: list[dict] = []
    for page in range(1, 30):
        d = oz_post(cid, key, "/v1/analytics/decommissioned-goods", {
            "filter": {
                "date_from": d_from + "T00:00:00Z",
                "date_to": d_to + "T23:59:59Z",
                "delivery_schema": "FBO",
            },
            "page": page,
            "page_size": 99,
        })
        chunk = d.get("items") or []
        decomm_rows.extend(chunk)
        if len(chunk) < 99:
            break

    util_rows = [
        x for x in decomm_rows
        if "DISPOSAL" in str(x.get("dispose_reason") or "") or "UTIL" in str(x.get("dispose_reason") or "")
    ]
    return {
        "ok": True,
        "fetched_at": datetime.datetime.now(MSK).isoformat(timespec="seconds"),
        "stock_rows": stock_rows,
        "supply_rows": supply_rows,
        "util_rows": util_rows,
    }


def _group_api_removal(rows: list[dict], prefix: str) -> dict[str, dict]:
    by_key: dict[str, dict] = {}
    for r in rows:
        rid = str(r.get("return_id") or "").strip()
        if not rid:
            continue
        k = f"{prefix}:{rid}"
        rec = by_key.setdefault(k, {
            "key": k,
            "id": rid,
            "date": str(r.get("return_created_at") or "")[:10],
            "status": str(r.get("return_state") or ""),
            "warehouse": str(r.get("clearing_warehouse_name") or ""),
            "delivery_date": str(r.get("delivery_date") or "")[:10],
            "is_auto": bool(r.get("is_auto_return")),
            "items": {},
            "qty": 0,
            "boxes": set(),
            "sources": ["api"],
        })
        off = str(r.get("offer_id") or SKU_TO_OFFER.get(str(r.get("sku") or ""), str(r.get("sku") or "")))
        q = int(r.get("quantity_for_return") or 1)
        rec["items"][off] = rec["items"].get(off, 0) + q
        rec["qty"] += q
        if r.get("box_id"):
            rec["boxes"].add(str(r["box_id"]))
    for rec in by_key.values():
        rec["boxes_count"] = len(rec.pop("boxes"))
    return by_key


def _parse_iso_date(s: str | None) -> datetime.date | None:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(s or "").strip())
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _is_auto_attrs(obj: dict) -> bool:
    attrs = obj.get("attributes") or []
    return bool(
        obj.get("isAutoReturn")
        or obj.get("isAuto")
        or any(str(a) in ("Auto", "Automatic") for a in attrs)
    )


def _delivery_interval_date(obj: dict) -> str:
    di = obj.get("deliveryInterval") or {}
    val = di.get("start") or di.get("beginUtc") or di.get("end") or di.get("endUtc") or obj.get("deliveryDate") or ""
    return str(val)[:10]


def normalize_and_merge(
    lk_snap: dict | None,
    api_snap: dict | None,
    known_empty_util_sigs: list[dict] | None = None,
) -> dict[str, dict[str, dict]]:
    """Объединяет снимок ЛК (все 4 вкладки) и Seller API (перепроверка) без дублей."""
    tabs: dict[str, dict[str, dict]] = {
        "drafts": {},
        "stock": {},
        "supply": {},
        "utilization": {},
    }

    # Pre-index LK empty-posting utilization items (for fuzzy date+sku dedup vs API)
    lk_empty_util_refs: list[tuple[str, datetime.date, str]] = []
    for sig in known_empty_util_sigs or []:
        dt_s = _parse_iso_date(sig.get("date"))
        sku_s = str(sig.get("sku") or "")
        if dt_s and sku_s:
            lk_empty_util_refs.append((sku_s, dt_s, str(sig.get("key") or "")))

    # --- 1. ЛК Ozon (AF-BOT: все 4 вкладки) ---
    if lk_snap and lk_snap.get("ok"):
        # 1a. Черновики (BFF drafts + DOM rows)
        for d in lk_snap.get("drafts") or []:
            rid = str(
                d.get("draftStockReturnId")
                or d.get("whcStockReturnId")
                or d.get("returnId")
                or d.get("stockReturnId")
                or d.get("draftId")
                or d.get("id")
                or ""
            ).strip()
            if not rid:
                continue
            k = f"draft:{rid}"
            wh = (d.get("warehouse") or {}).get("name") or d.get("warehouseName") or ""
            st_raw = str(d.get("state") or "")
            sh_raw = str(d.get("shipmentType") or "")
            tabs["drafts"][k] = {
                "key": k,
                "id": rid,
                "date": str(d.get("createdAt") or d.get("documentDate") or "")[:10],
                "status": STATE_RU.get(st_raw, st_raw or "Черновик"),
                "shipment": SHIPMENT_RU.get(sh_raw, sh_raw),
                "warehouse": str(wh),
                "delivery_date": _delivery_interval_date(d),
                "is_auto": _is_auto_attrs(d),
                "items": {},
                "qty": int(d.get("totalItemQuantity") or d.get("totalItemCount") or d.get("totalItemsCount") or 0),
                "boxes_count": int(d.get("boxCount") or d.get("boxesCount") or 0),
                "sources": ["lk"],
            }
        for row_txt in lk_snap.get("drafts_dom_rows") or []:
            clean = re.sub(r"\s+", " ", str(row_txt or "")).strip()
            if not clean:
                continue
            m_id = re.search(r"\b(\d{5,})\b", clean)
            rid = m_id.group(1) if m_id else f"dom-{hashlib.sha1(clean.encode('utf-8')).hexdigest()[:10]}"
            k = f"draft:{rid}"
            if k not in tabs["drafts"]:
                tabs["drafts"][k] = {
                    "key": k,
                    "id": rid,
                    "date": "",
                    "status": "Черновик",
                    "warehouse": "",
                    "raw": clean[:220],
                    "sources": ["lk"],
                }

        # 1b. Вывоз со склада (BFF stockReturns)
        for s in lk_snap.get("stock_returns") or []:
            rid = str(
                s.get("whcStockReturnId")
                or s.get("returnId")
                or s.get("stockReturnId")
                or s.get("id")
                or ""
            ).strip()
            if not rid:
                continue
            k = f"stock:{rid}"
            wh = (s.get("warehouse") or {}).get("name") or s.get("clearingWarehouseName") or ""
            st_raw = str(s.get("state") or "")
            sh_raw = str(s.get("shipmentType") or "")
            tabs["stock"][k] = {
                "key": k,
                "id": rid,
                "date": str(s.get("createdAt") or s.get("documentDate") or "")[:10],
                "status": STATE_RU.get(st_raw, st_raw),
                "shipment": SHIPMENT_RU.get(sh_raw, sh_raw),
                "warehouse": str(wh),
                "delivery_date": _delivery_interval_date(s),
                "is_auto": _is_auto_attrs(s),
                "items": {},
                "qty": int(s.get("totalItemQuantity") or s.get("totalItemCount") or s.get("totalItemsCount") or 0),
                "boxes_count": int(s.get("boxCount") or s.get("boxesCount") or 0),
                "sources": ["lk"],
            }

        # 1c. Вывоз с поставки (BFF supplyReturns)
        for sp in lk_snap.get("supply_returns") or []:
            rid = str(
                sp.get("whcSupplyReturnId")
                or sp.get("supplyReturnId")
                or sp.get("id")
                or ""
            ).strip()
            if not rid:
                continue
            k = f"supply:{rid}"
            wh = (sp.get("warehouse") or {}).get("name") or ""
            st_raw = str(sp.get("state") or "")
            sh_raw = str(sp.get("shipmentType") or "")
            tabs["supply"][k] = {
                "key": k,
                "id": rid,
                "date": str(sp.get("documentDate") or sp.get("createdAt") or "")[:10],
                "status": STATE_RU.get(st_raw, st_raw),
                "shipment": SHIPMENT_RU.get(sh_raw, sh_raw),
                "warehouse": str(wh),
                "delivery_date": _delivery_interval_date(sp),
                "is_auto": _is_auto_attrs(sp),
                "items": {},
                "qty": int(sp.get("totalItemCount") or sp.get("totalItemQuantity") or sp.get("totalItemsCount") or 0),
                "boxes_count": int(sp.get("boxCount") or sp.get("boxesCount") or sp.get("totalBoxesCount") or 0),
                "sources": ["lk"],
            }

        # 1d. Утилизация (BFF utilization instances — Utilizing + Utilized)
        for inst in lk_snap.get("utilization") or []:
            posting = str(inst.get("postingNumber") or "").strip()
            inst_id = str(inst.get("instanceId") or "").strip()
            k = f"util:{posting}" if posting else f"util:inst:{inst_id}"
            sku = str(inst.get("sku") or "")
            offer = str(inst.get("contractorItemCode") or SKU_TO_OFFER.get(sku, f"SKU {sku}"))
            wh = (inst.get("warehouse") or {}).get("name") or ""
            st_raw = str(inst.get("state") or "")
            rs_raw = str(inst.get("utilizationReason") or "")
            price = (inst.get("mpsp") or {}).get("amount")
            dt_str = str(inst.get("sentToUtilization") or "")[:10]
            tabs["utilization"][k] = {
                "key": k,
                "id": posting or inst_id,
                "instance_id": inst_id,
                "date": dt_str,
                "offer_id": offer,
                "sku": sku,
                "qty": 1,
                "warehouse": str(wh),
                "reason": REASON_RU.get(rs_raw, rs_raw or "Утилизация"),
                "status": STATE_RU.get(st_raw, st_raw),
                "price": price,
                "sources": ["lk"],
                "_empty_posting": not bool(posting),
            }
            if not posting and sku:
                dt_obj = _parse_iso_date(dt_str)
                if dt_obj:
                    lk_empty_util_refs.append((sku, dt_obj, k))

    # --- 2. Seller API (перепроверка и обогащение артикулами) ---
    if api_snap and api_snap.get("ok"):
        for tab_name, rows_key, prefix in (
            ("stock", "stock_rows", "stock"),
            ("supply", "supply_rows", "supply"),
        ):
            api_grouped = _group_api_removal(api_snap.get(rows_key) or [], prefix)
            for k, arec in api_grouped.items():
                if k in tabs[tab_name]:
                    rec = tabs[tab_name][k]
                    if "api" not in rec["sources"]:
                        rec["sources"].append("api")
                    if arec.get("items"):
                        rec["items"] = arec["items"]
                    if arec.get("qty") and not rec.get("qty"):
                        rec["qty"] = arec["qty"]
                    if arec.get("boxes_count") and not rec.get("boxes_count"):
                        rec["boxes_count"] = arec["boxes_count"]
                    if arec.get("warehouse") and not rec.get("warehouse"):
                        rec["warehouse"] = arec["warehouse"]
                    if arec.get("delivery_date") and not rec.get("delivery_date"):
                        rec["delivery_date"] = arec["delivery_date"]
                    if arec.get("status") and not rec.get("status"):
                        rec["status"] = arec["status"]
                    if arec.get("is_auto"):
                        rec["is_auto"] = True
                else:
                    tabs[tab_name][k] = arec

        for u in api_snap.get("util_rows") or []:
            posting = str(u.get("posting_number") or "").strip()
            sku = str(u.get("sku") or "")
            dt = str(u.get("date") or "")[:10]
            sup = str(u.get("supply_id") or "")
            if posting:
                k = f"util:{posting}"
                if k in tabs["utilization"]:
                    if "api" not in tabs["utilization"][k]["sources"]:
                        tabs["utilization"][k]["sources"].append("api")
                    continue
            else:
                # Deduplicate API empty-posting disposal against LK instance with same SKU within [-10d, +2d]
                api_dt = _parse_iso_date(dt)
                matched_lk_key = None
                if api_dt and sku:
                    for ref_sku, ref_dt, ref_key in lk_empty_util_refs:
                        delta = (api_dt - ref_dt).days
                        if ref_sku == sku and -2 <= delta <= 10:
                            matched_lk_key = ref_key
                            break
                if matched_lk_key:
                    if matched_lk_key in tabs["utilization"] and "api" not in tabs["utilization"][matched_lk_key]["sources"]:
                        tabs["utilization"][matched_lk_key]["sources"].append("api")
                    continue
                k = f"util:api:{dt}:{sku}:{sup}"
            tabs["utilization"][k] = {
                "key": k,
                "id": posting or sup or sku,
                "date": dt,
                "offer_id": SKU_TO_OFFER.get(sku, f"SKU {sku}" if sku else ""),
                "sku": sku,
                "qty": int(u.get("quantity") or 1),
                "warehouse": "",
                "reason": REASON_RU.get(str(u.get("dispose_reason") or ""), str(u.get("dispose_reason") or "")),
                "status": "Утилизировано",
                "price": None,
                "sources": ["api"],
            }

    return tabs


def diff_new(current_tabs: dict[str, dict[str, dict]], known_keys: set[str]) -> dict[str, list[dict]]:
    new_by_tab: dict[str, list[dict]] = {}
    for tab in ("drafts", "stock", "supply", "utilization"):
        found = [rec for k, rec in current_tabs[tab].items() if k not in known_keys]
        found.sort(key=lambda x: (str(x.get("date") or ""), str(x.get("id") or "")), reverse=True)
        if found:
            new_by_tab[tab] = found
    return new_by_tab


def format_alert(
    new_by_tab: dict[str, list[dict]],
    lk_meta: dict,
    api_ok: bool,
    draft_header: str = "",
) -> str:
    if not new_by_tab:
        return ""

    parts: list[str] = []
    if draft_header:
        parts.append(draft_header)
    parts.append("<b>Ozon · Новые заявки на вывоз и утилизацию</b>")
    parts.append(f'@GiuliaK, появились новые заявки в разделе <a href="{RETURNS_URL}">Заявки на вывоз и утилизацию</a>:')

    def render_removal(rec: dict) -> str:
        rid = html.escape(str(rec.get("id") or ""))
        dt = fmt_date_short(rec.get("date"))
        items_s = fmt_items_summary(rec.get("items") or {})
        boxes = rec.get("boxes_count") or 0
        qty = rec.get("qty") or 0
        vol_parts = []
        if items_s:
            vol_parts.append(html.escape(items_s))
        elif qty:
            vol_parts.append(f"{qty} шт.")
        if boxes:
            vol_parts.append(f"{boxes} кор.")
        vol = " · ".join(vol_parts)
        wh = html.escape(str(rec.get("warehouse") or ""))
        sh = html.escape(str(rec.get("shipment") or ""))
        st = html.escape(str(rec.get("status") or ""))
        auto = " (авто)" if rec.get("is_auto") else ""
        dlv = f" · до {fmt_date_short(rec.get('delivery_date'))}" if rec.get("delivery_date") else ""
        chunks = [f"<b>№{rid}</b>"]
        if dt:
            chunks.append(dt)
        if sh:
            chunks.append(sh)
        if vol:
            chunks.append(vol)
        if wh:
            chunks.append(wh)
        if st:
            chunks.append(f"{st}{auto}")
        return "• " + " · ".join(chunks) + dlv

    if new_by_tab.get("drafts"):
        rows = new_by_tab["drafts"]
        parts.append(f"\n<b>Черновики ({len(rows)}):</b>")
        for r in rows[:15]:
            if r.get("raw"):
                parts.append("• " + html.escape(r["raw"]))
            else:
                parts.append(render_removal(r))
        if len(rows) > 15:
            parts.append(f"• … и ещё {len(rows) - 15}")

    if new_by_tab.get("stock"):
        rows = new_by_tab["stock"]
        parts.append(f"\n<b>Вывоз со склада ({len(rows)}):</b>")
        for r in rows[:15]:
            parts.append(render_removal(r))
        if len(rows) > 15:
            parts.append(f"• … и ещё {len(rows) - 15}")

    if new_by_tab.get("supply"):
        rows = new_by_tab["supply"]
        parts.append(f"\n<b>Вывоз с поставки ({len(rows)}):</b>")
        for r in rows[:15]:
            parts.append(render_removal(r))
        if len(rows) > 15:
            parts.append(f"• … и ещё {len(rows) - 15}")

    if new_by_tab.get("utilization"):
        rows = new_by_tab["utilization"]
        parts.append(f"\n<b>Утилизация ({len(rows)}):</b>")
        for r in rows[:15]:
            off = html.escape(str(r.get("offer_id") or r.get("sku") or "Товар"))
            rid = html.escape(str(r.get("id") or ""))
            dt = fmt_date_short(r.get("date"))
            wh = html.escape(str(r.get("warehouse") or ""))
            rs = html.escape(str(r.get("reason") or ""))
            st = html.escape(str(r.get("status") or ""))
            pr = f" · {r['price']} ₽" if r.get("price") is not None else ""
            chunks = [f"<b>{off}</b>", rid]
            if dt:
                chunks.append(dt)
            if wh:
                chunks.append(wh)
            if rs:
                chunks.append(rs)
            if st:
                chunks.append(st)
            parts.append("• " + " · ".join(chunks) + pr)
        if len(rows) > 15:
            parts.append(f"• … и ещё {len(rows) - 15}")

    # Footer with cross-check verification stamp
    lk_str = f"ЛК Ozon ({lk_meta['stamp']})" if lk_meta.get("fresh") else "ЛК Ozon (нет свежего снимка — проверь вход на AF-BOT)"
    api_str = "Seller API (перепроверка ОК)" if api_ok else "Seller API (ошибка)"
    footer = f"\n\n<i>Сверка: {lk_str} + {api_str}</i>"
    body = "\n".join(parts)
    if len(body) + len(footer) > 3950:
        cut_lines = []
        total = 0
        max_body = 3900 - len(footer)
        for ln in body.splitlines():
            if total + len(ln) + 1 > max_body:
                cut_lines.append("• … список сокращён по лимиту Telegram, все заявки в ЛК по ссылке выше")
                break
            cut_lines.append(ln)
            total += len(ln) + 1
        body = "\n".join(cut_lines)
    return body + footer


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


def is_silent_msk(now_msk: datetime.datetime) -> bool:
    # Будни 09:00–19:59 со звуком, ночи и выходные без звука
    if now_msk.weekday() >= 5:
        return True
    return not (9 <= now_msk.hour < 20)


def load_lk_snapshot(path: Path, now_msk: datetime.datetime) -> tuple[dict | None, dict]:
    if not path.exists():
        return None, {"fresh": False, "reason": "missing", "stamp": ""}
    try:
        snap = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return None, {"fresh": False, "reason": f"corrupt:{e}", "stamp": ""}
    ts_str = snap.get("finished_at") or snap.get("collected_at") or ""
    age_h = 999.0
    stamp = ""
    try:
        dt = datetime.datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=MSK)
        age_h = (now_msk - dt.astimezone(MSK)).total_seconds() / 3600.0
        stamp = dt.astimezone(MSK).strftime("%d.%m %H:%M")
    except Exception:
        pass
    fresh = bool(snap.get("ok") and snap.get("login_ok") and age_h <= 20.0)
    return snap, {"fresh": fresh, "age_h": round(age_h, 2), "stamp": stamp, "error": snap.get("error")}


def load_config() -> dict:
    cfg_path = ROOT / "config.json"
    if cfg_path.exists():
        return json.loads(cfg_path.read_text(encoding="utf-8"))
    # Fallback for local Mac testing via env vars
    return {
        "OZON_CLIENT_ID": os.environ.get("OZON_CLIENT_ID", ""),
        "OZON_API_KEY": os.environ.get("OZON_API_KEY", ""),
        "TELEGRAM_BOT_TOKEN": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "TELEGRAM_CHAT_ID": os.environ.get("TELEGRAM_CHAT_ID", ""),
    }


def run() -> dict:
    now_msk = datetime.datetime.now(MSK)
    dry = os.environ.get("DRY") == "1"
    seed = os.environ.get("SEED") == "1"
    draft_dm = os.environ.get("DRAFT_DM") == "1"

    cfg = load_config()
    cid = str(cfg.get("OZON_CLIENT_ID") or "").strip()
    key = str(cfg.get("OZON_API_KEY") or "").strip()

    lk_snap, lk_meta = load_lk_snapshot(AFBOT_SNAP_PATH, now_msk)
    api_snap = None
    api_err = None
    if cid and key:
        try:
            api_snap = fetch_seller_api(cid, key)
        except Exception as e:
            api_err = f"{type(e).__name__}: {e}"
            log(f"Seller API err: {api_err}")

    if not (lk_meta.get("fresh") or (api_snap and api_snap.get("ok"))):
        raise RuntimeError(f"Both LK snapshot ({lk_meta}) and Seller API ({api_err}) unavailable")

    state = json.loads(STATE_PATH.read_text(encoding="utf-8")) if STATE_PATH.exists() else {}
    known_keys = set(state.get("known_keys") or [])
    known_empty_sigs = list(state.get("known_empty_util_sigs") or [])

    merged = normalize_and_merge(
        lk_snap if lk_meta.get("fresh") else None,
        api_snap,
        known_empty_util_sigs=known_empty_sigs,
    )
    counts = {t: len(merged[t]) for t in ("drafts", "stock", "supply", "utilization")}
    all_keys = sorted(k for t in merged.values() for k in t.keys())

    # Collect empty-posting LK utilization signatures to prevent delayed API duplicates
    sig_map = {(s.get("key"), s.get("sku"), s.get("date")): s for s in known_empty_sigs if isinstance(s, dict)}
    for rec in merged["utilization"].values():
        if rec.get("_empty_posting") and rec.get("sku") and rec.get("date"):
            tup = (rec["key"], str(rec["sku"]), str(rec["date"]))
            sig_map[tup] = {"key": rec["key"], "sku": str(rec["sku"]), "date": str(rec["date"])}
    updated_empty_sigs = list(sig_map.values())[-500:]

    if seed or (not state.get("seeded_at") and os.environ.get("INITIAL_ACTIVE_ALERT") != "1"):
        new_state = {
            "seeded_at": now_msk.isoformat(timespec="seconds"),
            "updated_at": now_msk.isoformat(timespec="seconds"),
            "counts": counts,
            "known_keys": all_keys,
            "known_empty_util_sigs": updated_empty_sigs,
        }
        if not dry:
            atomic_json(STATE_PATH, new_state)
        return {
            "ok": True,
            "action": "seeded_baseline",
            "dry": dry,
            "counts": counts,
            "known_total": len(all_keys),
            "lk_meta": lk_meta,
            "api_ok": bool(api_snap and api_snap.get("ok")),
            "checked_at": now_msk.isoformat(timespec="seconds"),
        }

    if draft_dm:
        # Build realistic preview using the newest real records from current baseline
        sample: dict[str, list[dict]] = {}
        for t, limit_n in (("drafts", 2), ("stock", 1), ("supply", 2), ("utilization", 2)):
            rows = sorted(merged[t].values(), key=lambda x: (str(x.get("date") or ""), str(x.get("id") or "")), reverse=True)
            if rows:
                sample[t] = rows[:limit_n]
        header = (
            "<b>[ЧЕРНОВИК НА СОГЛАСОВАНИЕ — в канал ещё не отправлялось]</b>\n"
            f"Стартовая база зафиксирована ({now_msk.strftime('%d.%m %H:%M')}): "
            f"Черновики — {counts['drafts']}, Вывоз со склада — {counts['stock']}, "
            f"Вывоз с поставки — {counts['supply']}, Утилизация — {counts['utilization']}.\n"
            "Ниже пример, как будет выглядеть утренний алерт по будням в 10:20 МСК на реальных последних заявках:\n"
            "——————————————\n"
        )
        text = format_alert(sample, lk_meta, bool(api_snap and api_snap.get("ok")), draft_header=header)
        tg_tok = str(cfg.get("TELEGRAM_BOT_TOKEN") or "").strip()
        owner_dm = str(OWNER_DM_CHAT_ID or cfg.get("OWNER_DM_CHAT_ID") or "").strip()
        if dry:
            return {"ok": True, "action": "draft_preview", "preview": text, "counts": counts}
        if not owner_dm:
            raise RuntimeError("Missing OWNER_DM_CHAT_ID")
        receipt = send_telegram(tg_tok, owner_dm, text, is_silent_msk(now_msk))
        return {"ok": True, "action": "draft_dm_sent", "telegram": receipt, "counts": counts, "preview": text}

    if os.environ.get("INITIAL_ACTIVE_ALERT") == "1":
        # One-time starting snapshot of CURRENT active requests to channel + seed full baseline
        inactive_words = ("завершен", "отменен", "закрыта", "отклонено", "completed", "cancelled", "closed")
        active_by_tab: dict[str, list[dict]] = {}
        for t in ("drafts", "stock", "supply"):
            act = [
                r for r in merged[t].values()
                if not any(w in str(r.get("status") or "").lower() for w in inactive_words)
            ]
            act.sort(key=lambda x: (str(x.get("date") or ""), str(x.get("id") or "")), reverse=True)
            if act:
                active_by_tab[t] = act
        # For utilization: show currently "Утилизируется" + recent "Утилизировано" (last 10 days)
        cutoff_u = (now_msk.date() - datetime.timedelta(days=10)).isoformat()
        act_u = [
            r for r in merged["utilization"].values()
            if str(r.get("status") or "") == "Утилизируется" or str(r.get("date") or "") >= cutoff_u
        ]
        act_u.sort(key=lambda x: (str(x.get("status") or "") == "Утилизируется", str(x.get("date") or ""), str(x.get("id") or "")), reverse=True)
        if act_u:
            active_by_tab["utilization"] = act_u

        raw_body = format_alert(active_by_tab, lk_meta, bool(api_snap and api_snap.get("ok")))
        # Replace default "новые заявки" header with Nikol's approved starting-slice header
        text = raw_body.replace(
            "<b>Ozon · Новые заявки на вывоз и утилизацию</b>\n"
            f'@GiuliaK, появились новые заявки в разделе <a href="{RETURNS_URL}">Заявки на вывоз и утилизацию</a>:',
            "<b>Ozon · Текущие заявки на вывоз и утилизацию (стартовый срез)</b>\n"
            f'@GiuliaK, запускаем автоконтроль всех 4 разделов (<a href="{RETURNS_URL}">Черновики, Вывоз со склада — ПВЗ / курьер / самовывоз, Вывоз с поставки, Утилизация</a>).\n'
            "Ниже — <b>текущие</b> активные заявки на сейчас, а дальше по будням в 10:20 будут приходить только свежие новые:",
            1,
        )
        tg_tok = str(cfg.get("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = str(os.environ.get("OZ_RETURNS_CHAT_ID") or cfg.get("TELEGRAM_CHAT_ID") or "").strip()
        if dry:
            return {"ok": True, "action": "initial_active_preview", "counts": counts, "active_counts": {k: len(v) for k, v in active_by_tab.items()}, "preview": text}
        if not tg_tok or not chat_id:
            raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")
        receipt = send_telegram(tg_tok, chat_id, text, is_silent_msk(now_msk))
        new_state = {
            "seeded_at": now_msk.isoformat(timespec="seconds"),
            "updated_at": now_msk.isoformat(timespec="seconds"),
            "counts": counts,
            "known_keys": all_keys,
            "known_empty_util_sigs": updated_empty_sigs,
            "initial_alert_message_id": receipt["message_id"],
            "last_sent_at": now_msk.isoformat(timespec="seconds"),
            "last_message_id": receipt["message_id"],
        }
        atomic_json(STATE_PATH, new_state)
        return {
            "ok": True,
            "action": "initial_active_sent_and_seeded",
            "counts": counts,
            "active_counts": {k: len(v) for k, v in active_by_tab.items()},
            "known_total": len(all_keys),
            "lk_meta": lk_meta,
            "api_ok": bool(api_snap and api_snap.get("ok")),
            "telegram": receipt,
            "preview": text,
            "checked_at": now_msk.isoformat(timespec="seconds"),
        }

    new_by_tab = diff_new(merged, known_keys)
    new_total = sum(len(v) for v in new_by_tab.values())
    text = format_alert(new_by_tab, lk_meta, bool(api_snap and api_snap.get("ok")))
    tg_tok = str(cfg.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = str(os.environ.get("OZ_RETURNS_CHAT_ID") or cfg.get("TELEGRAM_CHAT_ID") or "").strip()
    owner_dm = str(OWNER_DM_CHAT_ID or cfg.get("OWNER_DM_CHAT_ID") or "").strip()

    dm_warn_receipt = None
    if not lk_meta.get("fresh") and not dry and tg_tok and owner_dm:
        warn_day = now_msk.date().isoformat()
        if state.get("last_lk_warn_date") != warn_day:
            warn_txt = (
                "<b>Ozon · Вывоз и утилизация: нет свежего снимка ЛК с AF-BOT</b>\n"
                f"Статус снимка: {html.escape(str(lk_meta))}.\n"
                "Вкладки «Вывоз со склада», «Вывоз с поставки» и завершённые списания перепроверены по Seller API, "
                "но «Черновики» и свежие «Утилизируется» требуют живой сессии ozseller на AF-BOT."
            )
            try:
                dm_warn_receipt = send_telegram(tg_tok, owner_dm, warn_txt, is_silent_msk(now_msk))
                state["last_lk_warn_date"] = warn_day
                atomic_json(STATE_PATH, state)
            except Exception as e:
                log(f"DM warn failed: {e}")

    if not text:
        return {
            "ok": True,
            "action": "no_new",
            "dry": dry,
            "counts": counts,
            "lk_meta": lk_meta,
            "api_ok": bool(api_snap and api_snap.get("ok")),
            "dm_warn": dm_warn_receipt,
            "checked_at": now_msk.isoformat(timespec="seconds"),
        }

    if dry:
        return {
            "ok": True,
            "action": "dry_new_preview",
            "new_total": new_total,
            "counts": counts,
            "lk_meta": lk_meta,
            "preview": text,
            "checked_at": now_msk.isoformat(timespec="seconds"),
        }

    if not tg_tok or not chat_id:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID")

    receipt = send_telegram(tg_tok, chat_id, text, is_silent_msk(now_msk))
    state["known_keys"] = sorted(known_keys | set(all_keys))
    state["known_empty_util_sigs"] = updated_empty_sigs
    state["counts"] = counts
    state["updated_at"] = now_msk.isoformat(timespec="seconds")
    state["last_sent_at"] = now_msk.isoformat(timespec="seconds")
    state["last_message_id"] = receipt["message_id"]
    atomic_json(STATE_PATH, state)

    return {
        "ok": True,
        "action": "alert_sent",
        "new_total": new_total,
        "counts": counts,
        "lk_meta": lk_meta,
        "api_ok": bool(api_snap and api_snap.get("ok")),
        "telegram": receipt,
        "dm_warn": dm_warn_receipt,
        "checked_at": now_msk.isoformat(timespec="seconds"),
    }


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
            if os.environ.get("OZ_RETURNS_NO_LAST") != "1":
                atomic_json(LAST_JSON, res)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        except Exception as exc:
            err = f"{type(exc).__name__}: {str(exc)[:300]}"
            log("ERROR: " + err)
            log(traceback.format_exc()[-800:])
            res = {"ok": False, "error": err, "checked_at": datetime.datetime.now(MSK).isoformat(timespec="seconds")}
            if os.environ.get("OZ_RETURNS_NO_LAST") != "1":
                atomic_json(LAST_JSON, res)
            print(json.dumps(res, ensure_ascii=False))
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
