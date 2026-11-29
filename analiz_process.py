# -*- coding: utf-8 -*-
"""
Облачный процессор анализа карточек (GitHub Actions, без Мака).
Поток: очередь M1 (бот накидал) -> сбор (WB облаком / Ozon через ПК) -> анализ Gemini
       -> карточка (PIL) -> пост в бот -> обновить дашборд -> убрать из очереди.
Запускается воркфлоу analiz.yml, который дёргает CF-воркер при новой ссылке.
"""
import os, sys, json, re, ssl, time, io, base64, urllib.request, gzip
from collections import Counter

SA = json.loads(os.environ["GSHEETS_SA_JSON"])
PULT = "1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"
QUEUE_CELL = "Лист1!M1"; BUSY_CELL = "Лист1!M2"; MAINT_CELL = "Лист1!M4"  # M4 начинается с "1" = тех-работы
PRICE_CMD = "Лист1!A2"; PRICE_LOG = "Лист1!A1"; PRICE_ST = "Лист1!A3"; PRICE_HB = "Лист1!A4"  # Lazareva (запасной ПК)
AFBOT_CMD = "Лист1!C2"; AFBOT_LOG = "Лист1!C1"; AFBOT_HB = "Лист1!C4"  # af-bot (основной ПК по умолчанию)
BOT = os.environ["ANALIZ_BOT_TOKEN"]
DASH_REPO = "nikooolechka/nikooolechka.github.io"
GH_PAT = os.environ["GH_PAT"]
OWNER_CHAT = "339473235"  # личка владельца @nikooolechka — сюда алерт о поломке бота
# Вордстат (Yandex Search API) — тренд спроса по ТИПУ товара. Ключ в секрете репо.
WORDSTAT_KEY = os.environ.get("WORDSTAT_API_KEY", "")
WORDSTAT_FOLDER = os.environ.get("WORDSTAT_FOLDER", "b1g1fve9cptahjaa574l")

# Наши собственные товары (СТМ АС-Фарм) — WB SKU из CLAUDE.md, как подстраховка на случай,
# если МАТРИЦА (ниже) окажется недоступна. ОСНОВНОЙ источник — живая МАТРИЦА (ОП АС Фарм),
# там уже есть ссылки на ВСЕ наши товары по ВСЕМ площадкам (WB/Ozon/ЯМ/ДМ), ведётся вручную
# владельцем — не надо дублировать в код и забывать обновлять на каждый новый SKU.
STM_WB_NM = {205348527, 583154383, 583155047, 140759945, 860793985, 892991707, 76952248,
             860789726, 140595726, 227067968, 363137625, 349314212, 93054004, 388153628,
             76942273, 87180591, 97076035, 144662550, 206024627, 917665198, 1055320329}
MATRIX_SID = "1sHlFGSVB-7V8V4q6kvcTR1rrw19EaabIaOgrCHU0DHE"
_STM_CACHE = {"wb": None, "oz": None, "ym": None, "dm": None}
def _stm_ids_from_matrix():
    # МАТРИЦА, столбец C: ячейки вида "Dental20 OZON\nDental20 WB\nDental20 ЯМ..." со ссылками,
    # вшитыми В ПОДСТРОКИ (textFormatRuns), а не на всю ячейку — так же, как уже читает ym_run.py.
    # Ссылки могут быть с доп. параметрами/хвостами (ЯМ особенно — cpc/do-waremd5/nid и т.д.),
    # поэтому точные форматы (проверено живьём на реальных ссылках матрицы 23.10.2026):
    #   WB: wildberries.ru/catalog/<nm>/...
    #   Ozon: ozon.ru/product/<slug>-<pid>/...
    #   ЯМ: market.yandex.ru/card/<slug>/<sku>?... — sku идёт СРАЗУ после слага, до "?"
    #   ДМ: detmir.ru/product/index/id/<id>/
    if _STM_CACHE["wb"] is not None:
        return _STM_CACHE["wb"], _STM_CACHE["oz"], _STM_CACHE["ym"], _STM_CACHE["dm"]
    wb_ids, oz_ids, ym_ids, dm_ids = set(), set(), set(), set()
    try:
        r = urllib.request.urlopen(urllib.request.Request(
            f"https://sheets.googleapis.com/v4/spreadsheets/{MATRIX_SID}"
            f"?ranges={urllib.parse.quote('МАТРИЦА!C:C')}&fields=sheets(data(rowData(values(textFormatRuns,hyperlink))))",
            headers={"Authorization": "Bearer " + sheets_tok()}), timeout=20)
        data = json.loads(r.read())
        for sh in data.get("sheets", []):
            for blk in sh.get("data", []):
                for row in blk.get("rowData", []):
                    for cell in row.get("values", []):
                        links = [cell.get("hyperlink")] if cell.get("hyperlink") else []
                        for run in (cell.get("textFormatRuns") or []):
                            u = ((run.get("format") or {}).get("link") or {}).get("uri")
                            if u: links.append(u)
                        for u in links:
                            if not u: continue
                            if "wildberries." in u or ".wb.ru" in u:
                                m = re.search(r"/catalog/(\d+)", u)
                                if m: wb_ids.add(int(m.group(1)))
                            elif "ozon." in u:
                                m = re.search(r"/product/[^/]*?(\d{6,})", u)
                                if m: oz_ids.add(int(m.group(1)))
                            elif "market.yandex." in u:
                                m = re.search(r"/card/[^/?]+/(\d+)", u)
                                if m: ym_ids.add(int(m.group(1)))
                            elif "detmir." in u:
                                m = re.search(r"/id/(\d+)", u)
                                if m: dm_ids.add(int(m.group(1)))
    except Exception as e:
        print("_stm_ids_from_matrix FAILED (использую только резервный список):", repr(e)[:200])
    _STM_CACHE["wb"], _STM_CACHE["oz"], _STM_CACHE["ym"], _STM_CACHE["dm"] = wb_ids, oz_ids, ym_ids, dm_ids
    return wb_ids, oz_ids, ym_ids, dm_ids
def _norm_brand(s):
    return re.sub(r"[^a-zа-я0-9]", "", (s or "").lower())
def is_stm(platform, idnum, brand="", name=""):
    if "асфарм" in _norm_brand(brand) or "asfarm" in _norm_brand(brand): return True
    if "асфарм" in _norm_brand(name) or "asfarm" in _norm_brand(name): return True
    try: idnum = int(idnum)
    except Exception: return False
    wb_ids, oz_ids, ym_ids, dm_ids = _stm_ids_from_matrix()
    if platform == "WB": return idnum in STM_WB_NM or idnum in wb_ids
    if platform == "OZ": return idnum in oz_ids
    if platform == "YM": return idnum in ym_ids
    if platform == "DM": return idnum in dm_ids
    return False
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/155 Safari/537.36"

# ---------- Google Sheets (SA JWT) ----------
def _b64url(b): return base64.urlsafe_b64encode(b).decode().rstrip("=")
def _sheets_token():
    import hashlib
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    now = int(time.time())
    hdr = _b64url(json.dumps({"alg":"RS256","typ":"JWT"}).encode())
    clm = _b64url(json.dumps({"iss":SA["client_email"],"scope":"https://www.googleapis.com/auth/spreadsheets",
                              "aud":"https://oauth2.googleapis.com/token","exp":now+3600,"iat":now}).encode())
    signing = (hdr+"."+clm).encode()
    key = serialization.load_pem_private_key(SA["private_key"].encode(), None)
    sig = key.sign(signing, padding.PKCS1v15(), hashes.SHA256())
    jwt = hdr+"."+clm+"."+_b64url(sig)
    r = urllib.request.urlopen(urllib.request.Request("https://oauth2.googleapis.com/token",
        data=urllib.parse.urlencode({"grant_type":"urn:ietf:params:oauth:grant-type:jwt-bearer","assertion":jwt}).encode()))
    return json.loads(r.read())["access_token"]

import urllib.parse
_TOK=[None,0]
def sheets_tok():
    if not _TOK[0] or time.time()>_TOK[1]: _TOK[0]=_sheets_token(); _TOK[1]=time.time()+3000
    return _TOK[0]
def _sread_raw(cell):
    r=urllib.request.urlopen(urllib.request.Request(
        f"https://sheets.googleapis.com/v4/spreadsheets/{PULT}/values/{urllib.parse.quote(cell)}",
        headers={"Authorization":"Bearer "+sheets_tok()}))
    v=json.loads(r.read()).get("values")
    return (v[0][0] if v and v[0] else "")
def _swrite_raw(cell,val):
    urllib.request.urlopen(urllib.request.Request(
        f"https://sheets.googleapis.com/v4/spreadsheets/{PULT}/values/{urllib.parse.quote(cell)}?valueInputOption=RAW",
        data=json.dumps({"values":[[val]]}).encode(), method="PUT",
        headers={"Authorization":"Bearer "+sheets_tok(),"Content-Type":"application/json"}))
def sread_col(rng):
    # Читает диапазон-столбец (напр. M10:M60) → список значений ячеек. Для БОЛЬШОГО канала отзывов.
    r=urllib.request.urlopen(urllib.request.Request(
        f"https://sheets.googleapis.com/v4/spreadsheets/{PULT}/values/{urllib.parse.quote(rng)}",
        headers={"Authorization":"Bearer "+sheets_tok()}))
    v=json.loads(r.read()).get("values") or []
    return [(row[0] if row else "") for row in v]

# ---------- HTTP ----------
def get(url, hdr=None, data=None, t=40):
    h={"User-Agent":UA,"Accept":"*/*","Accept-Language":"ru"}
    if hdr: h.update(hdr)
    r=urllib.request.urlopen(urllib.request.Request(url,data=data,headers=h),timeout=t)
    b=r.read()
    if b[:2]==b"\x1f\x8b": b=gzip.decompress(b)
    return b


class PCQueueBusy(RuntimeError): pass
_PC_EXPECTED={}
def _pc_snapshot(cmd_cell):
    col=cmd_cell.split('!')[1][0]
    rng='Лист1!'+col+'1:'+col+'4'
    u=f'https://sheets.googleapis.com/v4/spreadsheets/{PULT}?ranges={urllib.parse.quote(rng)}&includeGridData=true'
    raw=json.loads(get(u,hdr={'Authorization':'Bearer '+sheets_tok()}))
    sh=raw['sheets'][0]; data=sh['data'][0]; rows=data.get('rowData',[])
    vals=[((row.get('values')or[{}])[0].get('formattedValue',''))for row in rows]
    vals+=['']*(4-len(vals))
    ci=ord(col)-65
    if any(m['startColumnIndex']<=ci<m['endColumnIndex'] and m['startRowIndex']<=1<m['endRowIndex']for m in sh.get('merges',[])):raise PCQueueBusy('Merged command cell')
    return vals

def _queue_pc_command(cell,cmd):
    import uuid
    if cell not in [AFBOT_CMD,PRICE_CMD]:raise PCQueueBusy('Unknown PC queue')
    before=_pc_snapshot(cell)
    if before[1].strip() or ('PS started'in before[2] and 'PS done'not in before[2]):raise PCQueueBusy('PC queue is occupied')
    # Read twice; never erase another command or the previous receipt.
    current=_pc_snapshot(cell)
    if current!=before:raise PCQueueBusy('PC queue changed before write')
    nonce='ANALIZ_CMD_'+uuid.uuid4().hex
    wrapped="PS:Write-Output '"+nonce+"';"+cmd.removeprefix('PS:')
    _swrite_raw(cell,wrapped)
    _PC_EXPECTED['Лист1!'+cell.split('!')[1][0]+'1']=nonce
    if _sread_raw(cell)not in ['',wrapped]:raise PCQueueBusy('Command ownership changed')

def sread(cell):
    val=_sread_raw(cell)
    marker=_PC_EXPECTED.get(cell)
    return val if not marker or marker in val else ''
def swrite(cell,val):
    if cell in [AFBOT_LOG,PRICE_LOG] and val=='':return
    if cell in [AFBOT_CMD,PRICE_CMD]:return _queue_pc_command(cell,val)
    return _swrite_raw(cell,val)

# ---------- WB сбор (облако) ----------
def basket_host(vol):
    for lim,h in [(143,"01"),(287,"02"),(431,"03"),(719,"04"),(1007,"05"),(1061,"06"),(1115,"07"),(1169,"08"),
                  (1313,"09"),(1601,"10"),(1655,"11"),(1919,"12"),(2045,"13"),(2189,"14"),(2405,"15"),(2621,"16"),
                  (2837,"17"),(3053,"18"),(3269,"19"),(3485,"20"),(3701,"21"),(3917,"22")]:
        if vol<=lim: return h
    return "23"
def _wb_card(nm):
    # WB постоянно добавляет новые баскеты — таблица basket_host() может отставать
    # (23.10.2026: nm с vol=5831 жил на basket-30, таблица/перебор до 24 его не находили
    # вообще, карточка не собиралась). Живьём проверено 23.10: баскеты существуют до 65
    # (66+ NXDOMAIN), перебор расширен до 90 — с запасом на будущий рост.
    vol=nm//100000; part=nm//1000
    hosts=[basket_host(vol)]+[f"{i:02d}" for i in range(1,91)]
    for h in dict.fromkeys(hosts):
        try:
            base=f"https://basket-{h}.wbbasket.ru/vol{vol}/part{part}/{nm}"
            return json.loads(get(base+"/info/ru/card.json")), base
        except Exception: continue
    return None, None
def wb_collect(nm):
    nm=int(nm)
    cj, base = _wb_card(nm)
    if not cj: return None
    imt=cj.get("imt_id")
    opts={}
    for o in cj.get("options",[]) or []: opts[o.get("name")]=o.get("value")
    for g in cj.get("grouped_options",[]) or []:
        for o in g.get("options",[]) or []: opts[o.get("name")]=o.get("value")
    out={"platform":"WB","nm":nm,"url":f"https://www.wildberries.ru/catalog/{nm}/detail.aspx",
         "name":cj.get("imt_name") or "","brand":(cj.get("selling") or {}).get("brand_name") or "",
         "description":cj.get("description","") or "","sostav":opts.get("Состав") or opts.get("Состав/материал") or "",
         "characteristics":opts,"photo":f"{base}/images/big/1.webp"}
    reviews=[]; raw=[]; sibling_nms=[]
    for host in ("feedbacks1","feedbacks2"):
        try:
            fb=json.loads(get(f"https://{host}.wb.ru/feedbacks/v2/{imt}")); raw=fb.get("feedbacks") or []
            out["skleyka_count"]=fb.get("feedbackCount")
            for e in (fb.get("nmValuationDistribution") or []):
                enm=e.get("nm")
                if enm and enm!=nm: sibling_nms.append(enm)
                if enm==nm:
                    vd={int(k):v for k,v in (e.get("valuationDistribution") or {}).items()}
                    out["stars"]={str(k):vd.get(k,0) for k in (5,4,3,2,1)}
                    out["reviews_total"]=sum(vd.values())
                    out["rating"]=round(sum(k*v for k,v in vd.items())/max(1,sum(vd.values())),1)
            if raw: break
        except Exception: pass
    # другие товары в этой склейке — реальные названия (не просто счётчик), ограничено 6 штук для скорости
    skleyka_names=[]
    for sn in sibling_nms[:6]:
        try:
            scj, _ = _wb_card(sn)
            if not scj: continue
            sname=scj.get("imt_name") or scj.get("subj_name")
            if sname: skleyka_names.append(sname)
        except Exception: continue
    out["skleyka"]=skleyka_names
    for f in raw:
        if f.get("nmId")!=nm: continue
        reviews.append({"s":f.get("productValuation"),"t":f.get("text","") or "","p":f.get("pros","") or "","m":f.get("cons","") or "","date":f.get("createdDate","")})
    out["reviews"]=reviews
    if "reviews_total" not in out:
        out["reviews_total"]=len(reviews); out["rating"]=None
        st=Counter(r["s"] for r in reviews if r["s"]); out["stars"]={str(k):st.get(k,0) for k in (5,4,3,2,1)} if st else None
    # ВОПРОСЫ к товару (публичный эндпоинт WB) — то, что покупатель спрашивает ДО покупки
    # = скрытые сомнения/непонятности карточки. Фильтруем строго по nmId целевого товара
    # (как и отзывы: questions.wildberries.ru отдаёт пул всей склейки).
    try:
        qj=json.loads(get(f"https://questions.wildberries.ru/api/v1/questions?imtId={imt}&take=30&skip=0&order=dateDesc"))
        q_out=[]
        for q in (qj.get("questions") or []):
            if q.get("nmId")!=nm: continue
            ans=((q.get("answer") or {}).get("text") or "").strip()
            q_out.append({"t":(q.get("text","") or "").strip(),"a":ans,"date":q.get("createdDate","")})
        out["questions"]=q_out
        out["questions_total"]=qj.get("count")
    except Exception as e:
        out["questions"]=[]; out["questions_err"]=repr(e)[:120]
    return out

# ---------- Ozon сбор (через ПК по пульту) ----------
# Авто-детект python в PS-команде: сначала путь Lazareva ($d\py), если нет — путь af-bot
# (%LOCALAPPDATA%\Programs\Python\Python312). Одна и та же команда работает на ОБОИХ ПК.
PY_DETECT = ("$py=\"$d\\py\\python.exe\";if(-not(Test-Path $py)){"
             "$py=\"$env:LOCALAPPDATA\\Programs\\Python\\Python312\\python.exe\"};")

def _hb_fresh(cell, max_age_sec=600):
    """Heartbeat 'alive YYYY-MM-DD HH:MM:SS' (МСК) в указанной ячейке свежий?"""
    import datetime
    hb = sread(cell)
    m = re.search(r"(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})", hb or "")
    if not m: return False
    try:
        t = datetime.datetime.strptime(m.group(1)+" "+m.group(2), "%Y-%m-%d %H:%M:%S")
        t = t.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=3)))  # МСК
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))
        return (now - t).total_seconds() < max_age_sec
    except Exception: return False

def _pults_live():
    """Живые ПК в порядке приоритета: af-bot (колонка C) первым, Lazareva (колонка A) запасным.
    Возвращает список (имя, cmd_cell, log_cell) только для тех, у кого свежий heartbeat."""
    order = [("af-bot", AFBOT_CMD, AFBOT_LOG, AFBOT_HB),
             ("Lazareva", PRICE_CMD, PRICE_LOG, PRICE_HB)]
    return [(n, c, l) for n, c, l, h in order if _hb_fresh(h)]

def _pc_heartbeat_fresh(max_age_sec=600):
    """Жив хотя бы один ПК (af-bot ИЛИ Lazareva) и слушает команды."""
    return _hb_fresh(AFBOT_HB, max_age_sec) or _hb_fresh(PRICE_HB, max_age_sec)

def wb_price_pc(nm, timeout=300):
    """Живая цена WB с витрины — только через ПК-браузер (card.wb.ru блокирует отовсюду).
    Возвращает {"price":..,"price_old":..} или None при сбое — тогда карточка идёт БЕЗ цены,
    а не падает (контент/отзывы уже собраны облаком, это отдельный необязательный шаг)."""
    if not _pc_heartbeat_fresh():
        wait_start = time.time()
        while time.time() - wait_start < 1800:
            time.sleep(30)
            if _pc_heartbeat_fresh(): break
        else:
            return None
    cmd = ("PS:$env:PYTHONIOENCODING='utf-8';$d=\"$env:USERPROFILE\\asfarm\";"+PY_DETECT+
           "irm 'https://storage.yandexcloud.net/asfarm-install-4d31f85f/wb_price_pc.py' -OutFile \"$d\\wb_price_pc.py\";"
           f"& $py \"$d\\wb_price_pc.py\" {nm} 2>&1 | Select-String 'WBPRICE' | Select-Object -Last 1")
    for pcname, CMD, LOG in _pults_live():  # af-bot первым, при неудаче Lazareva
        swrite(LOG, ""); time.sleep(1); swrite(CMD, cmd)
        start=time.time()
        while time.time()-start<timeout:
            time.sleep(15)
            a1=sread(LOG)
            m=re.search(r"WBPRICE<<([A-Za-z0-9+/=\s]*?)>>", a1, re.S)
            if m:
                try:
                    d=json.loads(base64.b64decode(re.sub(r"\s","",m.group(1))).decode("utf-8"))
                    # Возвращаем и наличие (есть/нет с живой страницы), даже если цены нет (OOS)
                    return {"price": d.get("price"), "price_old": d.get("price_old"), "in_stock": d.get("in_stock")}
                except Exception: break  # битый ответ на этом ПК -> пробуем следующий
        # таймаут/сбой на этом ПК -> следующий (Lazareva)
    return None

def oz_collect(pid, timeout=420, url=None):
    # Если ПК сейчас не отвечает (сессия упала) — НЕ кидаем команду вхолостую. На маке уже крутится
    # сторож com.asfarm.pcwatch, который сам следит за heartbeat A4 и сам поднимает сессию ПК через
    # RDP, если та упала (реагирует после ~25 мин простоя). Мы его не трогаем и не дублируем — просто
    # терпеливо ждём, пока он сделает свою работу, и продолжаем как только heartbeat снова свежий.
    if not _pc_heartbeat_fresh():
        wait_start = time.time()
        while time.time() - wait_start < 1800:  # 30 мин — с запасом на цикл сторожа (~25 мин) + реконнект
            time.sleep(30)
            if _pc_heartbeat_fresh(): break
        else:
            return {"_pc_down": True}

    # Передаём ПОЛНЫЙ путь карточки с ЧПУ-названием (/product/<slug>-<sku>/) — он однозначно
    # указывает на нужный вариант, Ozon по нему не подменяет товар. Чистим от query и опасных
    # для командной строки символов (берём только путь, без ? и #; в slug только латиница/цифры/-).
    arg = str(pid)
    if url:
        mu = re.search(r"/product/([A-Za-z0-9\-]*\d{6,})/?", url)
        if mu: arg = "/product/" + mu.group(1) + "/"
    # Разовый код этого запроса — результат примем ТОЛЬКО с ним. Пульт A1 общий (цены/др. сессии),
    # поэтому без nonce можно подхватить чужой/старый результат → отчёт уходил не на тот товар.
    import uuid
    nonce = "n" + uuid.uuid4().hex[:12]
    cmd = ("PS:$env:PYTHONIOENCODING='utf-8';$d=\"$env:USERPROFILE\\asfarm\";"+PY_DETECT+
           "irm 'https://storage.yandexcloud.net/asfarm-install-4d31f85f/oz_card_pc.py' -OutFile \"$d\\oz_card_pc.py\";"
           f"& $py \"$d\\oz_card_pc.py\" \"{arg}\" \"{nonce}\" 2>&1 | Select-String 'OZCARD64' | Select-Object -Last 1")
    for pcname, CMD, LOG in _pults_live():  # af-bot первым, при неудаче Lazareva
        swrite(LOG, ""); time.sleep(1); swrite(CMD, cmd)
        start=time.time()
        while time.time()-start<timeout:
            time.sleep(15)
            a1=sread(LOG)
            m=re.search(r"OZCARD64<<([A-Za-z0-9+/=\s]*?)>>", a1, re.S)
            if m:
                try:
                    d=json.loads(base64.b64decode(re.sub(r"\s","",m.group(1))).decode("utf-8"))
                    # Принимаем ТОЛЬКО результат с НАШИМ разовым кодом (и артикулом) — иначе это чужой/
                    # старый результат на общем пульте → ждём свежий. Это и держит очередь строго по
                    # порядку: каждый запрос получает ровно свой результат (23.10.2026).
                    if str(d.get("nonce") or "") != nonce or str(d.get("pid") or "") != str(pid):
                        continue
                    if d.get("_sku_mismatch"):
                        # Ozon упорно отдаёт ДРУГОЙ вариант группы вместо запрошенного — анализировать
                        # под именем запрошенного нельзя (иначе два разных товара дадут один отчёт).
                        return {"_wrong_variant": True, "served": d.get("_sku_mismatch")}
                    if d.get("name"):
                        # БОЛЬШОЙ КАНАЛ ОТЗЫВОВ: если ПК положил все отзывы в диапазон ячеек (reviews_store)
                        # — читаем их оттуда (так проходит 1000+ отзывов полным текстом, минуя лимит A1).
                        reviews = d.get("reviews") or []
                        rs = d.get("reviews_store")
                        if rs and str(rs.get("nonce"))==nonce:
                            try:
                                srow=int(rs.get("start_row") or 10); n=int(rs.get("chunks") or 0)
                                rows=sread_col(f"Лист1!M{srow}:M{srow+n-1}")
                                parts={}
                                for cellv in rows:
                                    mm=re.match(r"^([^|]+)\|(\d+)\|(.*)$", cellv, re.S)
                                    if mm and mm.group(1)==nonce: parts[int(mm.group(2))]=mm.group(3)
                                if len(parts)==n and n>0:
                                    blob="".join(parts[i] for i in range(n))
                                    reviews=json.loads(base64.b64decode(blob).decode("utf-8"))
                            except Exception as e:
                                print("reviews_store read FAILED (беру что в A1):", repr(e)[:150])
                        # reviews_total по товару = РЕАЛЬНО собранные по ЭТОМУ SKU (reviews_all),
                        # НЕ склеечный счётчик (15823 — на всю ГРУППУ вариантов, не на товар).
                        return {"platform":"OZ","pid":pid,"url":f"https://www.ozon.ru/product/{pid}/",
                                "name":d.get("name"),"brand":"","price":d.get("price_card") or d.get("price"),
                                "price_old":d.get("price_old"),"rating":d.get("rating"),
                                "reviews_total":d.get("reviews_all") or d.get("stars_collected") or 0,
                                "reviews_pool_total":d.get("reviews_pool_total") or 0,
                                "skleyka_reviews_count":d.get("skleyka_reviews_count"),
                                "skleyka":d.get("skleyka") or [],
                                "stars":d.get("stars"),"stars_collected":d.get("stars_collected"),
                                "photo":(d.get("gallery") or [None])[0],
                                "description":d.get("content_for_analysis") or "","sostav":"",
                                "reviews":reviews,
                                "questions":d.get("questions") or [], "questions_total":len(d.get("questions") or [])}
                    break  # распарсили, но без имени — плохой результат, пробуем следующий ПК
                except Exception: break  # битый ответ -> следующий ПК
        # таймаут/сбой на этом ПК -> следующий (Lazareva)
    return None

def ym_collect(url, timeout=1200):
    # ЯМ: карточка + ВСЕ отзывы собираются браузером на ПК (РФ-IP). Отзывы ЯМ грузятся JS'ом и
    # недоступны из облака (SmartCaptcha). Сбор ДОЛГИЙ (прокрутка всех отзывов), поэтому скрипт
    # запускаем ОТКРЕПЛЁННО (Start-Process) — команда PS-агента возвращается сразу (не упирается в
    # его таймаут), а результат ym_card_pc.py САМ пишет в ячейку N1 (nonce|base64), отзывы — в M10:M..
    if not _pc_heartbeat_fresh():
        wait_start = time.time()
        while time.time() - wait_start < 1800:
            time.sleep(30)
            if _pc_heartbeat_fresh(): break
        else:
            return {"_pc_down": True}
    import uuid
    nonce = "n" + uuid.uuid4().hex[:12]
    clean = url.split("?")[0]
    mm = re.search(r"/(?:card|product)(?:--[^/]+)?/[^/?]*?(\d{6,})", clean) or re.search(r"(\d{6,})", clean)
    pid = mm.group(1) if mm else ""
    RESULT_CELL = "Лист1!N1"
    _ymcmd = ("PS:$env:PYTHONIOENCODING='utf-8';$d=\"$env:USERPROFILE\\asfarm\";"+PY_DETECT+
           "for($i=0;$i -lt 4;$i++){try{irm 'https://storage.yandexcloud.net/asfarm-analiz-pc/ym_card_pc.py' -OutFile \"$d\\ym_card_pc.py\";break}catch{Start-Sleep 5}};"
           f"Start-Process -FilePath $py -ArgumentList @(\"$d\\ym_card_pc.py\",\"{clean}\",\"{nonce}\") -WindowStyle Hidden")
    # ФОЛБЭК как у oz_collect: перебираем живые ПК (af-bot первым, Lazareva запасным). Если af-bot
    # не отдаёт результат (ERR/таймаут) — повторяем на Lazareva тем же nonce (результат идёт в N1).
    _live = _pults_live()
    per_pc = max(360, int(timeout / max(1, len(_live))))  # делим бюджет времени между ПК
    for pcname, CMD, LOG in _live:
        swrite(CMD, _ymcmd)   # открепл. запуск на этом ПК; результат придёт в N1 (по nonce)
        t0 = time.time()
        while time.time() - t0 < per_pc:
            time.sleep(15)
            nv = sread(RESULT_CELL)
            if not nv.startswith(nonce + "|"):
                continue  # старый/чужой результат — ждём свой nonce
            rest = nv[len(nonce) + 1:]
            if rest == "RUNNING":
                continue  # скрипт ещё собирает
            if rest.startswith("ERR"):
                print(f"ym_card_pc error on {pcname}:", rest[:150]); break  # -> следующий ПК (Lazareva)
            try:
                d = json.loads(base64.b64decode(rest).decode("utf-8"))
            except Exception:
                continue
            if str(d.get("pid") or "") != str(pid):
                continue
            reviews = d.get("reviews") or []
            rs = d.get("reviews_store")
            if rs and str(rs.get("nonce")) == nonce:
                try:
                    st = int(rs.get("start_row") or 10); n = int(rs.get("chunks") or 0)
                    rows = sread_col(f"Лист1!M{st}:M{st+n-1}")
                    parts = {}
                    for cellv in rows:
                        mm2 = re.match(r"^([^|]+)\|(\d+)\|(.*)$", cellv, re.S)
                        if mm2 and mm2.group(1) == nonce: parts[int(mm2.group(2))] = mm2.group(3)
                    if len(parts) == n and n > 0:
                        blob = "".join(parts[i] for i in range(n))
                        reviews = json.loads(base64.b64decode(blob).decode("utf-8"))
                except Exception as e:
                    print("YM reviews_store read FAILED:", repr(e)[:150])
            d["reviews"] = reviews
            return d
        # таймаут/ERR на этом ПК -> следующий (Lazareva)
    return None

def mpstats_via_pc(platform, sku, url, name, nterms, timeout=300):
    # MPStats режет зарубежный IP GitHub (401) -> зовём его С ПК (российский IP) через тот же
    # пультовый канал, что и сбор Ozon: ПК качает mpstats_pc.py из бакета владельца, гоняет и
    # возвращает MPSTATS64<<base64>>. Токен передаём аргументом (пульт — приватная таблица).
    if not _pc_heartbeat_fresh():
        ws = time.time()
        while time.time() - ws < 900:
            time.sleep(30)
            if _pc_heartbeat_fresh(): break
        else:
            print("mpstats_via_pc: ПК не отвечает"); return None
    import uuid
    nonce = "m" + uuid.uuid4().hex[:12]
    tok = os.environ.get("MPSTATS_TOKEN", "")
    if not tok:
        print("mpstats_via_pc: НЕТ MPSTATS_TOKEN в окружении — не шлю команду (иначе пустой аргумент сдвинет args)")
        return None
    nb = base64.b64encode((name or "").encode("utf-8")).decode() if name else "-"
    ntb = base64.b64encode(json.dumps(nterms or {}, ensure_ascii=False).encode("utf-8")).decode() if nterms else "-"
    cmd = ("PS:$env:PYTHONIOENCODING='utf-8';$d=\"$env:USERPROFILE\\asfarm\";"+PY_DETECT+
           "irm 'https://storage.yandexcloud.net/asfarm-analiz-pc/mpstats_pc.py' -OutFile \"$d\\mpstats_pc.py\";"
           f"& $py \"$d\\mpstats_pc.py\" \"{platform}\" \"{sku}\" \"{url}\" \"{nb}\" \"{ntb}\" \"{tok}\" \"{nonce}\" "
           "2>&1 | Select-String 'MPSTATS64' | Select-Object -Last 1")
    for pcname, CMD, LOG in _pults_live():  # af-bot первым, при неудаче Lazareva
        swrite(LOG, ""); time.sleep(1); swrite(CMD, cmd)
        start = time.time()
        while time.time() - start < timeout:
            time.sleep(15)
            a1 = sread(LOG)
            m = re.search(r"MPSTATS64<<([A-Za-z0-9+/=\s]*?)>>", a1, re.S)
            if m:
                try:
                    d = json.loads(base64.b64decode(re.sub(r"\s", "", m.group(1))).decode("utf-8"))
                    if str(d.get("nonce") or "") != nonce: continue   # чужой/старый результат на пульте
                    return d.get("mpstats")
                except Exception: break   # битый ответ -> следующий ПК
        # таймаут/сбой на этом ПК -> следующий (Lazareva)
    print("mpstats_via_pc: ни один ПК не дал результат"); return None

# ---------- Анализ — Claude (Anthropic API, ключ владельца, $100/мес бесплатных кредитов) ----------
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY")
# Порог значимости темы — считается КОДОМ, не зависит от того, послушался ли ИИ инструкции в тексте промпта.
# Правило владельца (2026-10-22), применяется к КАЖДОЙ проверке, для любого товара, любой площадки:
#   <4 упоминаний темы за последний месяц   -> игнорируем (шум, в рекомендации не попадает)
#   4-9 упоминаний за последний месяц        -> "на заметку": разрешена МЯГКАЯ формулировка с явным числом
#                                                и пометкой "единичные случаи", БЕЗ смены рецептуры/вкуса/состава
#   10+ упоминаний за последний месяц        -> "значимо": разрешена ЛЮБАЯ рекомендация, включая смену рецептуры
MINOR_COUNT = 4     # от скольки жалоб вообще стоит упомянуть тему как "на заметку"
MIN_COUNT = 10      # от скольки — тема значима, можно предлагать менять рецептуру/вкус/состав
RECIPE_WORDS = ["рецепт", "состав", "вкус", "аромат", "формул", "пропитк", "материал", "текстур", "плотн"]

def _scale_level(count):
    """minor: 4-9 (на заметку, без смены рецептуры) | significant: 10+ (можно любые правки) | none: <4 (игнор)."""
    if count >= MIN_COUNT: return "significant"
    if count >= MINOR_COUNT: return "minor"
    return "none"

def _is_significant(count, total=None):
    return count >= MIN_COUNT

def _stems(text):
    """Грубый стемминг — первые 5 символов слова, чтобы 'горький'/'горькие'/'горечь' совпадали."""
    words = re.findall(r"[а-яёa-z]{4,}", (text or "").lower())
    return {w[:5] for w in words}

def _real_count(theme_title, neg_texts):
    """Считаем упоминания темы САМИ, не доверяя числу из ответа ИИ (может завысить/выдумать).
    Стемминг-совпадение (не точная подстрока — иначе 'горький' не матчит 'горькие')."""
    stems = _stems(theme_title)
    if not stems: return 0
    return sum(1 for t in neg_texts if _stems(t) & stems)

# оговорка-минус внутри хвалебного отзыва («классный, НО красит», «всё супер, жаль нет инструкции»)
_NEG_CUE = re.compile(r"(^|[\s,.:;!?(])(но|однако|жаль|минус|увы|хотя|плох|разочаров|подвёл|подвел|слишком|к сожалению|не |нет )", re.I)

def _dedup_complaints(complaints):
    """Убираем только ПОЛНЫЕ дубли тем (идентичный заголовок) — это безопасно и НЕ зависит от ниши.
    Семантическую склейку близких по смыслу тем («резкий вкус» ≈ «неприятный вкус») делает САМА
    модель по промпту — для ЛЮБОГО товара, без зашитых слов конкретной ниши (их на тысячах карточек
    нельзя захардкодить). Если модель оставит близкий дубль — лучше оставить, чем ошибочно слить разное."""
    out = []; seen = set()
    for c in complaints:
        t = (c.get("t") or "").strip()
        if not t: continue
        k = re.sub(r"\s+", " ", t.lower())
        if k in seen: continue
        seen.add(k)
        out.append({"t": t, "desc": (c.get("desc") or c.get("n") or "")})
    return out

def _semantic_merge(complaints, call):
    """Смысловая склейка тем жалоб САМОЙ моделью — для ЛЮБОЙ ниши, без зашитых слов. Одинаковые по
    смыслу формулировки одной проблемы → одна тема. call(prompt)->text. При любой ошибке/сомнении
    возвращаем как есть (лучше НЕ слить, чем ошибочно объединить разные жалобы). Темы не теряем."""
    items = [c for c in complaints if (c.get("t") or "").strip()]
    if len(items) < 3: return complaints
    titles = [c["t"].strip() for c in items]
    prompt = ("Ниже пронумерованный список тем жалоб покупателей на ОДИН товар. Объедини в группы ТОЛЬКО те, "
              "что об ОДНОЙ И ТОЙ ЖЕ проблеме, просто названы по-разному (напр. «резкий вкус» / «неприятный вкус» / "
              "«горечь» — одна группа; «нет свежести» / «отсутствие свежести» — одна). РАЗНЫЕ проблемы НЕ объединяй "
              "(напр. «слабый эффект» и «нет отбеливания» — РАЗНОЕ). Верни СТРОГО JSON-массив групп без markdown: "
              "[{\"t\":\"лучшая короткая формулировка группы\",\"ids\":[номера входящих тем]}]. Каждая тема — РОВНО в "
              "одной группе; одиночная тема = группа из одной.\n\nТЕМЫ:\n" + "\n".join(f"{i+1}. {t}" for i, t in enumerate(titles)))
    txt = call(prompt) or ""
    txt = re.sub(r"^```json|```$", "", txt.strip(), flags=re.M).strip()
    mm = re.search(r"\[.*\]", txt, re.S)
    if not mm: return complaints
    groups = json.loads(mm.group(0))
    if not isinstance(groups, list): return complaints
    used = set(); out = []
    for g in groups:
        ids = [int(x) - 1 for x in (g.get("ids") or []) if str(x).strip().lstrip("-").isdigit()]
        ids = [i for i in ids if 0 <= i < len(items) and i not in used]
        if not ids: continue
        for i in ids: used.add(i)
        base_t = (g.get("t") or "").strip() or items[ids[0]]["t"]
        descs = []
        for i in ids:
            d = (items[i].get("desc") or items[i].get("n") or "").strip()
            if d and d[:40] not in " ".join(descs): descs.append(d)
        out.append({"t": base_t, "desc": " ".join(descs)[:600]})
    for i, c in enumerate(items):          # темы, которые модель не вернула — не теряем
        if i not in used: out.append({"t": c["t"], "desc": (c.get("desc") or c.get("n") or "")})
    return out if out else complaints

def _recent_reviews(revs, days=30):
    """Отзывы за последние N дней (по полю даты, разные платформы кладут её по-разному)."""
    import datetime
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(days=days)
    out = []
    for r in revs:
        raw = r.get("date") or r.get("d") or ""
        dt = None
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.datetime.strptime(str(raw)[:19], fmt); break
            except Exception:
                continue
        if dt is None or dt >= cutoff:
            out.append(r)  # нет даты — не выбрасываем (платформа могла её не отдать), считаем потенциально свежим
    return out

def _looks_like_recipe_change(text):
    t = (text or "").lower()
    return any(w in t for w in RECIPE_WORDS)

def _existing_categories():
    # Список уже использованных категорий дашборда — чтобы ИИ переиспользовал подходящую,
    # а не плодил почти-дубли ("Детские денталы" / "Дентал-салфетки для детей" и т.п.).
    try:
        raw = get("https://raw.githubusercontent.com/" + DASH_REPO + "/main/docs/analiz_data.json", t=15)
        cur = json.loads(raw)
        cats = sorted({p.get("category") for p in cur.get("products", []) if p.get("category")})
        return cats
    except Exception:
        return []

def _ws_period():
    # Последние 12 ПОЛНЫХ месяцев (до конца прошлого месяца).
    import datetime
    first_this = datetime.date.today().replace(day=1)
    to_last = first_this - datetime.timedelta(days=1)       # последний день прошлого месяца
    frm = to_last.replace(day=1)
    for _ in range(11): frm = (frm - datetime.timedelta(days=1)).replace(day=1)
    return frm.strftime("%Y-%m-01T00:00:00Z"), to_last.strftime("%Y-%m-%dT23:59:59Z")

def build_wordstat(phrase, adjacent):
    """Тренд спроса по ТИПУ товара (чистая фраза из названия) за 12 мес + 3 смежных ключа.
    Регион Россия (225). Все запросы (основной + смежные) идут ПАРАЛЛЕЛЬНО.
    Возвращает None, если ключа нет или главная фраза не отдалась (ошибка)."""
    if not (WORDSTAT_KEY and phrase): return None
    import concurrent.futures as _cf
    frm, to = _ws_period()
    def dyn(ph):
        r = get("https://searchapi.api.cloud.yandex.net/v2/wordstat/dynamics",
                hdr={"Authorization": "Api-Key " + WORDSTAT_KEY, "Content-Type": "application/json"},
                data=json.dumps({"phrase": ph, "period": "PERIOD_MONTHLY", "fromDate": frm, "toDate": to,
                                 "regions": ["225"], "folderId": WORDSTAT_FOLDER}).encode(), t=40)
        d = json.loads(r)
        return [{"m": (x.get("date") or "")[:7], "c": int(x.get("count") or 0)} for x in (d.get("results") or [])]
    phrases = [phrase] + [a for a in (adjacent or [])[:3] if a]
    results = {}
    with _cf.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(dyn, p): p for p in phrases}
        for f in _cf.as_completed(futs):
            try: results[futs[f]] = f.result()
            except Exception: results[futs[f]] = None
    monthly = results.get(phrase)
    if monthly is None:                      # именно ошибка главного запроса → раздел не строим
        print("wordstat main failed"); return None
    adj = []
    for ap in (adjacent or [])[:3]:
        m = results.get(ap)
        if m is not None: adj.append({"phrase": ap, "avg": round(sum(x["c"] for x in m)/max(1, len(m))) if m else 0})
    avg_main = round(sum(x["c"] for x in monthly)/max(1, len(monthly))) if monthly else 0
    tp = None
    if len(monthly) >= 6:
        a = sum(x["c"] for x in monthly[:3])/3; b = sum(x["c"] for x in monthly[-3:])/3
        if a > 0: tp = round((b-a)/a*100)
    return {"phrase": phrase, "monthly": monthly, "avg": avg_main, "trend_pct": tp,
            "adjacent": adj, "region": "Россия", "_reqs": len(phrases)}

# ---------- Анализ — YandexGPT (российский провайдер, не требует верификации; ОСНОВНОЙ движок) ----------
# Многопроходный метод: фокусные запросы (отдельно жалобы/похвала) + «критик полноты» вторым проходом —
# на слабой модели это даёт глубину уровня «не упускаем вторичные темы» (проверено на живой карточке).
YGPT_KEY = WORDSTAT_KEY            # тот же SA-ключ Яндекс Облака (роль ai.languageModels.user выдана)
YGPT_FOLDER = WORDSTAT_FOLDER
YGPT_MODEL = f"gpt://{YGPT_FOLDER}/yandexgpt/latest"   # YandexGPT Pro, последняя версия

def _ygpt(prompt, maxt="8000", temp=0.2, t=120):
    body = json.dumps({"modelUri": YGPT_MODEL, "completionOptions": {"stream": False, "temperature": temp, "maxTokens": maxt},
                       "messages": [{"role": "user", "text": prompt}]}).encode()
    r = get("https://llm.api.cloud.yandex.net/foundationModels/v1/completion",
            hdr={"Authorization": "Api-Key " + YGPT_KEY, "Content-Type": "application/json"}, data=body, t=t)
    return json.loads(r)["result"]["alternatives"][0]["message"]["text"]

# ---------- Gemini (Google) — запасной движок, работает из облака, без верификации ----------
GEMINI_KEY = os.environ.get("GEMINI_KEY", "")
# Бесплатные модели Gemini скачут 429/503 — держим СПИСОК и перебираем: какая-нибудь свободна.
# (flash-latest без free-квоты->429; 2.5-* закрыты для новых->404; 3.7/3.8 бывают медленные->таймаут.)
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODEL", "gemini-3.5-flash,gemini-3.6-flash,gemini-3-flash-preview").split(",") if m.strip()]
def _gemini(prompt, maxt="8000", temp=0.2, t=90):
    # thinkingBudget:0 — ОТКЛЮЧАЕМ «размышления» gemini-3.x, иначе на больших промптах таймаут.
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"temperature": temp, "maxOutputTokens": int(maxt),
                                            "thinkingConfig": {"thinkingBudget": 0}}}).encode()
    last = None
    for M in GEMINI_MODELS:
        try:
            r = get(f"https://generativelanguage.googleapis.com/v1beta/models/{M}:generateContent?key={GEMINI_KEY}",
                    hdr={"Content-Type": "application/json"}, data=body, t=t)
            d = json.loads(r)
            return d["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:
            last = e
            er = repr(e)
            # 403/401 — ключ/доступ, перебор моделей не спасёт -> наружу сразу
            if any(w in er for w in ("403", "401", "PermissionDenied", "Forbidden")): raise
            # 429/503/таймаут/400/404 у этой модели — пробуем СЛЕДУЮЩУЮ (какая-то свободна/валидна)
            continue
    raise last if last else RuntimeError("gemini: нет моделей")

# ---------- Cloudflare Workers AI (Llama) — ещё один БЕСПЛАТНЫЙ движок в подхват (наш аккаунт) ----------
CF_AI_TOKEN = os.environ.get("CF_AI_TOKEN", "")
CF_AI_ACCOUNT = os.environ.get("CF_AI_ACCOUNT", "")
# Dify-GPT: стабильный GPT через наш self-hosted Dify (app-passthrough /v1/workflows/run, РФ-сервер).
# Движок №1 в цепочке, если настроен (DIFY_URL=http://IP/v1, DIFY_KEY=app-ключ). Если не настроен —
# всё как раньше. DIFY_REVIEW_CAP — сколько отзывов-тем уходит в промпт (числа всё равно по ВСЕМ, _enforce_scale).
DIFY_URL = os.environ.get("DIFY_URL", "").rstrip("/")
DIFY_KEY = os.environ.get("DIFY_KEY", "")
DIFY_REVIEW_CAP = int(os.environ.get("DIFY_REVIEW_CAP", "1000") or "1000")
CF_AI_MODEL = os.environ.get("CF_AI_MODEL", "@cf/meta/llama-3.1-70b-instruct")
def _cloudflare(prompt, maxt="8000", temp=0.2, t=120):
    body = json.dumps({"messages": [{"role": "user", "content": prompt}],
                       "max_tokens": int(maxt), "temperature": temp}).encode()
    r = get(f"https://api.cloudflare.com/client/v4/accounts/{CF_AI_ACCOUNT}/ai/run/{CF_AI_MODEL}",
            hdr={"Authorization": "Bearer " + CF_AI_TOKEN, "Content-Type": "application/json"}, data=body, t=t)
    d = json.loads(r)
    if not d.get("success"): raise RuntimeError("cf ai fail: " + str(d.get("errors"))[:150])
    return (d.get("result") or {}).get("response", "")
def cloudflare_analyze(data):
    return claude_analyze(data, fetch=_cloudflare, attempts=3)

def _ygpt_json(prompt, want="array", retries=6, maxt="8000", temp=0.2, call=None):
    call = call or _ygpt
    last = None
    for _ in range(retries):
        try:
            txt = re.sub(r"^```json|^```|```$", "", call(prompt, maxt=maxt, temp=temp).strip(), flags=re.M).strip()
            m = re.search(r"\[.*\]" if want == "array" else r"\{.*\}", txt, re.S)
            if not m: raise ValueError("no json")
            return json.loads(m.group(0))
        except Exception as e:
            last = e
            er = repr(e)
            # 403/401/нет доступа — это НАВСЕГДА, не ретраим (чтобы не тормозить фолбэк на след. движок)
            if any(w in er for w in ("403", "401", "Forbidden", "PermissionDenied", "permission")): break
            # 429 (лимит/мин) и 503/500 (перегрузка модели) — ждём дольше, сервис обычно освобождается
            time.sleep(22 if any(w in er for w in ("429", "503", "500", "overload", "Unavailable")) else 4)
    raise RuntimeError(f"llm json fail ({want}): {repr(last)[:150]}")

def _ygpt_themes(kind, name, sample, call=None):
    # kind = "жалоб" | "похвалы". Проход 1 (исчерпывающе) + проход 2 (критик пропущенного) + дедуп.
    sec = ("скорость и АНОНИМНОСТЬ доставки/упаковки, экономичность расхода, ДЛИТЕЛЬНОСТЬ эффекта, сроки годности, "
           "удобство флакона/дозатора, сервис продавца, запах/аромат, ощущения партнёра, текстура/материал")
    p1 = (f"Проанализируй ВСЕ отзывы о товаре «{name}». Выпиши КАЖДУЮ отдельную тему {kind} — ИСЧЕРПЫВАЮЩЕ. "
          f"ОБЯЗАТЕЛЬНО включи и ВТОРОСТЕПЕННЫЕ/неочевидные темы, если они есть в отзывах (например: {sec}). "
          "НЕ объединяй разные темы в одну. Если тема встречается хотя бы в паре отзывов — выписывай, не пропусти НИ ОДНОЙ. "
          "Анализируй ТОЛЬКО этот товар; отзывы явно про другой вариант/вкус/фасовку игнорируй. "
          'Верни СТРОГО JSON-массив: [{"t":"тема коротко","desc":"суть одним предложением, без чисел"}]. '
          f"ОТЗЫВЫ: {json.dumps(sample, ensure_ascii=False)}")
    try: base = _ygpt_json(p1, "array", call=call)
    except Exception: base = []
    have = [c.get("t") for c in base if isinstance(c, dict) and c.get("t")]
    p2 = (f"Отзывы о товаре и список уже найденных тем {kind}. Найди ВАЖНЫЕ ПРОПУЩЕННЫЕ темы (есть в отзывах, но нет в списке). "
          f"УЖЕ НАЙДЕНО: {json.dumps(have, ensure_ascii=False)}. "
          'Верни СТРОГО JSON-массив ТОЛЬКО пропущенных: [{"t":"тема","desc":"одним предложением"}]. Если всё найдено — []. '
          f"ОТЗЫВЫ: {json.dumps(sample, ensure_ascii=False)}")
    try: extra = _ygpt_json(p2, "array", call=call)
    except Exception: extra = []
    seen = set(); out = []
    for c in list(base) + list(extra or []):
        if not isinstance(c, dict) or not c.get("t"): continue
        key = frozenset(_stems(c["t"]))
        if key and key in seen: continue
        if key: seen.add(key)
        out.append({"t": c.get("t"), "desc": c.get("desc") or ""})
    return out

def ygpt_analyze(data, call=None):
    call = call or _ygpt
    """ОСНОВНОЙ анализ на YandexGPT. Возвращает ту же структуру, что раньше возвращал claude_analyze
    (ca/category/complaints/praise/gaps/ideal/niche_terms/wordstat_terms/questions_analysis),
    поэтому _enforce_scale и вся цепочка ниже работают без изменений."""
    questions = data.get("questions") or []
    q_s = [{"q": (x.get("t") or "")[:300], "ans": bool(x.get("a"))} for x in questions[:40] if x.get("t")]
    q_total = len(q_s)
    revs = data.get("reviews") or []
    revs_month = _recent_reviews(revs, 30)
    total = data.get("reviews_total") or len(revs) or 1
    def _jt(r, neg=False):
        s = r.get("t", "") or ""
        if neg and r.get("m"): s += " | минусы: " + r["m"]
        if (not neg) and r.get("p"): s += " | " + r["p"]
        return s
    neg = [_jt(r, True) for r in revs if (r.get("s") or 5) <= 3 and (r.get("t") or r.get("m"))]
    pos = [_jt(r) for r in revs if (r.get("s") or 0) >= 4 and (r.get("t") or r.get("p"))]
    neg_month = [_jt(r, True) for r in revs_month if (r.get("s") or 5) <= 3]
    neg_s = [x[:300] for x in neg[:80]]; pos_s = [x[:250] for x in pos[:80]]
    name = data.get("name") or ""
    descr = (data.get("description") or "")[:1500]

    # Мета-запрос: аудитория, категория, обещания продавца, слова ниши (для MPStats), слова Вордстата, анализ вопросов.
    meta_prompt = f"""Ты аналитик маркетплейсов. По товару ниже верни СТРОГО валидный JSON (без markdown):
ТОВАР: {name}
ОПИСАНИЕ ПРОДАВЦА: {descr}
ВОПРОСЫ ПОКУПАТЕЛЕЙ (что спрашивают до покупки): {json.dumps(q_s, ensure_ascii=False)}
УЖЕ ИСПОЛЬЗУЕМЫЕ КАТЕГОРИИ ДАШБОРДА: {json.dumps(_existing_categories(), ensure_ascii=False)}
Схема:
{{"ca":"кто покупает, зачем и КАК использует (включая нестандартные сценарии — напр. разводят концентрат как обычный ополаскиватель), что в товаре ценят; 2-3 ёмких предложения",
"category":"короткая категория товара 2-4 слова (переиспользуй подходящую из списка дословно, иначе придумай в том же стиле)",
"seller_claims":["что продавец обещает в карточке, 4-6 пунктов"],
"niche_label":"тип товара как его ищет покупатель, 2-5 слов",
"niche_include_type":["слова ФОРМЫ товара корнями: салфет/жидкост/спрей/гел/паст/крем…"],
"niche_include_context":["слова НАЗНАЧЕНИЯ корнями: зуб/десен/ирригатор/минет/похудени…"],
"niche_exclude":["слова ДРУГИХ смежных типов товара"],
"niche_aud_exclude":["слова ЧУЖОЙ аудитории под этот товар (детский→убрать животных/18+; 18+→убрать детское)"],
"wordstat_phrase":"тип товара чистой фразой в именительном падеже, без бренда/фасовки",
"wordstat_adjacent":["смежный тип 1","смежный тип 2","смежный тип 3"],
"questions_analysis":{{"topics":[{{"t":"тема вопроса","desc":"что хотят узнать"}}],"card_gaps":["что добавить в карточку, раз об этом спрашивают"]}} }}
Если вопросов нет — questions_analysis: null. Без воды, только по этому товару."""

    # Gemini (бесплатный) бьёт лимит запросов/мин при залпе — у него запросы ПО ОЧЕРЕДИ (1 поток);
    # у YandexGPT лимит выше — параллельно (3 потока), быстрее.
    _workers = 1 if call is _gemini else 3
    import concurrent.futures as _cf
    with _cf.ThreadPoolExecutor(max_workers=_workers) as ex:
        f_comp = ex.submit(_ygpt_themes, "жалоб", name, neg_s, call)
        f_prai = ex.submit(_ygpt_themes, "похвалы", name, pos_s, call)
        f_meta = ex.submit(_ygpt_json, meta_prompt, "object", 3, "8000", 0.3, call)
        try: complaints = f_comp.result()
        except Exception: complaints = []
        try: praise = f_prai.result()
        except Exception: praise = []
        meta = f_meta.result()   # если мета упала (напр. 403) — исключение проброс -> карточка НЕ публикуется гнилой

    # gaps + ideal — на основе найденных тем жалоб/похвалы и описания продавца.
    comp_titles = [c.get("t") for c in complaints if c.get("t")]
    gi_prompt = f"""Ты аналитик маркетплейсов. По товару «{name}» верни СТРОГО JSON (без markdown).
ОПИСАНИЕ ПРОДАВЦА: {descr}
ТЕМЫ ЖАЛОБ (из отзывов): {json.dumps(comp_titles, ensure_ascii=False)}
ТЕМЫ ПОХВАЛЫ (сильные стороны): {json.dumps([p.get('t') for p in praise if p.get('t')], ensure_ascii=False)}
ВОПРОСЫ ПОКУПАТЕЛЕЙ ДО ПОКУПКИ (что непонятно из карточки): {json.dumps([x.get('q') for x in q_s], ensure_ascii=False)}
Схема:
{{"gaps":[{{"claim":"что заявлено в карточке","reality":"что по отзывам на деле"}}],
"ideal":[{{"text":"конкретная применимая рекомендация как улучшить товар ИЛИ карточку","scope":"recipe (меняет состав/вкус/материал) или fix (упаковка/инфографика/позиционирование/контроль качества/доп-SKU)","based_on":["тема жалобы ИЛИ вопрос, на котором основан пункт, или пусто"]}}]}}
ОБЯЗАТЕЛЬНО дай НЕ МЕНЬШЕ 5-7 пунктов ideal — это ЖЁСТКОЕ требование, меньше 5 возвращать НЕЛЬЗЯ.
ВАЖНО: даже если товар хвалят и менять состав НЕ нужно — всё равно дай 5-7 улучшений КАРТОЧКИ и маркетинга (scope:"fix"), а НЕ отписку «менять нечего». Источники пунктов:
— закрыть КАЖДЫЙ вопрос покупателей инфографикой/текстом в карточке (раз спрашивают — в карточке этого не хватает);
— усилить подачу сильных сторон из похвалы (вынести на фото/в заголовок бейджами и цифрами из отзывов);
— снять возражения из жалоб;
— доп-SKU/наборы/форматы, если уместно.
Каждый пункт — конкретное действие (какой бейдж, какая инфографика, что в описании), коротко и по делу."""
    try: gi = _ygpt_json(gi_prompt, "object", 3, call=call)
    except Exception: gi = {}

    raw = {"ca": meta.get("ca", ""), "category": meta.get("category", ""),
           "seller_claims": meta.get("seller_claims") or [],
           "praise": praise, "complaints": complaints,
           "gaps": gi.get("gaps") or [], "ideal": gi.get("ideal") or []}
    result = _enforce_scale(raw, total, neg_month, neg, pos)
    qa = meta.get("questions_analysis")
    if isinstance(qa, dict): qa.pop("summary", None)
    if qa and (qa.get("topics") or qa.get("card_gaps")):
        result["questions_analysis"] = qa; result["questions_total"] = q_total
    result["niche_terms"] = {"label": meta.get("niche_label"),
                             "include_type": meta.get("niche_include_type") or [],
                             "include_context": meta.get("niche_include_context") or [],
                             "exclude": meta.get("niche_exclude") or [], "aud_exclude": meta.get("niche_aud_exclude") or []}
    result["wordstat_terms"] = {"phrase": (meta.get("wordstat_phrase") or "").strip(),
                                "adjacent": meta.get("wordstat_adjacent") or []}
    return result

def gemini_analyze(data):
    # Gemini — СИЛЬНАЯ модель: весь разбор ОДНИМ цельным запросом (единый промпт Claude), а НЕ
    # мультипроходом ygpt (тот слал 6 тяжёлых запросов и валил бесплатный лимит токенов/мин -> 429).
    # _gemini внутри сам перебирает модели на 429/503. attempts=3 — на тяжёлых карточках Gemini
    # быстро сдаётся (не крутит 6 раз), и подхват YandexGPT случается без долгого простоя.
    return claude_analyze(data, fetch=_gemini, attempts=3)

def _dify_gpt(prompt, maxt="16000", temp=0.2, t=240):
    """GPT через наш self-hosted Dify (app-passthrough: промпт -> GPT -> текст). headless, РФ-сервер.
    Сигнатура как у _gemini (prompt,maxt,temp,t), чтобы работать через общий claude_analyze(fetch=...)."""
    body = json.dumps({"inputs": {"prompt": prompt}, "response_mode": "blocking", "user": "asfarm-analiz"}).encode()
    r = get(DIFY_URL + "/workflows/run",
            hdr={"Authorization": "Bearer " + DIFY_KEY, "Content-Type": "application/json"},
            data=body, t=240)
    d = json.loads(r)
    st = (d.get("data") or {}).get("status")
    if st != "succeeded":
        raise RuntimeError("dify status=" + str(st) + " " + str((d.get("data") or {}).get("error") or "")[:150])
    return ((d.get("data") or {}).get("outputs") or {}).get("text") or ""

def dify_analyze(data):
    # тот же единый промпт, что у Claude/Gemini (claude_analyze), но движок = GPT в Dify,
    # и выборка отзывов поднята до DIFY_REVIEW_CAP (вместо 400). Структура ответа идентична,
    # поэтому вся обвязка (MPStats/Wordstat/дашборд) работает без изменений.
    return claude_analyze(data, fetch=_dify_gpt, attempts=4, rev_cap=DIFY_REVIEW_CAP)

def run_analysis(data):
    """Пробуем движки по очереди, пока хоть один не отдаст валидный разбор:
    YandexGPT -> Gemini -> Claude. Возвращает (результат, имя_движка). Если ВСЕ упали — raise
    с перечислением причин (их увидит владелец в личке). Гнилой/пустой результат НЕ принимаем."""
    # Порядок (владелец 2026-11-04): Claude ПЕРВЫМ (он эталон качества; пока заблокирован верификацией —
    # мгновенно сдаётся на 403 за долю секунды и уходит дальше; КАК ТОЛЬКО разблокируется — авто-станет
    # основным) -> Gemini (беспл.) -> Cloudflare (беспл.) -> YandexGPT (платный бэкстоп, ~3-8₽, гарантия
    # что анализ пройдёт). Так дёшево на лёгких и НИЧЕГО не отваливается.
    chain = []
    if DIFY_KEY and DIFY_URL: chain.append(("Dify-GPT", dify_analyze))   # №1 если настроен (стабильный GPT, РФ)
    if ANTHROPIC_KEY: chain.append(("Claude", claude_analyze))
    if GEMINI_KEY: chain.append(("Gemini", gemini_analyze))
    if CF_AI_TOKEN and CF_AI_ACCOUNT: chain.append(("Cloudflare", cloudflare_analyze))
    if YGPT_KEY: chain.append(("YandexGPT", lambda d: ygpt_analyze(d, call=_ygpt)))
    errs = []
    for nm, fn in chain:
        try:
            r = fn(data)
            # приёмка: должны быть основные поля (иначе движок отдал дыру)
            if r and r.get("ca") and r.get("category") and (r.get("complaints") is not None):
                print(f"анализ: сработал {nm}")
                return r, nm
            errs.append(f"{nm}: пустой/неполный результат")
        except Exception as e:
            errs.append(f"{nm}: {repr(e)[:120]}")
            print(f"анализ: {nm} упал — {repr(e)[:150]}")
    raise RuntimeError("все движки ИИ недоступны -> " + " | ".join(errs))


def claude_analyze(data, fetch=None, attempts=None, rev_cap=400):
    # fetch=None -> движок Claude (Anthropic). fetch=функция(prompt,maxt,temp,t)->текст -> любой
    # ДРУГОЙ сильный движок (Gemini) тем же ЕДИНЫМ промптом (1 запрос, а не мультипроход на 6).
    # attempts: сколько попыток до сдачи (у Gemini меньше -> быстро уступает Яндексу на тяжёлых).
    # Вопросы покупателей к товару (если собраны) — тексты вопросов (+ ответ продавца, если есть).
    questions = data.get("questions") or []
    q_s = [{"q": (x.get("t") or "")[:300], "ans": bool(x.get("a"))} for x in questions[:40] if x.get("t")]
    q_total = len(q_s)  # число вопросов ПО ЭТОМУ товару (не пул склейки) — честная плашка
    revs = data.get("reviews") or []  # анализируем ВСЕ собранные отзывы, не только последний месяц
    revs_month = _recent_reviews(revs, 30)  # ТОЛЬКО для порога значимости темы (10+ за месяц), не для анализа
    total = data.get("reviews_total") or len(revs) or 1
    pos = [(r.get("t") or r.get("p") or "") for r in revs if (r.get("s") in (5, 4)) and (r.get("t") or r.get("p"))]
    neg = [(str(r.get("s")) + "★ " + ((r.get("t") or "") + " " + (r.get("m") or "")).strip())
           for r in revs if r.get("s") and r.get("s") <= 3 and (r.get("t") or r.get("m"))]
    neg_month = [(str(r.get("s")) + "★ " + ((r.get("t") or "") + " " + (r.get("m") or "")).strip())
                 for r in revs_month if r.get("s") and r.get("s") <= 3 and (r.get("t") or r.get("m"))]
    # В ПРОМПТ ИИ уходит крупная выборка (чтобы запрос на 1000+ отзывов не раздулся), а ЧИСЛА
    # (сколько жалоб/похвал по теме) код считает ниже по ВСЕМ отзывам (_enforce_scale) — поэтому
    # выборка не занижает цифры (владелец, 23.10.2026: «1000 отзывов — все обрабатывать»).
    PROMPT_CAP = rev_cap
    # выборка тем в промпт поднята до rev_cap (GPT тянет больше), + страховка от раздувания:
    # обрезаем очень длинные тексты и общий объём, чтобы не вылезти за контекст модели. Числа жалоб
    # всё равно считаются по ВСЕМ отзывам ниже (_enforce_scale), выборка влияет лишь на полноту ТЕМ.
    pos_s = [x[:500] for x in pos[:PROMPT_CAP]]
    neg_s = [x[:600] for x in neg[:PROMPT_CAP]]
    def _budget(lst, cap):
        out = []; tot = 0
        for x in lst:
            tot += len(x) + 2
            if tot > cap: break
            out.append(x)
        return out
    neg_s = _budget(neg_s, 240000); pos_s = _budget(pos_s, 120000)
    prompt = f"""Ты маркетинговый аналитик маркетплейсов. Разбери карточку конкурента ТОЛЬКО по фактам ниже. Без воды, без «возможно». Будь ИСЧЕРПЫВАЮЩИМ: охвати ВСЕ реально разные темы жалоб (а не только 1-2 главные) и дай МИНИМУМ 5-7 пунктов в "ideal" (упаковка, инфографика, позиционирование, контроль качества, доп-SKU и т.д.). По умолчанию формулируй подробно и по сути. НО если тем получается ОЧЕНЬ много — сжимай каждую до одного ёмкого предложения, чтобы разбор оставался читаемым, НЕ теряя ни одной темы (лучше много коротких точных пунктов, чем простыня).

🚫 ЖЕЛЕЗНОЕ ПРАВИЛО ТОЧНОСТИ (ошибка тут бьёт по прибыли компании, недопустима):
1. Анализируй ТОЛЬКО этот товар «{data.get('name')}». На маркетплейсах под одной карточкой бывают РАЗНЫЕ варианты (вкусы/фасовки/цвета) с ОБЩИМИ отзывами. Если отзыв явно про ДРУГОЙ вариант (например, в отзыве сказано «без вкуса», а анализируемый товар — с бананом; или размер/фасовка не тот) — ЭТОТ ОТЗЫВ ИГНОРИРУЙ, не вписывай его в жалобы/похвалу этого товара.
2. НИКОГДА не приписывай товару свойство/вкус/характеристику, которых у него нет. Вывод вроде «без вкуса, как указано в описании» для товара СО ВКУСОМ банана — грубая ложь, так писать ЗАПРЕЩЕНО. Сверяйся с названием и описанием товара выше.
3. ПЕРЕД тем как выдать ответ — перечитай каждый пункт complaints/praise/gaps/ideal и проверь: он точно про ЭТОТ товар и НЕ противоречит его названию/вкусу/описанию? Если противоречит или сомнительно — убери пункт. Лучше меньше пунктов, но все верные.

🔎 ОСОБО ВАЖНО ДЛЯ ЖАЛОБ — читай ВСЕ отзывы, включая 5★ и хвалебные: недостатки часто прячутся ВНУТРИ положительных отзывов как оговорки («классный, НО красит губы/раковину», «всё супер, жаль нет инструкции», «отлично, правда пачкает руки», «хорошо, но флакон маленький»). Такие оговорки — ЭТО ЖАЛОБЫ, выписывай их в "complaints", даже если отзыв в целом хвалебный и стоит 5★. НЕ пиши «жалоб нет», если в тексте (включая позитивные отзывы) встречаются повторяющиеся минусы/неудобства/претензии. Пропустить реальную жалобу, спрятанную в хорошем отзыве — грубая ошибка: именно эти «мелочи» показывают, что улучшить.
В "complaints" и "praise" поле "desc" — качественное описание по сути (что именно пишут покупатели, какие слова используют, в каких ситуациях): по умолчанию 1-2 предложения с конкретикой; если тем ОЧЕНЬ много — сжимай до одного ёмкого предложения. БЕЗ воды, повторов и перечисления синонимов, НЕ фраза в 3 слова. БЕЗ чисел и слов вроде "несколько"/"много" (числа посчитает код отдельно, не придумывай их).
ОБЪЕДИНЯЙ близкие по смыслу темы в ОДНУ (не дроби «коробка мятая» и «упаковка помялась» на две; «вкус» / «вкус не очень» / «неприятный вкус» / «горький вкус» / «послевкусие» — это ОДНА тема «неприятный вкус/послевкусие», а НЕ пять) — тем должно быть столько, сколько реально РАЗНЫХ проблем. 🔴 КРИТИЧНО: НЕ формулируй тему из одного общего слова («вкус», «запах», «цена», «доставка») — всегда КОНКРЕТНО («неприятный вкус/горечь», «слабо выраженный запах»), иначе код посчитает число жалоб неверно (слово-одиночка ловит и похвалу → завышенные цифры). Это правило действует и для "complaints", и для "praise".
🔎 ОСОБО ВАЖНО ДЛЯ ПЛЮСОВ — выпиши ВСЕ реально разные сильные стороны, включая менее частые и специфичные (например «не окрашивает прибор/посуду», «не вызывает аллергии», «удобный дозатор-колпачок», «подходит для брекетов», «отбеливает»), а не только 4-5 самых популярных. Пропустить реальный плюс — такая же ошибка, как пропустить жалобу: плюсы нужны, чтобы знать, что выносить на карточку бейджами.
Для "ideal" — у каждого пункта укажи "scope": "recipe" (меняет состав/рецептуру/вкус/материал/текстуру товара) или "fix" (упаковка/инфографика/позиционирование/контроль качества/доп-SKU — без изменения продукта), и "based_on" — список тем жалоб (t), на которых основан пункт (пустой список для общей рекомендации). ВСЕГДА давай несколько "fix"-пунктов, даже если явных жалоб мало — по сильным сторонам/позиционированию/расширению тоже есть что сказать.

ТОВАР: {data.get('name')}
ПЛОЩАДКА: {data.get('platform')}
РЕЙТИНГ: {data.get('rating')} | ВСЕГО ОТЗЫВОВ: {total}
СОСТАВ: {data.get('sostav')}
ОПИСАНИЕ ПРОДАВЦА: {(data.get('description') or '')[:1500]}
ПОХВАЛА ИЗ ОТЗЫВОВ (выборка {len(pos_s)} из {len(pos)}): {json.dumps(pos_s, ensure_ascii=False)}
ЖАЛОБЫ ИЗ ОТЗЫВОВ (выборка {len(neg_s)} из всего {len(neg)} — темы бери отсюда, числа посчитаются по всем): {json.dumps(neg_s, ensure_ascii=False)}
ВОПРОСЫ ПОКУПАТЕЛЕЙ К ТОВАРУ (что спрашивают ДО покупки, всего {q_total}; это НЕ отзывы — это то, чего человеку НЕ ХВАТИЛО в карточке, чтобы решиться): {json.dumps(q_s, ensure_ascii=False)}

УЖЕ ИСПОЛЬЗУЕМЫЕ НА ДАШБОРДЕ КАТЕГОРИИ: {json.dumps(_existing_categories(), ensure_ascii=False)}
Для поля "category" — если товар подходит под одну из них, используй ЕЁ ДОСЛОВНО (не создавай почти-дубль с другой формулировкой). Если не подходит ни одна — придумай новую короткую категорию в том же стиле (2-4 слова, по-русски, тип товара как его понял бы покупатель — напр. "Интимная гигиена", "Детские денталы", "Жидкость для ирригатора", "Подгузники").

НИША ДЛЯ АНАЛИЗА КОНКУРЕНТОВ (для поиска прямых конкурентов того же ТИПА товара в MPStats):
- "niche_label" — короткое название ниши этого товара (как его ищет покупатель), напр. "Детские салфетки для чистки зубов", "Жидкость для ирригатора", "Оральный спрей 18+".
- Слова давай КОРНЯМИ (без окончаний), чтобы ловить все формы: «салфет» (ловит салфетки/салфеток), «гел» (гель/гели/гелевый), «зуб», «дентал». Не полными словами с мягким знаком/окончанием.
- "niche_include_type" — слова ФОРМЫ товара (щедро, все синонимы формы, корнями): салфет/платочк/вайпс/жидкост/спрей/гел/крем/паст/набор… Напр. для дентал-салфеток: ["салфет","платочк","напальчник","вайпс"]; для жидкости ирригатора: ["жидкост","раствор","концентрат","ополаскиват"].
- "niche_include_context" — слова НАЗНАЧЕНИЯ/для чего товар: зуб/десен/дентал/ксилит/прорезыв/кариес (дентал-салфетки); ирригатор (жидкость); минет/оральн/18+ (интим-спрей); похудение/криолиполиз (крио). Конкурент = в названии есть слово ФОРМЫ И слово НАЗНАЧЕНИЯ (И, не ИЛИ — иначе «салфет» поймает все детские салфетки). Если товар однозначен одной формой — можно оставить context пустым [].
- "niche_exclude" — слова смежных, но ДРУГИХ типов товара (напр. для салфеток: ["ополаскиват","паста","щётк","ёршик","нить","ирригатор","спрей"]).
- "niche_aud_exclude" — слова ЧУЖОЙ АУДИТОРИИ, которую надо выкинуть под аудиторию ЭТОГО товара. Детский товар → убрать животных и взрослых: ["собак","кошек","животн","питом","ветеринар","для взрослых","18+","интим","для рук","для лица"]. Взрослый/18+ товар → убрать детское: ["детск","малыш","ребен","0+","с рождения"]. Товар для животных → убрать людей. Выбирай по аудитории ИМЕННО этого товара.

Верни СТРОГО валидный JSON, без markdown-обрамления, по схеме:
{{"ca":"кто покупает, зачем и КАК использует (включая нестандартные сценарии — напр. разводят концентрат как обычный ополаскиватель), что в товаре ценят; 2-3 ёмких предложения",
"category":"короткая категория товара, 2-4 слова",
"niche_label":"название ниши, 2-5 слов",
"niche_include_type":["слова формы товара, щедро"],
"niche_include_context":["слова назначения/для чего"],
"niche_exclude":["слова других смежных типов"],
"niche_aud_exclude":["слова чужой аудитории под этот товар"],
"seller_claims":["что продавец обещает в карточке, 4-6 пунктов"],
"praise":[{{"t":"тема простыми словами","desc":"подробно, с конкретикой, БЕЗ чисел"}}],
"complaints":[{{"t":"тема жалобы простыми словами","desc":"подробно, с конкретикой, БЕЗ чисел"}}],
"gaps":[{{"claim":"что заявлено","reality":"что по отзывам на деле"}}],
"ideal":[{{"text":"КОНКРЕТНАЯ применимая рекомендация С ДЕТАЛЯМИ (что именно: мерный колпачок на флакон, инфографика с пропорциями разведения, предупреждение о составе/сроке применения, доп-SKU меньшего объёма, фото/видео до-после с QR) — НЕ общая фраза вроде «улучшить контроль качества»","scope":"recipe или fix","based_on":["тема1"]}}],
"questions_analysis":{{"topics":[{{"t":"тема вопроса простыми словами","desc":"что именно хотят узнать, с конкретикой"}}],"card_gaps":["что добавить/прояснить в карточке (описание, инфографика, характеристики), раз об этом спрашивают"]}},
"wordstat_phrase":"тип товара чистой фразой в именительном падеже, без бренда/фасовки",
"wordstat_adjacent":["смежный тип 1","смежный тип 2","смежный тип 3"]}}
Если вопросов нет (список ВОПРОСЫ пуст) — верни "questions_analysis": null. Анализируй вопросы ТОЛЬКО по этому товару (то же правило точности, что и для отзывов).
НЕ пиши обобщающих оценок и выводов (никаких «покупатели массово спрашивают», «это говорит о критическом пробеле» и т.п.) — только фактические темы вопросов и конкретно что добавить в карточку. Без драматизации и воды.

Ещё два поля для анализа спроса в Вордстате (поисковые запросы Яндекса):
- "wordstat_phrase" — ТИП товара как его РЕАЛЬНО ищут в поиске: короткая чистая фраза в ИМЕНИТЕЛЬНОМ падеже, БЕЗ бренда, БЕЗ фасовки/числа штук/объёма, без лишних слов, грамматически ровно (правильные окончания, не коряво). Это НЕ широкая ниша/категория. Примеры: «жидкость для ирригатора», «детские салфетки для зубов», «крем от натоптышей», «оральный спрей». Бери подсказку из НАЗВАНИЯ товара, убери лишнее.
- "wordstat_adjacent" — ровно 3 СМЕЖНЫХ типа товара, по которым ищут похожее/сопутствующее (тоже чистые фразы в именительном, без бренда/фасовки). Напр. для жидкости ирригатора: ["ополаскиватель для рта","таблетки для ирригатора","ирригатор полости рта"]."""
    # Ретраи: ИИ — ЕДИНСТВЕННЫЙ источник выводов (универсальный для любого товара, не только нашей ниши).
    # Если сбойнуло один раз (сеть/лимит) — пробуем ещё, вместо того чтобы тихо откатываться на
    # фальшивый нишевой fallback (владелец, 2026-10-22: "зашитые УТП" недопустимы для любого товара).
    #
    # КОРЕНЬ прежнего бага: max_tokens был мал -> ответ ИИ обрывался на середине JSON -> парсинг падал.
    # Чтобы это НЕ повторилось ни для какого товара (у разных товаров разный объём описания/отзывов,
    # фиксированное число токенов рано или поздно снова окажется мало) — проверяем ЯВНЫЙ сигнал API
    # stop_reason=="max_tokens" (100% надёжный признак обрезки, не гадание по тексту ошибки) и, если он
    # есть, САМИ удваиваем лимит на следующей попытке — лимит подстраивается под любой товар автоматически.
    last_err = None
    ATTEMPTS = attempts if attempts else 6
    cur_max_tokens = 12000
    eng = "gemini" if fetch is not None else "claude"
    for attempt in range(ATTEMPTS):
        try:
            if fetch is not None:
                # Внешний движок (Gemini) — ОДИН запрос; _gemini сам перебирает модели на 429/503.
                txt = fetch(prompt, maxt=str(cur_max_tokens), temp=0.2, t=120)
            else:
                body = json.dumps({"model": "claude-sonnet-4-5-20250929", "max_tokens": cur_max_tokens,
                                    "messages": [{"role": "user", "content": prompt}]}).encode()
                r = get("https://api.anthropic.com/v1/messages",
                        hdr={"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01", "Content-Type": "application/json"},
                        data=body, t=300)  # 300с: на 1000+ отзывов генерация ответа дольше 90с (был таймаут → 10 ретраев → падение)
                resp = json.loads(r)
                if resp.get("stop_reason") == "max_tokens":
                    cur_max_tokens = min(cur_max_tokens * 2, 32000)
                    raise RuntimeError(f"ответ обрезан по лимиту токенов, увеличиваю до {cur_max_tokens} и повторяю")
                txt = resp["content"][0]["text"]
            txt = re.sub(r"^```json|```$", "", txt.strip(), flags=re.M).strip()
            m = re.search(r"\{.*\}", txt, re.S)
            if not m: raise ValueError("no json в ответе модели")
            raw = json.loads(m.group(0))
            break
        except Exception as e:
            last_err = e; er = repr(e)
            # 403/401/верификация — это доступ/блокировка, повтор НЕ поможет: сразу наружу (к след. движку).
            # Для Claude (fetch=None) это критично: пока Anthropic заблокирован верификацией (403), он
            # МГНОВЕННО сдаётся (1 попытка, без минуты повторов) и цепочка идёт на Gemini. А как только
            # верификация пройдёт — Claude отработает нормально и станет основным (он стоит первым).
            # raise (не break!): пробрасываем ошибку в run_analysis -> тот берёт следующий движок.
            # (break тут вёл к падению: после него код лез к несобранному raw.)
            if any(w in er for w in ("403", "401", "PermissionDenied", "Forbidden", "verification")): raise
            # нет/обрезан JSON — на след. попытке даём больше токенов
            if any(w in er for w in ("no json", "Expecting value", "Extra data", "Unterminated")):
                cur_max_tokens = min(cur_max_tokens * 2, 32000)
            print(f"{eng}_analyze попытка {attempt+1}/{ATTEMPTS} (max_tokens={cur_max_tokens}): {repr(e)[:200]}")
            # 429/503/перегрузка — ждём дольше (лимит/минуту сбросится), иначе короткая пауза
            if attempt < ATTEMPTS - 1: time.sleep(20 if any(w in er for w in ("429", "503", "Unavailable", "overload")) else 8)
    else:
        raise RuntimeError(f"{eng}_analyze: все {ATTEMPTS} попыток провалились: {repr(last_err)[:200]}")

    # ДОП-ПРОХОД ПО НЕГАТИВУ (для бесплатных движков Gemini/Cloudflare — они слабее в ловле жалоб,
    # спрятанных внутри 5★-отзывов; Claude ловит их в основном проходе). ДВА запроса:
    # проход 1 — вытащить минусы; проход 2 (критик) — «что ещё пропущено?». Как перечитывание человеком.
    if fetch is not None:
        try:
            allrev = (neg_s or []) + (pos_s or [])
            if allrev:
                def _draw_json(pr):
                    tx = fetch(pr, maxt="4000", temp=0.2, t=70)  # короткий таймаут — не вешаем прогон
                    tx = re.sub(r"^```json|```$", "", tx.strip(), flags=re.M).strip()
                    mm = re.search(r"\[.*\]", tx, re.S)
                    rr = json.loads(mm.group(0)) if mm else []
                    return rr if isinstance(rr, list) else []
                revs_json = json.dumps(allrev, ensure_ascii=False)
                p1 = (f"Товар: «{data.get('name')}». Из отзывов ниже выпиши КАЖДЫЙ упомянутый НЕДОСТАТОК/"
                      "минус/претензию/неудобство — ОБЯЗАТЕЛЬНО включая оговорки ВНУТРИ хвалебных 5★-отзывов "
                      "(«классный, НО красит губы», «всё супер, жаль нет инструкции», «отлично, правда пачкает руки», "
                      "«хорошо, но флакон маленький»). Эти оговорки — ЭТО ЖАЛОБЫ. Анализируй ТОЛЬКО этот товар "
                      "(отзывы явно про другой вариант/вкус игнорируй). "
                      'Верни СТРОГО JSON-массив: [{"t":"тема минуса коротко","desc":"суть одним предложением, без чисел"}]. '
                      "Если во ВСЕХ отзывах реально ни одного минуса нет — верни []. "
                      f"ОТЗЫВЫ: {revs_json}")
                extra = _draw_json(p1)
                # ПРОХОД 2 (критик пропущенного) — добираем то, что проход 1 не заметил. Запускаем
                # ТОЛЬКО если проход 1 нашёл мало (<3): если уже много — не тратим лишний запрос/время.
                if len(extra) < 3:
                    have_t = [c.get("t") for c in extra if isinstance(c, dict) and c.get("t")]
                    p2 = (f"Отзывы о товаре «{data.get('name')}» и список уже найденных минусов. Найди ВАЖНЫЕ ПРОПУЩЕННЫЕ "
                          "минусы/неудобства/претензии, которые ЕСТЬ в отзывах (в т.ч. спрятанные в 5★-оговорках), но НЕТ в "
                          f"списке. УЖЕ НАЙДЕНО: {json.dumps(have_t, ensure_ascii=False)}. "
                          'Верни СТРОГО JSON-массив ТОЛЬКО пропущенных: [{"t":"тема","desc":"одним предложением"}]. Если всё найдено — []. '
                          f"ОТЗЫВЫ: {revs_json}")
                    try: extra = list(extra) + _draw_json(p2)
                    except Exception as _e2: print("критик-проход пропущен:", repr(_e2)[:100])
                if isinstance(extra, list) and extra:
                    # убираем заглушки «жалоб нет» из основного прохода и домешиваем найденные минусы
                    def _ph(t): return bool(re.search(r"не выявл|жалоб нет|нет жалоб|нет явных|отсутств|не обнаруж", (t or "").lower()))
                    have = [c for c in (raw.get("complaints") or []) if isinstance(c, dict) and c.get("t") and not _ph(c["t"])]
                    seen = set()
                    for c in have:
                        k = frozenset(_stems(c["t"]))
                        if k: seen.add(k)
                    for c in extra:
                        if not isinstance(c, dict) or not c.get("t"): continue
                        k = frozenset(_stems(c["t"]))
                        if k and k in seen: continue
                        if k: seen.add(k)
                        have.append({"t": c.get("t"), "desc": c.get("desc") or ""})
                    raw["complaints"] = have
        except Exception as _e:
            print("доп-проход по негативу пропущен:", repr(_e)[:120])

    # Смысловой merge-проход (ПОСЛЕ доп-прохода, на ФИНАЛЬНОМ списке жалоб): та же модель группирует
    # одинаковые по смыслу темы в одну — общее для ЛЮБОЙ ниши, без словарей. Сбой не ломает разбор.
    if fetch is not None and raw.get("complaints"):
        try:
            raw["complaints"] = _semantic_merge(raw["complaints"], lambda p: fetch(p, maxt="2000", temp=0, t=90))
        except Exception as _e:
            print("semantic merge skip:", repr(_e)[:120])

    # Значимость темы (10+ за месяц) считаем ТОЛЬКО кодом. Полный текст жалоб/похвал (вся история)
    # идёт на подсчёт реального числа для КАЖДОЙ темы — она всегда попадает в вывод явным числом.
    result = _enforce_scale(raw, total, neg_month, neg, pos)
    # Слова ниши от ИИ (для MPStats-разделов). Внутреннее поле — process_one его вынимает (pop),
    # в итоговую карточку дашборда НЕ попадает.
    # Анализ вопросов (если были вопросы) — отдельным разделом на дашборде.
    qa = raw.get("questions_analysis")
    if isinstance(qa, dict):
        qa.pop("summary", None)  # обобщающее резюме не пишем (владелец: убрать такие выводы везде)
    if qa and (qa.get("topics") or qa.get("card_gaps")):
        result["questions_analysis"] = qa
        result["questions_total"] = q_total
    result["niche_terms"] = {"label": raw.get("niche_label"),
                             "include_type": raw.get("niche_include_type") or [],
                             "include_context": raw.get("niche_include_context") or [],
                             "exclude": raw.get("niche_exclude") or [], "aud_exclude": raw.get("niche_aud_exclude") or []}
    result["wordstat_terms"] = {"phrase": (raw.get("wordstat_phrase") or "").strip(),
                                "adjacent": raw.get("wordstat_adjacent") or []}
    return result

def _enforce_scale(raw, total, neg_month_texts, neg_all_texts, pos_texts=None):
    """Код, не ИИ, решает всё, что касается чисел и допустимости менять продукт:
    - для каждой темы жалобы считаем РЕАЛЬНОЕ число (всего и за месяц) и ВСЕГДА пишем его явно;
    - recipe-level правки (менять вкус/состав/материал) допускаем только для тем с 10+ жалоб за месяц;
    - темы с 4-9 жалобами за месяц получают программно собранную пометку «на заметку» с точным числом;
    - темы <4 за месяц — слишком мало, из рекомендаций исключаем (но из complaints не убираем,
      если по ВСЕЙ истории накопилось заметное число — информативность важнее)."""
    complaints = _dedup_complaints(raw.get("complaints") or [])   # склейка дублей тем жалоб
    sig = {}; levels = {}; counts_all = {}; counts_month = {}
    kept_complaints = []
    # Жалобы-оговорки часто внутри 5★-отзывов (напр. «красит губы», «нет инструкции») — поэтому
    # ОБЩЕЕ число упоминаний темы считаем по ВСЕМ отзывам (негатив + позитив), иначе такой минус
    # получал 0 и выбрасывался. Месячный счёт (для recipe-гейта) оставляем по негативу.
    # считаем тему по НЕГАТИВУ + только тем позитивным отзывам, где есть оговорка-минус («…, но …»),
    # чтобы чистая похвала аспекта (напр. «вкусный») НЕ раздувала число жалоб по этому аспекту.
    _pos_cue = [t for t in (pos_texts or []) if _NEG_CUE.search(t or "")]
    all_texts_for_count = (neg_all_texts or []) + _pos_cue
    for c in complaints:
        t = c.get("t") or ""
        c_all = _real_count(t, all_texts_for_count)
        c_month = _real_count(t, neg_month_texts)
        counts_all[t] = c_all; counts_month[t] = c_month
        lvl = _scale_level(c_month)
        levels[t] = lvl; sig[t] = (lvl == "significant")
        if c_all < 2 and c_month < 2:
            continue  # совсем единичный случай (1 раз) — шум, не информативно даже для списка
        desc = (c.get("desc") or c.get("n") or "").strip()
        c["n"] = f"{c_all} {_plural(c_all)} всего" + (f", {c_month} за последний месяц" if c_month and c_month != c_all else "") + (f" — {desc}" if desc else "")
        c.pop("desc", None); c.pop("count", None)
        kept_complaints.append(c)
    raw["complaints"] = kept_complaints or [{"t": "Явных жалоб не выявлено", "n": ""}]

    # Похвала — та же глубина: реальное число + подробное описание (владелец, 2026-10-22: "сейчас сжато").
    praise_out = []
    for p in (raw.get("praise") or []):
        if isinstance(p, str):
            praise_out.append(p); continue  # старый формат без t/desc — не ломаем
        t = p.get("t") or ""; desc = (p.get("desc") or "").strip()
        cnt = _real_count(t, pos_texts or []) if pos_texts is not None else 0
        line = (f"{cnt} {_plural(cnt, 'отзыв')}" if cnt >= 2 else "").strip()
        text = f"{t}" + (f" — {desc}" if desc else "")
        praise_out.append(f"{text} ({line})" if line else text)
    raw["praise"] = praise_out

    sig_stems = {t: _stems(t) for t, s in sig.items() if s}  # стемы ТОЛЬКО значимых тем

    def _justified(text, based_on):
        if any(sig.get(t) for t in (based_on or [])): return True
        item_stems = _stems(text)
        return any(item_stems & st for st in sig_stems.values())

    kept = []
    for item in (raw.get("ideal") or []):
        text = item if isinstance(item, str) else (item.get("text") or "")
        declared_scope = (item.get("scope") if isinstance(item, dict) else None) or ""
        based_on = (item.get("based_on") if isinstance(item, dict) else None) or []
        # НЕ доверяем заявленному scope "fix" — ИИ может так обойти гейт. Своя эвристика по тексту ИЛИ.
        is_recipe = (declared_scope == "recipe") or _looks_like_recipe_change(text)
        if is_recipe and not _justified(text, based_on):
            continue  # единичные жалобы — не повод менять продукт, вырезаем пункт
        kept.append(text)

    # финальный независимый проход: ещё раз режем по уже готовому тексту, без доверия к scope вообще —
    # перепроверка зашита в самой автоматизации, пока не сойдётся — наружу не уходит.
    final = []
    for text in kept:
        if _looks_like_recipe_change(text) and not _justified(text, []):
            continue
        final.append(text)

    # "НА ЗАМЕТКУ" — программно, не от ИИ: для тем с 4-9 жалобами за месяц, которых ещё нет
    # среди kept-рекомендаций, добавляем мягкий пункт с ТОЧНЫМ числом (владелец, 2026-10-22):
    # "если 4-9 отзывов на тему — тоже учитывай, но пиши сколько и что это единичные возражения".
    mentioned = set()
    for text in final:
        for t in levels:
            if _stems(t) & _stems(text): mentioned.add(t)
    for t, lvl in levels.items():
        if lvl == "minor" and t not in mentioned:
            cm = counts_month.get(t, 0); ca = counts_all.get(t, 0)
            final.append(f"На заметку: «{t.lower()}» — {cm} {_plural(cm)} за последний месяц"
                         f"{f' ({ca} за всё время)' if ca != cm else ''}. Это единичные возражения, "
                         f"менять продукт рано, но стоит последить за динамикой.")

    if not final:
        final = ["Товар в целом принимают хорошо — менять состав/рецептуру нет оснований; усилить подачу сильных сторон в карточке."]
    raw["ideal"] = final
    return raw

# ---------- Анализ СВОИМ кодом (правила) — запасной вариант, если ключ недоступен ----------
# Темы жалоб/похвал для ниши гигиены полости рта (салфетки/спреи/паста/ирригатор).
COMPLAINT_THEMES = [
    ("Салфетки сухие / мало пропитаны", ["сух", "не влажн", "мало пропит", "высыха", "подсохл"]),
    ("Несоответствие возраста (0+ на карточке vs ограничение на упаковке)", ["до 12 лет","с 12 лет","возраст","0+ а на","не для детей","не использовать детям"]),
    ("Тонкие / легко рвутся / нет текстуры", ["тонк","рвут","рвётся","порвал","гладк","без текстур","разлезаются"]),
    ("Вкус не подошёл ребёнку (горечь, отказ)", ["вкус","горьк","не понрав","рвотн","противн","невкус","не стал"]),
    ("Слабо снимает налёт / не очищает", ["не очища","не убира","налёт","налет","бесполезн","не чистит","не справ"]),
    ("Запах / сомнения в составе", ["запах","химоз","состав","сомнева","аллерг","покрасн"]),
    ("Брак фасовки: пустые саше / недостача / посторонние предметы", ["пуст","недосчит","не хватает","посторонн","брак","мусор","две штук"]),
    ("Дорого за количество/качество", ["дорог","цена","переплат","не стоит","деньги на ветер"]),
    ("Отбеливание не работает", ["не отбел","цвет зубов","не изменил","не бел"]),
]
PRAISE_THEMES = [
    ("Убирает налёт / реальный эффект", ["убира","очища","налёт","белые зуб","эффект","чист"]),
    ("Удобно в дорогу / вне дома", ["дорог","поездк","в гост","на работ","в кафе","с собой","путешеств"]),
    ("Ребёнку нравится / приучает к гигиене", ["нрав","ребён","малыш","охотно","приуч","дают чист","не психу"]),
    ("Свежесть дыхания", ["свеж","мят","ментол","дыхан"]),
    ("Безопасный состав / рекомендует стоматолог", ["состав","ксилит","безопас","стоматолог","гипоаллерг","натурал"]),
]
CLAIM_KEYWORDS = [
    ("Ксилит — защита от кариеса", ["ксилит","кариес"]),
    ("Для детей 0+ / с рождения", ["0+","с рождения","новорожд","малыш","молочн"]),
    ("Помогает при прорезывании зубов", ["прорезыван","резц","дёсн","десен"]),
    ("Удаляет налёт и бактерии", ["налёт","налет","бактери","антибактер"]),
    ("Отбеливание зубов", ["отбел"]),
    ("Свежесть / приятный вкус", ["свеж","вкус","мят","аромат"]),
    ("Удобно брать с собой", ["дорог","прогулк","поездк","с собой","гермет","индивидуальн"]),
    ("Безопасность / сертификат (СГР)", ["гипоаллерг","безопас","сгр","сертификат","натурал"]),
]
def _plural(n, word="жалоб"):
    forms = {"жалоб": ("жалоб", "жалоба", "жалобы"), "отзыв": ("отзывов", "отзыв", "отзыва")}
    many, one, few = forms.get(word, forms["жалоб"])
    m=n%100; d=n%10
    return many if (11<=m<=14 or d==0 or d>=5) else (one if d==1 else few)
def rule_analyze(data):
    revs=data.get("reviews") or []  # анализ — по ВСЕМ собранным отзывам
    revs_month=_recent_reviews(revs, 30)  # последний месяц — ТОЛЬКО для порога значимости темы
    neg=[((r.get("t") or "")+" "+(r.get("m") or "")).lower() for r in revs if r.get("s") and r.get("s")<=3]
    neg_month=[((r.get("t") or "")+" "+(r.get("m") or "")).lower() for r in revs_month if r.get("s") and r.get("s")<=3]
    pos=[((r.get("t") or "")+" "+(r.get("p") or "")).lower() for r in revs if r.get("s") and r.get("s")>=4]
    desc=((data.get("description") or "")+" "+" ".join(str(v) for v in (data.get("characteristics") or {}).values())).lower()
    # жалобы с числами (по всему архиву — для картины), отдельно считаем за месяц (для порога recipe-гейта)
    total=data.get("reviews_total") or len(revs) or 1
    complaints=[]; counts={}; counts_month={}
    for name,kws in COMPLAINT_THEMES:
        c=sum(1 for t in neg if any(k in t for k in kws))
        cm=sum(1 for t in neg_month if any(k in t for k in kws))
        if c>0:
            complaints.append({"t":name,"n":f"{c} {_plural(c)} в собранных отзывах","_c":c})
            counts[name]=c; counts_month[name]=cm
    complaints.sort(key=lambda x:-x["_c"])
    for x in complaints: x.pop("_c",None)
    # похвала
    praise=[]
    for name,kws in PRAISE_THEMES:
        c=sum(1 for t in pos if any(k in t for k in kws))
        if c>0: praise.append((c,name))
    praise.sort(reverse=True); praise=[n for _,n in praise[:5]]
    # заявления продавца (по описанию)
    claims=[name for name,kws in CLAIM_KEYWORDS if any(k in desc for k in kws)]
    # слабые места: заявлено vs жалоба по теме
    gap_map=[("Отбеливание зубов","Отбеливание не работает","обещано отбеливание — часть покупателей не видит эффекта"),
             ("Удаляет налёт и бактерии","Слабо снимает налёт / не очищает","обещано удаление налёта — на деле берёт слабо у части"),
             ("Для детей 0+ / с рождения","Несоответствие возраста (0+ на карточке vs ограничение на упаковке)","на карточке 0+, а на упаковке ограничение по возрасту — прямое противоречие"),
             ("Свежесть / приятный вкус","Вкус не подошёл ребёнку (горечь, отказ)","обещан приятный вкус — часть детей его отвергает")]
    ctitles={c["t"] for c in complaints}
    gaps=[]
    for cl,comp,real in gap_map:
        if cl in claims and comp in ctitles:
            gaps.append({"claim":cl,"reality":real})
    if not gaps and complaints:
        gaps.append({"claim":"Качество/характеристики из описания","reality":"в отзывах всплывает: "+complaints[0]["t"].lower()})
    # идеальный товар — по топ-жалобам, пропорционально
    ideal_map={
        "Салфетки сухие / мало пропитаны":"Усилить и стабилизировать пропитку + герметичность саше — «сухие салфетки» это топ-претензия, прямой путь к возвратам.",
        "Несоответствие возраста (0+ на карточке vs ограничение на упаковке)":"Срочно привести карточку и упаковку к одному честному возрасту — противоречие рушит доверие и даёт 1★.",
        "Тонкие / легко рвутся / нет текстуры":"Уплотнить материал и добавить текстуру — «тонкие, рвутся» повторяется и оправдывает цену.",
        "Вкус не подошёл ребёнку (горечь, отказ)":"Смягчить вкус/аромат, убрать горечь — снимает главный барьер неприятия ребёнком.",
        "Слабо снимает налёт / не очищает":"Честно позиционировать как мягкий ежедневный уход, не обещать снятие тяжёлого налёта — меньше завышенных ожиданий.",
        "Запах / сомнения в составе":"Прозрачно показать состав и сертификаты в инфографике — закрывает сомнения, не меняя продукт.",
        "Брак фасовки: пустые саше / недостача / посторонние предметы":"Навести контроль фасовки (комплектность, отсутствие посторонних) — операционное, но бьёт по доверию.",
        "Дорого за количество/качество":"Либо подтянуть качество под цену, либо честно показать ценность (состав, эффект) — снять ощущение переплаты.",
        "Отбеливание не работает":"Не обещать видимое отбеливание, если эффекта нет — заменить на «снятие налёта + свежесть».",
    }
    # recipe-level темы (меняют сам продукт — вкус/состав/материал) допускаем в "идеальном товаре"
    # ТОЛЬКО если тема значима по масштабу (та же проверка, что у Claude-пути, _is_significant)
    RECIPE_THEMES={"Салфетки сухие / мало пропитаны","Тонкие / легко рвутся / нет текстуры","Вкус не подошёл ребёнку (горечь, отказ)"}
    ideal=[]
    for c in complaints:
        t=c["t"]
        if t not in ideal_map: continue
        if t in RECIPE_THEMES and not _is_significant(counts_month.get(t,0)):
            continue  # единичные жалобы — не повод менять продукт
        ideal.append(ideal_map[t])
    ideal=ideal[:5]
    if not ideal: ideal=["Товар в целом принимают хорошо — менять состав/рецептуру нет оснований; усилить подачу сильных сторон в инфографике."]
    # ЦА
    kid = any(k in desc for k in ["0+","дет","малыш","молочн","прорезыван"])
    ca=("Родители маленьких детей — уход за первыми зубами, прорезывание, гигиена в дороге." if kid
        else "Взрослые — свежесть и уход за полостью рта вне дома, в дороге и после еды.")
    return {"ca":ca,"seller_claims":claims or ["Гигиена полости рта"],"praise":praise or ["Удобство использования"],
            "complaints":complaints or [{"t":"Явных частых жалоб в собранных отзывах не выявлено","n":""}],
            "gaps":gaps,"ideal":ideal}

# ---------- Карточка (PIL, Montserrat — чистый премиальный геометричный шрифт с кириллицей) ----------
_FONT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "Montserrat.ttf")
_FONT_CACHE = {}
def _font(weight, sz):
    from PIL import ImageFont
    key = (weight, sz)
    if key not in _FONT_CACHE:
        f = ImageFont.truetype(_FONT_PATH, sz)
        f.set_variation_by_axes([weight])  # 400 regular, 700 bold, 800 extrabold/black
        _FONT_CACHE[key] = f
    return _FONT_CACHE[key]
def _star(dr, cx, cy, r, fill):
    # Звезда рисуется многоугольником, НЕ текстовым глифом "★" — у Montserrat (и у многих
    # других шрифтов) этого символа просто нет, PIL рисовал на его месте пустой квадрат.
    import math
    pts = []
    for i in range(10):
        ang = math.pi/2 + i*math.pi/5
        rad = r if i % 2 == 0 else r*0.42
        pts.append((cx+rad*math.cos(ang), cy-rad*math.sin(ang)))
    dr.polygon(pts, fill=fill)

def card_png(d, path):
    from PIL import Image, ImageDraw, ImageFilter
    W=H=1080
    img=Image.new("RGB",(W,H),(7,11,17)); dr=ImageDraw.Draw(img)
    for y in range(H):
        t=y/H; dr.line([(0,y),(W,y)],fill=(int(9+4*t),int(14+7*t),int(20+14*t)))
    def glow(cx,cy,rad,col,op):
        lay=Image.new("RGBA",(W,H),(0,0,0,0)); ImageDraw.Draw(lay).ellipse([cx-rad,cy-rad,cx+rad,cy+rad],fill=col+(op,))
        lay=lay.filter(ImageFilter.GaussianBlur(120)); img.paste(Image.alpha_composite(img.convert("RGBA"),lay).convert("RGB"),(0,0))
    glow(90,70,300,(25,182,255),150); glow(1010,1010,320,(139,92,246),140); glow(540,1120,320,(46,230,200),100)
    dr=ImageDraw.Draw(img); PAD=64
    dr.text((PAD,52),"АС-ФАРМ · АНАЛИЗ КАРТОЧКИ",font=_font(700,24),fill=(46,230,200))
    PS=340; px=PAD; py=104
    try:
        raw=get(d["photo"], t=20); from PIL import Image as I2; ph=I2.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        ph=Image.new("RGB",(PS,PS),(20,30,40))
    ph=ph.resize((PS,PS)); mask=Image.new("L",(PS,PS),0); ImageDraw.Draw(mask).rounded_rectangle([0,0,PS,PS],32,fill=255)
    gl=Image.new("RGBA",(W,H),(0,0,0,0)); ImageDraw.Draw(gl).rounded_rectangle([px-6,py-6,px+PS+6,py+PS+6],38,fill=(46,230,200,120))
    gl=gl.filter(ImageFilter.GaussianBlur(24)); img.paste(Image.alpha_composite(img.convert("RGBA"),gl).convert("RGB"),(0,0))
    dr=ImageDraw.Draw(img); img.paste(ph,(px,py),mask)
    rx=px+PS+40; rw=W-PAD-rx; ry=py+4
    def wrap(txt,fnt,maxw):
        out=[]; cur=""
        for w in (txt or "").split():
            tt=(cur+" "+w).strip()
            if dr.textlength(tt,font=fnt)<=maxw: cur=tt
            else: out.append(cur); cur=w
        if cur: out.append(cur)
        return out
    for ln in wrap(d["name"],_font(700,34),rw)[:4]:
        dr.text((rx,ry),ln,font=_font(700,34),fill=(234,242,247)); ry+=43
    ry+=12
    pill=d.get("platform","WB"); pw=dr.textlength(pill,font=_font(700,24))+32
    dr.rounded_rectangle([rx,ry,rx+pw,ry+42],21,fill=(46,230,200)); dr.text((rx+16,ry+8),pill,font=_font(700,24),fill=(4,18,26))
    cy=ry+21; cx=rx+pw+20
    _star(dr,cx+13,cy,13,(255,210,63)); cx+=36
    if d.get("rating"): dr.text((cx,cy),str(d["rating"]),font=_font(700,30),anchor="lm",fill=(255,210,63))
    ry+=60
    if d.get("reviews_total"):
        # На Ozon число по одному SKU недоступно → это СОБРАННЫЕ по товару (не склеечные 15k);
        # на WB reviews_total — точное per-nm из nmValuationDistribution.
        rlabel = (" отзывов собрано" if d.get("platform")=="OZ" else " отзывов на товар")
        dr.text((rx,ry),f"{d['reviews_total']:,}".replace(","," ")+rlabel,font=_font(400,25),fill=(142,163,180)); ry+=46
    if d.get("price"):
        num=f"{int(d['price']):,}".replace(","," ")
        dr.text((rx,ry),num,font=_font(800,46),fill=(234,242,247)); nx=rx+dr.textlength(num,font=_font(800,46))+12
        dr.text((nx,ry+8),"₽",font=_font(700,36),fill=(234,242,247)); nx+=dr.textlength("₽",font=_font(700,36))
        if d.get("price_old"):
            oldn=f"{int(d['price_old']):,}".replace(","," ")+" ₽"
            ox=nx+22; dr.text((ox,ry+14),oldn,font=_font(400,26),fill=(120,135,150))
            ow=dr.textlength(oldn,font=_font(400,26)); dr.line([(ox,ry+28),(ox+ow,ry+28)],fill=(120,135,150),width=2)
    # ── НИЖНЯЯ ПЛАШКА — ФИКСИРОВАННАЯ 1/4 КАРТИНКИ, НЕ ЕРЗАЕТ (владелец, 23.10.2026) ──
    bx0,bx1=PAD,W-PAD
    PANEL_H=H//4                      # ровно четверть картинки
    PANEL_BM=30                       # отступ снизу
    panel_top=H-PANEL_H-PANEL_BM      # всегда одно и то же место
    panel_bot=panel_top+PANEL_H
    # Контент сверху (кто покупает / чем цепляет) рисуем ТОЛЬКО до плашки; если не влезает —
    # сокращаем текст (меньше строк), а плашку НЕ двигаем.
    content_limit=panel_top-14
    by=py+PS+44
    dr.line([(PAD,by),(W-PAD,by)],fill=(40,54,72),width=2); by+=24
    dr.text((PAD,by),"КТО ПОКУПАЕТ",font=_font(700,21),fill=(46,230,200)); by+=32
    # Блок «кто покупает» — ровно 2 строки высотой (макет не меняем). Если текст длинный и не влезает
    # в 2 строки при шрифте 26 — УМЕНЬШАЕМ шрифт (до 17), чтобы влез ВЕСЬ, а не обрезался на полуслове.
    _ca = d.get("ca","") or ""
    _csz = 26
    while _csz > 17 and len(wrap(_ca, _font(400,_csz), W-2*PAD)) > 2: _csz -= 1
    _lines = wrap(_ca, _font(400,_csz), W-2*PAD)
    if len(_lines) > 2:
        # даже на мин. размере не влезает в 2 строки — обрезаем ПО СЛОВУ с «…», не на полуслове
        _l2 = _lines[1]
        while _l2 and dr.textlength(_l2+"…", font=_font(400,_csz)) > W-2*PAD:
            _l2 = _l2.rsplit(" ",1)[0] if " " in _l2 else _l2[:-1]
        _lines = [_lines[0], (_l2+"…") if _l2 else _lines[1]]
    for ln in _lines[:2]:
        if by+30>content_limit: break
        dr.text((PAD,by),ln,font=_font(400,_csz),fill=(206,220,230)); by+=34
    by+=12
    if by+30<=content_limit:
        dr.text((PAD,by),"ЧЕМ ЦЕПЛЯЕТ ПОКУПАТЕЛЯ",font=_font(700,21),fill=(46,230,200)); by+=36
        claims=[t for t in (d.get("seller_claims") or [])[:3] if t]
        n=len(claims) or 1
        avail=content_limit-by
        # сколько места на пункт. Если на 2 строки каждому не хватает — даём по 1 строке
        # (текст сокращаем с «…»), чтобы ПОКАЗАТЬ ВСЕ пункты, а не выкидывать и не двигать плашку.
        per=avail/n
        two_lines = per>=(2*33+6)
        fclaim=_font(400,25)
        def _one_line(t):
            lns=wrap(t,fclaim,W-2*PAD-28)
            if len(lns)<=1: return lns[0] if lns else ""
            s=lns[0]
            while s and dr.textlength(s+"…",font=fclaim)>W-2*PAD-28: s=s[:-1]
            return s+"…"
        for t in claims:
            if by+30>content_limit: break
            dr.ellipse([PAD+2,by+11,PAD+11,by+20],fill=(46,230,200))
            lns = wrap(t,fclaim,W-2*PAD-28)[:2] if two_lines else [_one_line(t)]
            if len(lns)==2 and by+2*33>content_limit: lns=[_one_line(t)]
            for ln in lns:
                if by+30>content_limit: break
                dr.text((PAD+26,by),ln,font=fclaim,fill=(234,242,247)); by+=33
            by+=6
    # панель на фиксированном месте
    by=panel_top; bh=PANEL_H; stars=d.get("stars")
    pan=Image.new("RGBA",(W,H),(0,0,0,0))
    ImageDraw.Draw(pan).rounded_rectangle([bx0,by,bx1,by+bh],24,fill=(255,255,255,12),outline=(255,255,255,26),width=1)
    img.paste(Image.alpha_composite(img.convert("RGBA"),pan).convert("RGB"),(0,0)); dr=ImageDraw.Draw(img)
    iy=by+18; ix=bx0+26
    if stars and sum(stars.values())>0:
        dr.text((ix,iy),"ОЦЕНКИ ПОКУПАТЕЛЕЙ",font=_font(700,20),fill=(46,230,200))
        if d.get("stars_collected") and d["stars_collected"]<d.get("reviews_total",0):
            dr.text((bx1-26,iy),f"собрано {d['stars_collected']}/{d['reviews_total']}".replace(",",""),font=_font(400,19),anchor="ra",fill=(142,163,180))
        iy+=38
        rows=[(k,stars.get(k,0)) for k in ("5","4","3","2","1")]; mx=max(1,*[c for _,c in rows])
        colors={"5":(72,229,155),"4":(46,230,200),"3":(255,210,63),"2":(255,150,80),"1":(255,107,125)}
        # 5 строк РОВНО в фиксированную панель — высота строки считается от её размера.
        tx0=ix+66; tx1=bx1-26-150; tw=tx1-tx0; rowh=(by+bh-iy-12)/5
        for k,c in rows:
            cyr=iy+rowh/2
            dr.text((ix,cyr),k,font=_font(700,24),anchor="lm",fill=colors[k]); _star(dr,ix+26+11,cyr+1,11,(255,210,63))
            th=14; ty=cyr-th/2; dr.rounded_rectangle([tx0,ty,tx1,ty+th],7,fill=(26,36,48))
            fw=int(tw*(c/mx))
            if fw>8: dr.rounded_rectangle([tx0,ty,tx0+fw,ty+th],7,fill=colors[k])
            dr.text((bx1-26,cyr),f"{c:,}".replace(","," ")+" отз.",font=_font(700,22),anchor="rm",fill=(234,242,247))
            iy+=rowh
    elif (d.get("reviews_total") or 0)==0:
        # Честный 0: у этого варианта нет собственных отзывов (все на карточке — других вариантов).
        dr.text((ix,iy),"ОТЗЫВЫ ПО ЭТОМУ ВАРИАНТУ",font=_font(700,20),fill=(46,230,200)); iy+=40
        dr.text((ix,iy),"Собственных отзывов пока нет —",font=_font(400,24),fill=(234,242,247)); iy+=32
        dr.text((ix,iy),"новый/непроверенный вариант линейки.",font=_font(400,24),fill=(234,242,247)); iy+=38
        dr.text((ix,iy),"Анализ — по карточке продавца.",font=_font(400,22),fill=(142,163,180))
    else:
        dr.text((ix,iy),"ГЛАВНОЕ ИЗ ОТЗЫВОВ",font=_font(700,20),fill=(46,230,200)); iy+=38
        pr=(d.get("praise") or [""])[0]; cp=(d.get("complaints") or [{}])[0].get("t","")
        dr.text((ix,iy),"За что хвалят:",font=_font(700,20),fill=(72,229,155)); iy+=30
        for ln in wrap(pr,_font(400,24),bx1-ix-26)[:2]:
            if iy+28>panel_bot-10: break
            dr.text((ix,iy),ln,font=_font(400,24),fill=(234,242,247)); iy+=31
        iy+=12
        if iy+28<=panel_bot-10:
            dr.text((ix,iy),"Главная жалоба:",font=_font(700,20),fill=(255,107,125)); iy+=30
            for ln in wrap(cp,_font(400,24),bx1-ix-26)[:3]:
                if iy+28>panel_bot-10: break
                dr.text((ix,iy),ln,font=_font(400,24),fill=(255,220,224)); iy+=31
    img.save(path,"PNG")

# ---------- Обновление дашборда (docs/analiz_data.json в pages-репо) ----------
def update_dashboard(entry):
    api=f"https://api.github.com/repos/{DASH_REPO}/contents/docs/analiz_data.json"
    h={"Authorization":"Bearer "+GH_PAT,"Accept":"application/vnd.github+json","User-Agent":"analiz"}
    r=json.loads(get(api,hdr=h))
    cur=json.loads(base64.b64decode(r["content"]).decode())
    cur["products"]=[entry]+[p for p in cur.get("products",[]) if p.get("id")!=entry["id"]]
    cur["updated"]=entry["analyzed"]
    # Счётчик расхода Вордстата: копим число запросов по месяцам (для счётчика на дашборде автоматизаций).
    wreqs=(entry.get("wordstat") or {}).get("_reqs") or 0
    if wreqs:
        mkey=entry["analyzed"][:7]; sp=cur.setdefault("wordstat_spend",{})
        sp[mkey]=sp.get(mkey,0)+wreqs
    body={"message":f"анализ: {entry['name'][:40]}","content":base64.b64encode(json.dumps(cur,ensure_ascii=False,indent=1).encode()).decode(),"sha":r["sha"]}
    urllib.request.urlopen(urllib.request.Request(api,data=json.dumps(body).encode(),method="PUT",headers={**h,"Content-Type":"application/json"}))

# ---------- Пост в бот ----------
def post_card(chat, entry, img_path):
    # Сбой отправки в Telegram НЕ должен ронять весь прогон (иначе очередь не очистится,
    # следующие товары встанут). Логируем и идём дальше — дашборд уже обновлён к этому моменту.
    try:
        import uuid
        price = (f"цена {int(entry['price']):,}".replace(","," ")+" ₽, ") if entry.get("price") else ""
        rat = (f"рейтинг {entry['rating']}" if entry.get("rating") else "")
        cap=(f"<b>Проанализировал ✅</b>\n"
             f'<a href="{entry["url"]}">{entry["name"]}</a> ({entry["platform"]}) — {price}{rat}\n'
             f"{(entry.get('reviews_total') or 0):,}".replace(","," ")+" отзывов")
        kb=json.dumps({"inline_keyboard":[[{"text":"Полный разбор","url":"https://nikooolechka.github.io/analiz.html"}]]})
        b="----b"+uuid.uuid4().hex; data=open(img_path,"rb").read()
        def fld(n,v): return (f'--{b}\r\nContent-Disposition: form-data; name="{n}"\r\n\r\n{v}\r\n').encode()
        body=fld("chat_id",chat)+fld("caption",cap)+fld("parse_mode","HTML")+fld("reply_markup",kb)
        body+=(f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="c.png"\r\nContent-Type: image/png\r\n\r\n').encode()+data+b"\r\n"+(f'--{b}--\r\n').encode()
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{BOT}/sendPhoto",data=body,
            headers={"Content-Type":f"multipart/form-data; boundary={b}"}),timeout=60)
    except Exception as e:
        print("post_card FAILED (не роняем прогон):", repr(e)[:300])

def tg_msg(chat,text):
    try:
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{BOT}/sendMessage",
            data=urllib.parse.urlencode({"chat_id":chat,"text":text}).encode()), timeout=30)
    except Exception as e:
        print("tg_msg FAILED (не роняем прогон):", repr(e)[:300])

# ---------- Главный разбор очереди ----------
def today():
    import datetime
    return (datetime.datetime.utcnow()+datetime.timedelta(hours=3)).strftime("%d.%m.%Y")

def _photo_ok(url, t=20):
    """Фото ОБЯЗАТЕЛЬНО: url есть И реально скачивается как валидная картинка.
    Неполный анализ (без фото) публиковать НЕЛЬЗЯ (владелец, 2026-10-24)."""
    if not url: return False
    try:
        raw = get(url, t=t)
        if not raw or len(raw) < 500: return False
        import io as _io
        from PIL import Image as _I
        _I.open(_io.BytesIO(raw)).convert("RGB")
        return True
    except Exception:
        return False

def process_one():
    # Общий FIFO: кто первый прислал — тот первый в очереди (берём САМУЮ СТАРУЮ ссылку, lines[0]).
    # Приёмник дописывает ссылки в конец по порядку прихода (от любого человека), обрабатываем
    # строго по этому порядку. Результат уходит ТОЛЬКО тому, кто запросил — chat зашит в строке
    # очереди, карточка/сообщение шлётся именно в этот chat (владелец, 23.10.2026).
    if (sread(MAINT_CELL) or "").strip().startswith("1"):
        return "maint"   # тех-работы (M4): ничего не обрабатываем, ссылки ждут в очереди
    q=sread(QUEUE_CELL)
    lines=[x for x in q.split("\n") if x.strip()]
    if not lines: return "empty"
    swrite(BUSY_CELL,"1 "+today())
    line=lines[0]; parts=line.split("|")
    msgid=parts[0]; chat=parts[1]; url=parts[2]; who=parts[3] if len(parts)>3 else ""
    an=None; deferred=False
    try:
        def _do_collect():
            if re.search(r"ozon\.", url):
                mm=re.search(r"/product/[^/]*?(\d{6,})", url) or re.search(r"(\d{6,})", url)
                return oz_collect(mm.group(1), url=url) if mm else None
            elif re.search(r"wildberries\.|\.wb\.ru", url):
                mm=re.search(r"/catalog/(\d+)", url)
                dd=wb_collect(mm.group(1)) if mm else None
                if dd and not dd.get("_pc_down"):
                    # Живая цена WB — отдельный шаг через ПК-браузер (контент/отзывы уже собраны
                    # облаком и не зависят от ПК). Сбой здесь НЕ валит карточку — просто без цены.
                    pr = wb_price_pc(mm.group(1))
                    if pr:
                        dd["price"], dd["price_old"] = pr.get("price"), pr.get("price_old")
                        if pr.get("in_stock") is not None: dd["in_stock"] = pr.get("in_stock")
                return dd
            elif re.search(r"market\.yandex\.", url):
                # ЯМ: карточка+все отзывы собираются браузером на ПК (РФ-IP; отзывы — JS-рендер).
                return ym_collect(url)
            return None
        # ДОЛБИМ сбор, пока не соберётся ВСЁ нужное (отзывы/рейтинг И ФОТО). Частичный анализ
        # (напр. без фото товара) публиковать НЕЛЬЗЯ — лучше ещё раз собрать (владелец, 2026-10-24).
        data=None
        for _att in range(4):
            data=_do_collect()
            if (not data) or data.get("_pc_down") or data.get("_wrong_variant"): break
            _stars_ok=(data.get("stars") and sum(int(v or 0) for v in data["stars"].values())>0) or (data.get("name") and (data.get("reviews_pool_total") or 0)>0)
            if _stars_ok and _photo_ok(data.get("photo")): break   # всё на месте — выходим
            if _att<3:
                print(f"сбор неполный (фото_ok={_photo_ok(data.get('photo'))}, stars_ok={_stars_ok}) — повтор {_att+2}/4")
                time.sleep(20)
        if data and data.get("_pc_down"):
            tg_msg(OWNER_CHAT, f"🔴 Бот-аналитик: ПК недоступен (нужен для Ozon), не собрал\n{url}")
            data=None
        elif data and data.get("_wrong_variant"):
            tg_msg(OWNER_CHAT, f"🔴 Бот-аналитик: Ozon подменил вариант товара, не опубликовал\n{url}")
            data=None
        elif not data:
            tg_msg(chat,"👻УПС что-то сломалось, наверное в карточке нет отзывов. Пришли ссылку позже.")
            tg_msg(OWNER_CHAT, f"🔴 Бот-аналитик: не собрал карточку (битая/неподдерживаемая ссылка, напр. ЯМ)\n{url}")
        elif (not (data.get("stars") and sum(int(v or 0) for v in data["stars"].values())>0)) and not (
                data.get("name") and (data.get("reviews_pool_total") or 0)>0):
            # Нет звёзд И это НЕ честный 0: пул отзывов не собрался (reviews_pool_total==0) ИЛИ
            # карточка не загрузилась → сбой сборщика (антибот/занятый браузер) → честный отказ.
            # ЧЕСТНЫЙ 0 (пул собран, но по этому itemId 0 отзывов) — сюда НЕ попадает, публикуется ниже.
            tg_msg(OWNER_CHAT, f"🔴 Бот-аналитик: собрал карточку, но не отзывы/рейтинг (сбой сборщика)\n{url}")
            data=None
        elif not _photo_ok(data.get("photo")):
            # Фото товара ОБЯЗАТЕЛЬНО. Неполный анализ (без фото) НЕ публикуем даже после ретраев —
            # честно просим повторить, чтобы собрать всё (владелец, 2026-10-24).
            tg_msg(OWNER_CHAT, f"🔴 Бот-аналитик: не подтянулось фото товара, не опубликовал\n{url}")
            data=None
        elif not ((DIFY_KEY and DIFY_URL) or CF_AI_TOKEN or YGPT_KEY or GEMINI_KEY or ANTHROPIC_KEY):
            tg_msg(OWNER_CHAT,"🔴 Бот-аналитик: НЕТ НИ ОДНОГО ключа ИИ (YandexGPT/Gemini/Claude). Разбор невозможен.")
            an = None
        else:
            try:
                # ФОЛБЭК-ЦЕПОЧКА: YandexGPT -> Gemini -> Claude. Хоть какой-то отработает.
                an, _prov = run_analysis(data)
            except Exception as e:
                import traceback
                print("run_analysis FAILED (все движки):", repr(e)[:500]); traceback.print_exc()
                # НИКОГДА не публикуем фальшивку — честно сообщаем. И ТЕБЕ в личку ТОЧНУЮ причину,
                # чтобы ты видела что сломалось, даже если ссылку кидал другой человек.
                tg_msg(OWNER_CHAT, f"🔴 Бот-аналитик НЕ собрал карточку (все движки ИИ упали)\n{url}\nПричина: {repr(e)[:300]}")
                an = None
        if data and an is not None:
            nterms = an.pop("niche_terms", None)  # внутреннее: слова ниши для MPStats, в карточку не идёт
            wterms = an.pop("wordstat_terms", None)  # внутреннее: чистый тип товара для Вордстата
            st = data.get("stars") or {}
            neg_total = sum(int(st.get(k, 0) or 0) for k in ("1", "2", "3")) if st else 0
            rt = data.get("reviews_total") or 0
            # ВСЕГДА фиксируем: сколько отзывов реально прочитано (объём, что дал ИИ) и за какой период —
            # честная плашка, отдельно от reviews_total (который может быть точным полем площадки, не выборкой).
            revs_all = data.get("reviews") or []
            processed_count = len(revs_all)
            pdates = sorted(r.get("date") for r in revs_all if r.get("date"))
            processed_period = None
            if pdates:
                def _fmt(d):
                    try: return f"{d[8:10]}.{d[5:7]}.{d[0:4]}"
                    except Exception: return d[:10]
                processed_period = f"{_fmt(pdates[0])} – {_fmt(pdates[-1])}"
            # Пометка про отзывы (OZ). Ozon режет пагинацию пула склейки ~1000 (CAP) — для больших
            # склеек собрать ВСЕ отзывы варианта нельзя (ограничение Ozon, не баг). Отличаем:
            # пул < CAP → собрали всё, можно писать «все N»; пул упёрся в CAP → честно «ограниченный пул».
            pool = int(data.get("reviews_pool_total") or 0)
            CAP = 950
            _snote = ""
            if data["platform"] == "OZ":
                if rt == 0 and pool > 0:
                    _snote = "0 собственных отзывов по этому варианту — все отзывы на карточке относятся к другим вариантам линейки."
                elif rt and pool >= CAP:
                    _snote = (f"Проанализировано {rt} отзывов по этому варианту (по его ID). "
                              "У товара большая склейка — Ozon отдаёт ограниченный пул отзывов и собрать все по варианту не позволяет.")
                elif rt:
                    _snote = f"Показаны ВСЕ {rt} отзывов по этому артикулу (по его ID на Ozon)."
                    if pool > rt:
                        _snote += f" Всего в склейке ~{pool:,} собранных отзывов (другие варианты).".replace(",", " ")
            entry={"id":f"{data['platform'].lower()}-{data.get('nm') or data.get('pid')}","platform":data["platform"],
                   "analyzed":today(),"requested_by":who or "","name":data["name"],"brand":data.get("brand",""),
                   "url":data["url"],"photo":data.get("photo"),"price":(int(data["price"]) if data.get("price") else None),
                   "price_old":(int(data["price_old"]) if data.get("price_old") else None),"rating":data.get("rating"),
                   "reviews_total":rt,"stars":data.get("stars"),
                   "stars_collected":data.get("stars_collected"),
                   "skleyka_reviews_count":data.get("skleyka_reviews_count"),
                   "stars_note": _snote,
                   "neg_total": neg_total,
                   "neg_share": (f"{round(neg_total/rt*100,1)}%".replace(".0%","%") if rt else ""),
                   "skleyka": data.get("skleyka") or [],
                   "processed_count": processed_count,
                   "processed_period": processed_period,
                   "is_stm": is_stm(data["platform"], data.get("nm") or data.get("pid"), data.get("brand",""), data.get("name","")),
                   "in_stock": data.get("in_stock"),
                   **an}
            # MPStats-разделы (продажи/ниша/бренды/сегменты/подниши) ОБЯЗАТЕЛЬНЫ для WB/Ozon —
            # без них анализ неполный, публиковать НЕЛЬЗЯ. Долбим сбор до 3 раз (владелец, 2026-10-24).
            def _mp_ok(x):
                # Готово = есть продажи (per-article) И (ниша+бренды ЛИБО честная пометка «нет ниши в MPStats»).
                return bool(x and x.get("sales30_u") is not None and ((x.get("niche") and x.get("market")) or x.get("no_niche_reason")))
            # Вордстат гоним ПАРАЛЛЕЛЬНО с MPStats — его время прячется под сбор MPStats (экономия ~5-8с).
            import threading
            _wd_box={}
            def _wd_worker():
                if wterms and wterms.get("phrase"):
                    try: _wd_box["wd"]=build_wordstat(wterms["phrase"], wterms.get("adjacent"))
                    except Exception as _e: print("wordstat failed:", repr(_e)[:150])
            _wd_th=threading.Thread(target=_wd_worker, daemon=True); _wd_th.start()
            mpd=None
            _is_ym = (data["platform"] == "YM")  # MPStats покрывает только WB/Ozon — для ЯМ его нет
            if not _is_ym:
                for _m in range(3):
                    try:
                        # MPStats — ТОЛЬКО через ПК (российский IP): из Actions MPStats отдаёт 401.
                        mpd = mpstats_via_pc(data["platform"], str(data.get("nm") or data.get("pid")), data["url"], data.get("name",""), nterms)
                    except Exception as _e:
                        print("mpstats via pc failed:", repr(_e)[:200]); mpd=None
                    if _mp_ok(mpd): break
                    if _m<2:
                        print(f"MPStats-блок неполный — повтор {_m+2}/3"); time.sleep(15)
            if _mp_ok(mpd) or _is_ym:
                # ЯМ публикуем БЕЗ MPStats-разделов (их нет для ЯМ); WB/Ozon — только с MPStats.
                if _mp_ok(mpd): entry["mpstats"]=mpd
                _wd_th.join(timeout=60)  # дожидаемся Вордстат (обычно уже готов за время MPStats)
                if _wd_box.get("wd"): entry["wordstat"]=_wd_box["wd"]
                card_png(entry, "/tmp/card.png")
                update_dashboard(entry)
                post_card(chat, entry, "/tmp/card.png")
            else:
                _wd_th.join(timeout=2)  # не бросаем поток висеть
                tg_msg(OWNER_CHAT, f"🔴 Бот-аналитик: MPStats-разделы не собрались, не опубликовал\n{url}")
    except PCQueueBusy:
        deferred=True
    except Exception as _proc_err:
        import traceback
        traceback.print_exc()
        _err_msg = (
            f"🔴 Бот-аналитик упал во время разбора карточки\n"
            f"{url}\nОшибка: {repr(_proc_err)[:300]}"
        )
        tg_msg(OWNER_CHAT, _err_msg)
        if str(chat) != str(OWNER_CHAT):
            tg_msg(chat, "⚠️ Произошёл технический сбой при анализе карточки — владелец уже уведомлён. Попробуй прислать ссылку позже.")
    finally:
        q2=sread(QUEUE_CELL); rest=[x for x in q2.split("\n") if x.strip() and not x.startswith(msgid+"|")]
        if not deferred:swrite(QUEUE_CELL,"\n".join(rest))
        swrite(BUSY_CELL,"")
    return "waiting_pc_queue"if deferred else ("done"if lines else"empty")

if __name__ == "__main__":
    n=0
    while n<5:
        r=process_one()
        if r in ['empty','maint','waiting_pc_queue']:break
        n+=1
    print(json.dumps({'ok':True,'processed':n,'status':r},ensure_ascii=False))
