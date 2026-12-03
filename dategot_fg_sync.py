# -*- coding: utf-8 -*-
# Синхрон F/G: «даты готовности» (дата поступления + комментарий) -> клод-код вкладка «остатки» столбцы F,G.
# Матч по (артикул, упаковка Nуп). Ежечасно 07:00–21:00 МСК. Идемпотентно. Только значения.
import os,re,json,ssl,urllib.request,urllib.parse
CTX=ssl._create_unverified_context()
OST="1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"; OSTTAB="остатки"
DG="1pRT8ALdpE3JhJbstbigX2V48DyUMXX1awiBBnFOjChY"; DGTAB="даты готовности"
ALIAS={"orallubrikant":"spraydlyapolostyrta"}   # даты готовности черника=OralLubrikant -> остатки=spraydlyapolostyrta
DRY=os.environ.get("DRY")=="1"
def pack(s):
    m=re.search(r"(\d+)\s*уп",s or ""); return m.group(1) if m else ""
def canon(a): a=(a or "").strip().lower(); return ALIAS.get(a,a)
def tok():
    from google.oauth2 import service_account
    import google.auth.transport.requests as gtr
    env=os.environ.get("GSHEETS_SA_JSON","").strip()
    if env.startswith("{"): cr=service_account.Credentials.from_service_account_info(json.loads(env),scopes=["https://www.googleapis.com/auth/spreadsheets"])
    else: cr=service_account.Credentials.from_service_account_file(os.environ.get("GSHEETS_SA_FILE"),scopes=["https://www.googleapis.com/auth/spreadsheets"])
    cr.refresh(gtr.Request()); return cr.token
TOK=tok()
def gapi(m,u,b=None):
    r=urllib.request.Request(u,data=(json.dumps(b).encode() if b is not None else None),method=m,headers={"Authorization":"Bearer "+TOK,"Content-Type":"application/json"})
    return json.loads(urllib.request.urlopen(r,context=CTX,timeout=60).read())
def gv(sid,rng): return gapi("GET",f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/{urllib.parse.quote(rng)}").get("values",[])

# --- источник: даты готовности (по заголовкам) ---
dg=gv(DG,f"{DGTAB}!A1:L80"); dh=[str(x).lower() for x in dg[0]]
def find(*keys):
    for i,h in enumerate(dh):
        if all(k in h for k in keys): return i
    return None
i_art=find("артикул"); i_nm=find("назван") or 0; i_date=find("дата","поступ")
i_note=find("симаков") or find("нартов") or (i_date+1 if i_date is not None else None)
if i_art is None or i_date is None:
    print("не нашёл заголовки артикул/дата поступления — выход"); raise SystemExit(1)
src={}; by_art={}   # by_art: запасной матч ТОЛЬКО по артикулу (строка «остатки» без названия -> упаковки нет)
for r in dg[1:]:
    art=(r[i_art] if len(r)>i_art else "").strip(); nm=r[i_nm] if len(r)>i_nm else ""
    if not art or art.lower()=="тотал": continue
    dt=(r[i_date] if len(r)>i_date else ""); note=(r[i_note] if (i_note is not None and len(r)>i_note) else "")
    src[(canon(art),pack(nm))]=(dt,note)
    by_art.setdefault(canon(art),[]).append((dt,note))
print("источник F/G:",len(src))

# --- сетку вкладки «остатки» ТОЛЬКО РАСШИРЯЕМ, НИКОГДА не ужимаем: ужатие до 8 срезало служебные
#     колонки I(потребность)/J(%), на которые опиралась шкала ostatki_monitor -> #REF! в скрине отдела
#     (разбор 05.10.2026). Расширяем только если колонок меньше 8. ---
try:
    _m=gapi("GET",f"https://sheets.googleapis.com/v4/spreadsheets/{OST}?fields=sheets(properties(sheetId,gridProperties(columnCount)))")
    _cc=next((s["properties"]["gridProperties"]["columnCount"] for s in _m["sheets"] if s["properties"]["sheetId"]==1290662357),8)
    if _cc<8:
        gapi("POST",f"https://sheets.googleapis.com/v4/spreadsheets/{OST}:batchUpdate",{"requests":[{"updateSheetProperties":{"properties":{"sheetId":1290662357,"gridProperties":{"columnCount":11}},"fields":"gridProperties.columnCount"}}]})
except Exception as _e: pass

# --- цель: клод-код «остатки» ---
ov=gv(OST,f"{OSTTAB}!A1:H80")
# заголовки НЕ трогаем (их ведёт владелец в строке 1) — пишем только данные
upd=[]
# данные с 3-й строки: Номенклатура=A(0), Артикул=B(1)
for i in range(2,len(ov)):
    r=ov[i]; nm=r[0] if r else ""; art=(r[1] if len(r)>1 else "").strip()
    if not art or art.upper()=="ИТОГО" or str(nm).strip().upper()=="ИТОГО": continue
    key=(canon(art),pack(nm))
    if key in src: dt,note=src[key]
    elif (canon(art),"") in src: dt,note=src[(canon(art),"")]
    elif len(by_art.get(canon(art),[]))==1: dt,note=by_art[canon(art)][0]   # артикул один в «даты готовности» -> он (напр. makeup_30 без названия, 21.10)
    else:
        cur_g=str(r[6] if len(r)>6 else "").strip()
        dt,note=("", cur_g if cur_g.lower()=="новая позиция" else "")   # сохраняем разовую пометку новинки, пока артикул не заведён в «даты готовности»
    upd.append({"range":f"{OSTTAB}!F{i+1}","values":[[dt]]})
    upd.append({"range":f"{OSTTAB}!G{i+1}","values":[[note]]})
if not DRY:
    gapi("POST",f"https://sheets.googleapis.com/v4/spreadsheets/{OST}/values:batchUpdate",{"valueInputOption":"USER_ENTERED","data":upd})
print(f"{'[DRY] ' if DRY else ''}F/G обновлено строк: {(len(upd)-2)//2}")
if not DRY:
    actual=gv(OST,f"{OSTTAB}!A1:H80")
    for u in upd:
        row=int(re.search(r"(\d+)$",u["range"]).group(1))-1; col=5 if "!F" in u["range"] else 6
        got=actual[row][col] if row<len(actual) and col<len(actual[row]) else ""
        if str(got)!=str(u["values"][0][0]): raise RuntimeError("F/G readback mismatch: "+u["range"])
from potr_dop_sync import sync_dop_and_scales
print("Доп. потребность и шкалы:", json.dumps(sync_dop_and_scales(gapi, dry=DRY), ensure_ascii=False))
from dategot_scale import mirror
print("Шкала ИП в датах готовности:", json.dumps(mirror(gapi, dry=DRY), ensure_ascii=False))
print("GOTOVO")
