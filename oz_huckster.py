# -*- coding: utf-8 -*-
# Облачный сбор цен Ozon «с картой» из репрайсера Huckster (без ПК) -> вкладка "oz_цены"
# таблицы «АС ФАРМ клод код». История за 2 недели (строки старше удаляются).
# Запуск: GitHub Actions по часу (Ozon в Huckster обновляется раз в час).
# Env: HUCKSTER_USER, HUCKSTER_PASS, GSHEETS_SA_JSON (или GSHEETS_SA_FILE для локали).
import os, re, json, ssl, datetime, urllib.request, urllib.parse
from google.oauth2 import service_account
import google.auth.transport.requests as gtr
from notify import automatic_alert_silent

CTX = ssl._create_unverified_context()
HBASE = "https://wbs.e-teleport.ru"
HUSER = os.environ.get("HUCKSTER_USER", "")
HPASS = os.environ.get("HUCKSTER_PASS", "")
OZ_SHOP = "189077_FBO"
SHEET = "1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"  # АС ФАРМ клод код
TAB = "oz_цены"
# (marketplace Huckster, shop_id, вкладка-архив). Пишем цену С КАРТОЙ/КОШЕЛЬКОМ (market_card_price).
MARKETS = [
    ("ozon", "189077_FBO", "oz_цены"),
    ("wildberries", "1884480", "wb_цены"),
    ("yandex", "22610087", "ym_цены"),
]
STATE_TAB = "oz_alert_state"
FRESH_TAB = "huck_fresh_state"
FRESH_MAX_H = 2      # Huckster не обновлял цены маркетплейса дольше -> алерт (28.10.2026: Ozon встал с 10:20, цены «замёрзли», алертов не было)
LAST_UPD = {}        # mp -> самый свежий last_update (МСК, ISO) среди активных товаров
STALE_ITEMS = {}     # mp -> [(uid, lu), ...] товары, по которым Huckster перестал обновлять цену (отвалился)
KEEP_DAYS = 14
STALE_H = 8          # товар с last_update старше -> НЕ пишем цену (Huckster перестал парсить, напр. enabled:False -> цена «замёрзла». 13.11.2026: makeup_30 и ещё 11 товаров висели на цене от 06.11, т.к. не в активной стратегии)

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "-1004333189794").strip()

# Вилки допустимых цен с картой Ozon (min, max ₽), владелец 2026-10-23.
# Цена вышла за вилку хоть на 1 ₽ -> алерт в канал (с дедупом по событию).
RANGES = {  # вилки цены с картой Ozon (min, max ₽), владелец обновила 2026-11-02 (CrioGel_5: прислано «320-3360», принято 3320-3360 как опечатка)
    "Dental20": (510, 530),
    "Dental_40": (760, 780),
    "Dental_100": (1270, 1290),
    "Dental50": (780, 800),
    "Dental_100_zemlyanika": (1230, 1250),
    "Dental_100_banan": (1180, 1200),
    "Dental_20_zemlyanika": (500, 520),
    "Dental_40_zemlyanika": (760, 780),
    "Dental_40_natural": (770, 790),
    "Zub_pasta_det": (360, 380),
    "Irrigator_500": (600, 640),
    "Irrigator_1000": (960, 1000),
    "OptikaSpray_new": (320, 370),
    "spraydlyapolostyrta": (570, 620),
    "Oral_cherry": (610, 630),
    "CrioGel1l": (1120, 1160),
    "CrioGel_5": (3320, 3360),
    "Crio_L25(new)": (3530, 3570),
    "CrioL50": (6330, 6370),
    "cryolipolysis25": (3330, 3370),
    "Cryolipolysis50": (5430, 5470),
    "makeup_30": (480, 500),
    "extract_romashka": (750, 770),
    "extract_pihta": (750, 770),
    "makeup_50": (950, 990),
    "irrigator_new_05": (600, 640),
    "irrigator_new_1": (970, 1000),
}

def msk():
    return datetime.datetime.utcnow() + datetime.timedelta(hours=3)

# ---- Huckster ----
def _hpost(path, body):
    r = urllib.request.Request(HBASE + path, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0"}, method="POST")
    resp = urllib.request.urlopen(r, context=CTX, timeout=30)
    return resp

def huckster_session():
    h = _hpost("/md5", {"input": HPASS}).read().decode()
    resp = _hpost("/auth/credentials", {"userName": HUSER, "password": h})
    sc = resp.getheader("Set-Cookie")
    sid = re.search(r"ss-id=([^;]+)", sc).group(1)
    pid = re.search(r"ss-pid=([^;]+)", sc).group(1)
    return {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Mozilla/5.0",
            "Cookie": f"ss-id={sid}; ss-pid={pid}"}

def huckster_cards(H, mp, shop):
    r = urllib.request.Request(HBASE + "/markets/integrations/repricer/items/list",
        data=json.dumps({"marketplace": mp, "shop_id": shop, "limit": 200, "offset": 0}).encode(),
        headers=H, method="POST")
    items = json.loads(urllib.request.urlopen(r, context=CTX, timeout=30).read()).get("result", [])
    out = {}
    stale = []
    now = msk()
    for it in items:
        cp = it.get("market_card_price")
        if not (it.get("parsing_status") == "Работает" and cp):   # активные с ценой
            continue
        lu = (it.get("last_update") or "")[:19]
        if lu > LAST_UPD.get(mp, ""): LAST_UPD[mp] = lu   # для сторожа свежести (макс по рынку) — учитываем и застрявшие
        try:
            dt = datetime.datetime.strptime(lu, "%Y-%m-%dT%H:%M:%S")
        except Exception:
            dt = None
        if dt is not None and (now - dt).total_seconds() > STALE_H * 3600:
            stale.append((it.get("uid"), lu))   # цена не обновлялась -> НЕ пишем (не выдаём старое за сегодняшнее)
            continue
        out[it["uid"]] = int(round(cp))
    STALE_ITEMS[mp] = stale
    if stale:
        print(f"[WARN] {mp}: пропущено {len(stale)} товаров с устаревшей ценой (>{STALE_H}ч, не пишу): "
              + ", ".join(f"{u}({t})" for u, t in stale))
    return out

# ---- Google Sheets ----
def _tok():
    env = os.environ.get("GSHEETS_SA_JSON", "").strip()
    if env.startswith("{"):
        cr = service_account.Credentials.from_service_account_info(json.loads(env), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    else:
        cr = service_account.Credentials.from_service_account_file(
            os.environ.get("GSHEETS_SA_FILE", os.path.expanduser("~/Desktop/files/claude-sheets-497816-f533a416fa81.json")),
            scopes=["https://www.googleapis.com/auth/spreadsheets"])
    cr.refresh(gtr.Request()); return cr.token

def gapi(method, url, body=None):
    r = urllib.request.Request(url, data=(json.dumps(body).encode() if body is not None else None), method=method,
        headers={"Authorization": "Bearer " + _tok(), "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(r, context=CTX, timeout=60).read())

def ensure_tab(name):
    meta = gapi("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}?fields=sheets(properties(sheetId,title))")
    for s in meta["sheets"]:
        if s["properties"]["title"] == name:
            return s["properties"]["sheetId"]
    res = gapi("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}:batchUpdate",
        {"requests": [{"addSheet": {"properties": {"title": name}}}]})
    return res["replies"][0]["addSheet"]["properties"]["sheetId"]

def read_vals(rng):
    d = gapi("GET", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}/values/{urllib.parse.quote(rng)}")
    return d.get("values", [])

# ---- алерт по вилке ----
def notify(text):
    if not TG_TOKEN:
        print("[WARN] нет TELEGRAM_BOT_TOKEN — алерт не отправлен"); return
    silent = automatic_alert_silent()
    body = json.dumps({"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML", "disable_notification": silent}).encode()
    r = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=body,
        headers={"Content-Type": "application/json"})
    urllib.request.urlopen(r, context=CTX, timeout=25).read()

def alert_text(name, cur, lo, hi):
    d = f"↓ ниже минимума на {lo-cur} ₽" if cur < lo else f"↑ выше максимума на {cur-hi} ₽"
    return (f"<b>❗️Ozon — цена вышла за допустимый диапазон</b>\n\n"
            f"<b>{name}</b>\n"
            f"сейчас: <b>{cur} ₽</b>\n"
            f"допустимо: {lo}–{hi} ₽\n{d}")

def _dirstr(c, lo, hi):
    return f"↓ на {lo-c} ₽" if c < lo else f"↑ на {c-hi} ₽"

def combined_text(items):
    """>2 товаров за раз -> одно сообщение со свёрнутым (раскрывающимся) списком."""
    lines = [f"• <b>{n}</b>: {c} ₽ — вилка {lo}–{hi}, {_dirstr(c,lo,hi)}" for (n, c, lo, hi, stt) in items]
    return (f"<b>❗️Ozon — {len(items)} товаров вышли за допустимый диапазон</b>\n"
            f"<blockquote expandable>" + "\n".join(lines) + "</blockquote>")

def _cur_status():
    """{товар: (status, cur, lo, hi)} по текущим ценам (только те, что есть)."""
    out = {}
    def inner(cards):
        for name, (lo, hi) in RANGES.items():
            cur = cards.get(name)
            if cur is None:
                continue
            stt = "below" if cur < lo else ("above" if cur > hi else "ok")
            out[name] = (stt, cur, lo, hi)
        return out
    return inner

def morning_summary(night, cur):
    """Сводка за ночь: что выходило за вилку + исправилось/нет сейчас."""
    lines = []
    for name, rec in night.items():
        lo, hi = rec["lo"], rec["hi"]
        now = cur.get(name)
        if now is None:
            tail = "сейчас нет данных"
        elif now[0] == "ok":
            tail = f"сейчас {now[1]} ₽ — исправилось"
        else:
            where = "всё ещё ниже" if now[0] == "below" else "всё ещё выше"
            tail = f"сейчас {now[1]} ₽ — {where}"
        lines.append(f"• <b>{name}</b>: ночью {rec['worst']} ₽ (вилка {lo}–{hi}) → {tail}")
    head = f"<b>❗️Ozon — за ночь {len(lines)} цен вне диапазона</b>\n"
    if len(lines) > 2:
        return head + "<blockquote expandable>" + "\n".join(lines) + "</blockquote>"
    return head + "\n" + "\n".join(lines)

MAX_PENDING_CHECKS = 3  # защита от вечных качелей: 2-шаговый перелёт Хакстера (выше -> ниже -> ок) не шумит, но 3 проверки подряд вне вилки всё равно алертим


def _confirm_breach(name, stt, c, lo, hi, day_status, pending, ts):
    """Подтверждение выхода за вилку на 2-й проверке, если цена не менялась.
    Huckster замечает сдвиг и обычно сам правит цену со 2-го раза — разовые скачки
    и 2-шаговые перелёты (выше -> ниже -> норма) не шлют лишние алерты."""
    old = day_status.get(name, "ok")
    if stt == "ok":
        day_status[name] = "ok"
        if name in pending:
            prev = pending.pop(name)
            return False, f"[RECOVERED-PENDING] {name}: {prev.get('price')} -> {c} (в вилке {lo}-{hi}), алерт отменён"
        return False, None

    if stt == old:
        pending.pop(name, None)
        return False, None

    prev = pending.get(name)
    if not prev:
        pending[name] = {"status": stt, "price": c, "checks": 1, "first_seen": ts}
        return False, f"[PENDING] {name}: {c} вне {lo}-{hi} ({stt}), 1-я проверка — ждём подтверждения"

    checks = int(prev.get("checks", 1)) + 1
    unchanged = (prev.get("price") == c)
    if unchanged or checks >= MAX_PENDING_CHECKS:
        day_status[name] = stt
        pending.pop(name, None)
        why = "цена не менялась на 2-й проверке" if unchanged else f"вне вилки {checks} проверки подряд"
        return True, f"[CONFIRMED] {name}: {c} вне {lo}-{hi} ({stt}) — {why}"

    # Цена поменялась (Huckster корректирует / перелетел) — даём ещё один цикл на выравнивание
    pending[name] = {
        "status": stt,
        "price": c,
        "checks": checks,
        "first_seen": prev.get("first_seen", ts),
    }
    return False, f"[PENDING-SHIFT] {name}: цена изменилась {prev.get('price')} -> {c} ({stt}, проверка {checks}/{MAX_PENDING_CHECKS}) — ждём Хакстер"


def evaluate_alerts(cur, st, now_msk):
    """Чистая логика перехода состояния алертов Ozon по вилкам (удобно для unit-тестов)."""
    day_status = dict(st.get("day_status", {}))
    night = {k: dict(v) for k, v in st.get("night", {}).items()}
    pending = {k: dict(v) for k, v in st.get("pending", {}).items()}
    summary_date = st.get("summary_date", "")

    h = now_msk.hour
    today = now_msk.strftime("%Y-%m-%d")
    ts = now_msk.strftime("%Y-%m-%d %H:%M")
    is_night = (h >= 20 or h < 8)
    messages = []
    logs = []

    if is_night:
        # ночь: копим только подтверждённые события (цена не менялась на 2-й проверке), в канал НЕ шлём
        for name, (stt, c, lo, hi) in cur.items():
            confirmed, log = _confirm_breach(name, stt, c, lo, hi, day_status, pending, ts)
            if log:
                logs.append(log)
            if confirmed or (stt != "ok" and name in night and day_status.get(name) == stt):
                rec = night.get(name)
                worst = c if not rec else (min(rec["worst"], c) if stt == "below" else max(rec["worst"], c))
                night[name] = {"dir": stt, "worst": worst, "lo": lo, "hi": hi}
    else:
        # день 8–19
        newly = []
        for name, (stt, c, lo, hi) in cur.items():
            confirmed, log = _confirm_breach(name, stt, c, lo, hi, day_status, pending, ts)
            if log:
                logs.append(log)
            if confirmed:
                newly.append((name, c, lo, hi, stt))

        if night and summary_date != today:
            # утренняя сводка за ночь — ОДИН раз в день, на первом дневном прогоне
            for (name, c, lo, hi, stt) in newly:
                rec = night.get(name)
                worst = c if not rec else (min(rec["worst"], c) if stt == "below" else max(rec["worst"], c))
                night[name] = {"dir": stt, "worst": worst, "lo": lo, "hi": hi}
            messages.append(morning_summary(night, cur))
            logs.append(f"[SUMMARY] ночных товаров: {len(night)}")
            summary_date = today
            night = {}
        else:
            if len(newly) > 2:
                messages.append(combined_text(newly))
                logs.append(f"[ALERT-COMBINED] {len(newly)} товаров вне вилки")
            else:
                for (name, c, lo, hi, stt) in newly:
                    messages.append(alert_text(name, c, lo, hi))
                    logs.append(f"[ALERT] {name}: {c} вне {lo}-{hi} ({stt})")

    new_st = {
        "day_status": day_status,
        "night": night,
        "summary_date": summary_date,
        "pending": pending,
    }
    return new_st, messages, logs


def check_alerts(cards):
    ensure_tab(STATE_TAB)
    try:
        v = read_vals(f"{STATE_TAB}!A1")
        st = json.loads(v[0][0]) if v and v[0] and v[0][0] else {}
    except Exception:
        st = {}
    now_msk = msk()
    h = now_msk.hour
    is_night = (h >= 20 or h < 8)
    cur = _cur_status()(cards)
    new_st, messages, logs = evaluate_alerts(cur, st, now_msk)
    for line in logs:
        print(line, flush=True)
    for msg in messages:
        notify(msg)
    gapi("PUT", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}/values/{urllib.parse.quote(STATE_TAB+'!A1')}?valueInputOption=RAW",
         {"values": [[json.dumps(new_st, ensure_ascii=False)]]})
    print(f"[OK] отправлено сообщений: {len(messages)} (час {h} МСК, {'ночь' if is_night else 'день'}, ожидают 2-й проверки: {len(new_st['pending'])})")

def record(cards, tab):
    """Снимок цен во вкладку tab + катим историю 2 недели (старые строки сверху удаляем)."""
    sid = ensure_tab(tab)
    rows = read_vals(f"{tab}!A1:ZZ10000")
    header = rows[0] if rows else []
    if not header:
        header = ["дата-время"] + sorted(cards.keys())
        gapi("PUT", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}/values/{urllib.parse.quote(tab+'!A1')}?valueInputOption=RAW",
             {"values": [header]})
    new_cols = [t for t in sorted(cards) if t not in header]
    if new_cols:
        header = header + new_cols
        gapi("PUT", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}/values/{urllib.parse.quote(tab+'!A1')}?valueInputOption=RAW",
             {"values": [header]})
        print(f"[INFO] {tab}: новые товары-колонки: {new_cols}")
    ts = msk().strftime("%Y-%m-%d %H:%M")
    row = [ts] + [cards.get(h, "") for h in header[1:]]
    gapi("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}/values/{urllib.parse.quote(tab+'!A1')}:append?valueInputOption=RAW&insertDataOption=INSERT_ROWS",
         {"values": [row]})
    print(f"[OK] {tab}: снимок {ts}, товаров {len(cards)}")
    cutoff = (msk() - datetime.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d %H:%M")
    rows = read_vals(f"{tab}!A1:A10000")
    old = 0
    for r in rows[1:]:
        if r and r[0] and r[0] < cutoff:
            old += 1
        else:
            break
    if old:
        gapi("POST", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}:batchUpdate",
            {"requests": [{"deleteDimension": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": 1, "endIndex": 1 + old}}}]})
        print(f"[OK] {tab}: удалено старых строк (>{KEEP_DAYS} дн): {old}")

MP_NAME = {"ozon": "Озон", "wildberries": "ВБ", "yandex": "ЯМ"}

def check_freshness():
    """Huckster сам перестаёт обновлять цены маркетплейса -> у нас «цены не меняются» и тишина в алертах.
       Ловим по last_update: старше FRESH_MAX_H ч -> один алерт; ожило -> «снова обновляет». Ночью (20-8) не шлём."""
    ensure_tab(FRESH_TAB)
    try:
        v = read_vals(f"{FRESH_TAB}!A1"); st = json.loads(v[0][0]) if v and v[0] and v[0][0] else {}
    except Exception:
        st = {}
    now = msk().replace(tzinfo=None); day = 8 <= now.hour < 20
    for mp, lu in LAST_UPD.items():
        try: t = datetime.datetime.strptime(lu, "%Y-%m-%dT%H:%M:%S")
        except Exception: continue
        age_h = (now - t).total_seconds() / 3600
        stale = age_h > FRESH_MAX_H; was = st.get(mp, {}).get("alerted", False)
        print(f"[FRESH] {mp}: last_update {lu} ({age_h:.1f} ч) stale={stale}", flush=True)
        if stale and not was and day:
            notify(f"<b>❗️Huckster не обновляет цены {MP_NAME.get(mp, mp)}</b>\n"
                   f"Последнее обновление: {t.strftime('%d.%m %H:%M')} ({age_h:.0f} ч назад).\n"
                   f"Цены и алерты по вилке сейчас по старым данным. Проверь кабинет Huckster.")
            st[mp] = {"alerted": True, "since": lu}
        elif not stale and was:
            notify(f"<b>✅ Huckster снова обновляет цены {MP_NAME.get(mp, mp)}</b>\nПоследнее обновление: {t.strftime('%d.%m %H:%M')}.")
            st[mp] = {"alerted": False}
    gapi("PUT", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}/values/{urllib.parse.quote(FRESH_TAB+'!A1')}?valueInputOption=RAW",
         {"values": [[json.dumps(st, ensure_ascii=False)]]})

def check_item_freshness():
    """Отдельные товары, по которым Huckster перестал обновлять цену (last_update устарел),
       хотя рынок в целом может быть свежим. Один алерт при заморозке + «ожило» при возврате.
       Ночью (20-8) не шлём; замороженное ночью дождётся утреннего прогона (не теряем)."""
    tabn = "huck_item_stale_state"
    ensure_tab(tabn)
    try:
        v = read_vals(f"{tabn}!A1"); st = json.loads(v[0][0]) if v and v[0] and v[0][0] else {}
    except Exception:
        st = {}
    now = msk().replace(tzinfo=None); day = 8 <= now.hour < 20
    froze = []    # (mp, uid, since) — ВПЕРВЫЕ отвалились
    recov = []    # (mp, uid)        — вернулись
    for mp, items in STALE_ITEMS.items():
        cur = {u for u, _ in items}
        since = {}
        for u, lu in items:
            try: since[u] = datetime.datetime.strptime(lu, "%Y-%m-%dT%H:%M:%S").strftime("%d.%m %H:%M")
            except Exception: since[u] = "?"
        alerted = set(st.get(mp, {}).get("alerted", []))   # о чём уже сообщали (и ждём возврата)
        if day:
            new = sorted(cur - alerted); rec = sorted(alerted - cur)
            froze += [(mp, u, since.get(u, "?")) for u in new]
            recov += [(mp, u) for u in rec]
            alerted = (alerted | set(new)) - set(rec)
        # ночью (20-8) состояние НЕ двигаем -> замёрзшее ночью дождётся утра, не теряем и не шлём ночью
        st[mp] = {"alerted": sorted(alerted)}
    # ОДНО сообщение на все отвалившиеся сразу; потом тишина до возврата
    if froze:
        lines = "\n".join(f"• {MP_NAME.get(mp, mp)}: {u} — висит с {s}" for mp, u, s in froze)
        notify(f"<b>❗️Huckster отвалился по товарам</b>\n"
               f"Цена не обновляется — пишу пометку «не обновляется» вместо старого числа:\n{lines}\n\n"
               f"Обычно товар выпал из активной стратегии репрайсера. Проверь кабинет Huckster.")
    if recov:
        lines = "\n".join(f"• {MP_NAME.get(mp, mp)}: {u}" for mp, u in recov)
        notify(f"<b>✅ Huckster снова обновляет цены</b>\n{lines}")
    gapi("PUT", f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET}/values/{urllib.parse.quote(tabn+'!A1')}?valueInputOption=RAW",
         {"values": [[json.dumps(st, ensure_ascii=False)]]})

def main():
    H = huckster_session()
    for mp, shop, tab in MARKETS:
        try:
            cards = huckster_cards(H, mp, shop)
        except Exception as e:
            print(f"[WARN] {mp}: ошибка Huckster: {e}"); continue
        if not cards:
            print(f"[WARN] {mp}: нет цен — пропуск"); continue
        if mp == "ozon":
            check_alerts(cards)          # вилки/алерты пока только по Ozon
        record(cards, tab)
    try:
        check_item_freshness()
    except Exception as e:
        print(f"[WARN] проверка товаров (заморозка Huckster): {e}")
    try:
        check_freshness()
    except Exception as e:
        print(f"[WARN] проверка свежести Huckster: {e}")

if __name__ == "__main__":
    main()
