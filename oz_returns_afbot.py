# -*- coding: utf-8 -*-
"""AF-BOT collector for Ozon Seller LK: Заявки на вывоз и утилизацию (all 4 tabs).
Uses logged-in Chrome profile %USERPROFILE%\\asfarm\\ozseller + in-page BFF JSON APIs
+ DOM check for StockDraft («Черновики»). Read-only; never kills chrome.exe or python.exe.
"""
import ctypes
import ctypes.wintypes as wt
import glob
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
ASFARM = os.path.join(HOME, "asfarm")
PROF = os.path.join(ASFARM, "ozseller")
OUT_JSON = os.path.join(ASFARM, "oz_returns_latest.json")
OUT_LOG = os.path.join(ASFARM, "oz_returns_latest.log")
CTX = ssl._create_unverified_context()

ENV = {}
try:
    for ln in open(os.path.join(ASFARM, "oz_pos.env"), encoding="utf-8-sig"):
        if "=" in ln and not ln.strip().startswith("#"):
            k, v = ln.strip().split("=", 1)
            ENV[k.strip()] = v.strip()
except Exception:
    pass

VPS_UPLOAD_URL = ENV.get("OZ_RETURNS_VPS_URL") or (
    ENV["VPS_URL"].replace("/update", "/oz-returns-update") if ENV.get("VPS_URL") else ""
)
VPS_KEY = ENV.get("VPS_KEY", "")
COMPANY_ID = ENV.get("OZON_COMPANY_ID", "189077")

def msk_now():
    return datetime.now(timezone(timedelta(hours=3))).isoformat(timespec="seconds")

_LOGS = []
def log(*a):
    line = f"[{msk_now()}] " + " ".join(str(x) for x in a)
    _LOGS.append(line)
    try:
        with open(OUT_LOG, "w", encoding="utf-8") as f:
            f.write("\n".join(_LOGS) + "\n")
    except Exception:
        pass

def acquire_instance(name=r"Local\ASFarm_Ozon_Returns_189077"):
    global _INSTANCE_LOCK
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    kernel.CreateMutexW.restype = wt.HANDLE
    kernel.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    handle = kernel.CreateMutexW(None, False, name)
    if not handle:
        return True
    if kernel.WaitForSingleObject(handle, 0) not in (0, 128):
        kernel.CloseHandle(handle)
        return False
    _INSTANCE_LOCK = handle
    return True

def cleanup_ozseller_orphans():
    """Stop ONLY Chrome processes explicitly tied to our own asfarm\\ozseller profile."""
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"name='chrome.exe'\" | "
             "Where-Object { $_.CommandLine -like '*asfarm\\ozseller*' } | "
             "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
            timeout=15, capture_output=True,
        )
        time.sleep(1.5)
    except Exception:
        pass


def watchdog(sec=180):
    def _k():
        log("WATCHDOG_KILL")
        cleanup_ozseller_orphans()
        os._exit(2)
    t = threading.Timer(sec, _k)
    t.daemon = True
    t.start()

def make_driver():
    cleanup_ozseller_orphans()
    for f in glob.glob(os.path.join(PROF, "Singleton*")):
        try:
            os.remove(f)
        except Exception:
            pass
    pref = os.path.join(PROF, "Default", "Preferences")
    try:
        if os.path.exists(pref) and os.path.getsize(pref) > 50 * 1024 * 1024:
            os.remove(pref)
    except Exception:
        pass
    import undetected_chromedriver as uc
    def opts():
        o = uc.ChromeOptions()
        o.add_argument("--user-data-dir=" + PROF)
        o.add_argument("--no-first-run")
        o.add_argument("--no-default-browser-check")
        o.add_argument("--start-maximized")
        return o
    try:
        d = uc.Chrome(options=opts())
    except Exception:
        import winreg
        v = None
        for hk in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                v = winreg.QueryValueEx(winreg.OpenKey(hk, r"Software\Google\Chrome\BLBeacon"), "version")[0]
                break
            except Exception:
                pass
        d = uc.Chrome(options=opts(), version_main=int(v.split(".")[0]) if v else None)
    try:
        d.command_executor.set_timeout(70)
    except Exception:
        pass
    d.set_page_load_timeout(60)
    d.set_script_timeout(45)
    return d

def ensure_login(drv):
    from selenium.webdriver.common.by import By
    for attempt in range(4):
        cur = ""
        body = ""
        try:
            cur = drv.current_url or ""
            body = (drv.find_element(By.TAG_NAME, "body").text or "")[:2000]
        except Exception:
            pass
        log(f"login check #{attempt+1}: url={cur[:90]}")
        if ("signin" in cur) or ("registration" in cur) or ("Вход и регистрация" in body) or ("Выберите компанию" in body):
            clicked = False
            for label in ("АС-ФАРМ", "Далее", "Войти"):
                if label == "АС-ФАРМ" and "АС-ФАРМ" not in body:
                    continue
                for xp in (
                    f"//button[contains(normalize-space(.),'{label}')]",
                    f"//*[@role='button'][contains(.,'{label}')]",
                    f"//*[normalize-space(.)='{label}']",
                ):
                    try:
                        for el in drv.find_elements(By.XPATH, xp):
                            if el.is_displayed():
                                drv.execute_script("arguments[0].click()", el)
                                log(f"clicked {label}")
                                clicked = True
                                time.sleep(2)
                                break
                    except Exception:
                        pass
                    if clicked:
                        break
            time.sleep(10)
        else:
            return True
    return False

JS_FETCH = r"""
const cb = arguments[arguments.length - 1];
const url = arguments[0], method = arguments[1], body = arguments[2];
const hdrs = {
  "Content-Type": "application/json",
  "x-o3-app-name": "seller-ui",
  "x-o3-company-id": "189077",
  "x-o3-language": "ru"
};
const ctl = new AbortController();
const tm = setTimeout(() => ctl.abort(), 15000);
const opts = {method: method, headers: hdrs, credentials: "include", signal: ctl.signal};
if (method !== "GET" && body !== null && body !== undefined) {
  opts.body = JSON.stringify(body);
}
fetch(url, opts)
  .then(async r => {
    clearTimeout(tm);
    const txt = await r.text();
    let j = null;
    try { j = JSON.parse(txt); } catch (e) {}
    cb({ok: r.ok, status: r.status, json: j, text: j ? "" : txt.slice(0, 500)});
  })
  .catch(e => {
    clearTimeout(tm);
    cb({ok: false, status: 0, err: String(e)});
  });
"""

def bff(drv, url, method="PUT", body=None):
    return drv.execute_async_script(JS_FETCH, url, method, body) or {"ok": False, "status": 0}

def main():
    if not acquire_instance():
        log("DUPLICATE_SKIP")
        return
    watchdog(180)
    out = {
        "ok": False,
        "collected_at": msk_now(),
        "source": "af-bot:ozseller",
        "login_ok": False,
        "banners": {},
        "drafts": [],
        "drafts_dom_rows": [],
        "drafts_empty_text": False,
        "stock_returns": [],
        "supply_returns": [],
        "utilization": [],
        "api_status": {},
    }
    drv = None
    try:
        drv = make_driver()
        log("Chrome started")
        try:
            drv.get("https://seller.ozon.ru/app/fbo-operations/returns?tab=StockDraft")
        except Exception as e:
            log("get err:", e)
        time.sleep(10)
        if not ensure_login(drv):
            out["error"] = "OZON_LOGIN_REQUIRED"
            log("LOGIN_REQUIRED")
            return
        if "fbo-operations/returns" not in (drv.current_url or ""):
            try:
                drv.get("https://seller.ozon.ru/app/fbo-operations/returns?tab=StockDraft")
            except Exception:
                pass
            time.sleep(8)
        out["login_ok"] = True
        out["final_url"] = drv.current_url

        # 1. Read StockDraft DOM (for Tab 1 «Черновики»)
        dom_info = drv.execute_script(r"""
            const txt = (document.body && document.body.innerText || '').replace(/\u00a0/g, ' ');
            const rows = [];
            document.querySelectorAll('table tbody tr, [role="row"]').forEach(tr => {
                const t = (tr.innerText || '').replace(/\u00a0/g, ' ').trim();
                if (t && !t.includes('Номер черновика')) rows.push(t.slice(0, 600));
            });
            return {empty: txt.includes('Пока нет черновиков'), rows: rows};
        """) or {}
        out["drafts_empty_text"] = bool(dom_info.get("empty"))
        out["drafts_dom_rows"] = dom_info.get("rows") or []

        # 2. Banners (boxes available for return + defect stock on warehouse)
        b1 = bff(drv, "/api/returns-bff/companies/current/return-boxes/available-for-return", "GET", None)
        b2 = bff(drv, "/api/som-stocks-bff/DefectStock/GetDefectStockBanner", "POST", {})
        out["banners"] = {
            "available_boxes": (b1.get("json") or {}).get("totalBoxesCount", 0) if b1.get("ok") else None,
            "defect_qty": (b2.get("json") or {}).get("quantity", 0) if b2.get("ok") else None,
            "defect_vol": (b2.get("json") or {}).get("volume", 0) if b2.get("ok") else None,
        }
        out["api_status"]["banners"] = [b1.get("status"), b2.get("status")]

        # 3. Tab 1 (Drafts via stock-returns editable states + draft endpoint probe)
        dr = bff(drv, "/api/returns-bff/v2/contractors/current/stock-returns", "PUT", {
            "pageNumber": 1,
            "pageSize": 50,
            "stockReturnStateFilter": ["DeliveryPointDraftEditable", "OzonDeliveryDraftEditable"],
        })
        out["api_status"]["drafts_bff"] = dr.get("status")
        if dr.get("ok") and isinstance(dr.get("json"), dict):
            out["drafts"] = dr["json"].get("stockReturns") or []

        # 4. Tab 2 (Вывоз со склада — active + all states)
        sr_all = bff(drv, "/api/returns-bff/v2/contractors/current/stock-returns", "PUT", {
            "pageNumber": 1,
            "pageSize": 50,
            "stockReturnStateFilter": [],
        })
        out["api_status"]["stock_all"] = sr_all.get("status")
        stock_list = []
        if sr_all.get("ok") and isinstance(sr_all.get("json"), dict):
            stock_list = sr_all["json"].get("stockReturns") or []
            out["stock_total_count"] = sr_all["json"].get("totalCount")
        if not stock_list:
            # Fallback: explicit active states
            sr_act = bff(drv, "/api/returns-bff/v2/contractors/current/stock-returns", "PUT", {
                "pageNumber": 1,
                "pageSize": 50,
                "stockReturnStateFilter": [
                    "DeliveryPointReturnNew", "DeliveryPointReturnFormed", "DeliveryPointReturnPrepareToShipping",
                    "DeliveryPointReturnPartiallyArrivedToDeliveryPoint", "DeliveryPointReturnArrivedToDeliveryPoint",
                    "OzonDeliveryNew", "OzonDeliveryPrepareToShipping",
                ],
            })
            out["api_status"]["stock_act"] = sr_act.get("status")
            if sr_act.get("ok") and isinstance(sr_act.get("json"), dict):
                stock_list = sr_act["json"].get("stockReturns") or []
        out["stock_returns"] = stock_list

        # 5. Tab 3 (Вывоз с поставки — active + all states)
        sup_all = bff(drv, "/api/supplier-returns-supply/v3/companies/current/supply-returns", "PUT", {
            "pageNumber": 1,
            "pageSize": 50,
            "supplyReturnStateFilter": [],
        })
        out["api_status"]["supply_all"] = sup_all.get("status")
        sup_list = []
        if sup_all.get("ok") and isinstance(sup_all.get("json"), dict):
            sup_list = sup_all["json"].get("supplyReturns") or []
            out["supply_total_count"] = sup_all["json"].get("totalCount")
        if not sup_list:
            sup_act = bff(drv, "/api/supplier-returns-supply/v3/companies/current/supply-returns", "PUT", {
                "pageNumber": 1,
                "pageSize": 50,
                "supplyReturnStateFilter": [
                    "OzonDeliveryNew", "OzonDeliveryPrepareToShipping", "AwaitingForShipmentInfo",
                    "ReadyToShipping", "Shipping", "DeliveryPointReturnNew", "DeliveryPointReturnPrepareToShipping",
                    "DeliveryPointReturnPartiallyArrivedToDeliveryPoint", "DeliveryPointReturnArrivedToDeliveryPoint",
                ],
            })
            out["api_status"]["supply_act"] = sup_act.get("status")
            if sup_act.get("ok") and isinstance(sup_act.get("json"), dict):
                sup_list = sup_act["json"].get("supplyReturns") or []
        out["supply_returns"] = sup_list

        # 6. Tab 4 (Утилизация — BOTH Utilizing & Utilized, up to 2 pages x 100)
        util_all = []
        for pg in (1, 2):
            ur = bff(drv, "/api/supplier/utilization-bff/companies/current/utilization/instances", "PUT", {
                "pageNumber": pg,
                "pageSize": 100,
                "instanceStateFilter": ["Utilizing", "Utilized"],
            })
            out["api_status"][f"util_p{pg}"] = ur.get("status")
            if not (ur.get("ok") and isinstance(ur.get("json"), dict)):
                break
            inst = ur["json"].get("instances") or []
            util_all.extend(inst)
            if pg == 1:
                out["util_total_count"] = ur["json"].get("totalCount")
            if len(inst) < 100:
                break
        out["utilization"] = util_all

        # Validate that all core BFF endpoints responded HTTP 200
        ok_core = (
            out["api_status"].get("drafts_bff") == 200
            and out["api_status"].get("stock_all") == 200
            and out["api_status"].get("supply_all") == 200
            and out["api_status"].get("util_p1") == 200
        )
        out["ok"] = bool(ok_core)
        out["finished_at"] = msk_now()
        log(f"DONE ok={out['ok']} drafts={len(out['drafts'])}/{len(out['drafts_dom_rows'])} stock={len(out['stock_returns'])} supply={len(out['supply_returns'])} util={len(out['utilization'])}")

        # Optional push to VPS receiver if reachable
        if out["ok"] and VPS_KEY and VPS_UPLOAD_URL:
            try:
                req = urllib.request.Request(
                    VPS_UPLOAD_URL,
                    data=json.dumps(out, ensure_ascii=False).encode("utf-8"),
                    headers={"X-Key": VPS_KEY, "Content-Type": "application/json"},
                    method="POST",
                )
                r = urllib.request.urlopen(req, context=CTX, timeout=12)
                out["vps_push"] = r.read().decode("utf-8", "replace")[:120]
            except Exception as pe:
                out["vps_push_err"] = str(pe)[:120]
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        out["trace"] = traceback.format_exc()[-1000:]
        log("ERR:", out["error"])
    finally:
        if drv:
            try:
                drv.quit()
            except Exception:
                pass
        with open(OUT_JSON, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False)
        log("SAVED", OUT_JSON)

if __name__ == "__main__":
    main()
