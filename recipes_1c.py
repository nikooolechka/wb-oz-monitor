"""Еженедельная сверка карточек товара (состав / свойства / способ применения)
из выгрузки 1С с Google-таблицей «ОП АС Фарм» → вкладка МАТРИЦА.

Логика:
1. Подключается по IMAP к обоим ящикам: rop_mp@as-farm.ru (Яндекс) и
   nikol-oleinik@mail.ru (Mail.ru). Ищет письма «Базовые рецептуры СТМ от DD.MM.YYYY»
   строго от as-farm-as-farm@yandex.ru (прочие письма в ящиках не трогает).
2. Выбирает САМОЕ СВЕЖЕЕ письмо по дате в теме (при равенстве дат приоритет у rop_mp),
   скачивает вложение .xlsx (через BODY.PEEK[], не меняя флаг прочитанности до успеха).
3. Если самая свежая найденная выгрузка строго старше уже сверенной даты из
   recipes-1c-state.json — таблицу НЕ откатывает, а устаревшие письма переносит в Корзину.
4. Разбирает рецептуры (код = текст после последней запятой в «Наименование БР»).
5. По связке артикул→код 1С (MAP) и наборам (COMPOSITE) сверяет три колонки МАТРИЦА:
   S (состав), T (свойства), U (способ применения).
6. Если ячейка пустая, а в 1С есть текст — заполняет (новинка, без подсветки).
   Если текст отличается (по смыслу, без учёта пробелов/переносов) — перезаписывает
   значением из 1С и подсвечивает ячейку красным с эскалацией оттенка
   (#f4cccc → #ea9999 → #e06666 → #cc0000). Владелец снимает заливку сам = сброс.
7. Формат строк НЕ трогает: пишет только значение + цвет заливки, принудительно
   держит шрифт 7 и wrapStrategy=OVERFLOW_CELL. Высоту строк не меняет.
8. При успешной сверке без проблем (и без DRY_RUN / KEEP_RECIPE_EMAIL=1) отмечает
   все обработанные письма-рецептуры (с датой <= сверенной) прочитанными (\\Seen)
   и переносит их в Корзину в ОБОИХ ящиках (COPY → проверка OK → \\Deleted → EXPUNGE).

Конфигурация (VPS по умолчанию, с переопределением через env):
  /root/rop_fwd/config.json     — Y_HOST/Y_USER/Y_PW (rop_mp) и M_HOST/M_USER/M_PW (mail.ru)
  /root/asfarm_jobs/config.json — GSHEETS_SA_JSON
  DRY_RUN=1                     — только сверка и отчёт, ничего не менять и не удалять
  KEEP_RECIPE_EMAIL=1           — оставить письма в INBOX (отладочный флаг, по умолчанию выкл.)
"""
from __future__ import annotations

import email
import fcntl
import imaplib
import json
import os
import re
import ssl
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from pathlib import Path
from typing import Any

import openpyxl
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

SPREADSHEET_ID = "1sHlFGSVB-7V8V4q6kvcTR1rrw19EaabIaOgrCHU0DHE"
SHEET_NAME = "МАТРИЦА"
SHEET_RANGE = f"{SHEET_NAME}!A1:U500"
SENDER = "as-farm-as-farm@yandex.ru"
SUBJECT_PREFIX = "базовые рецептуры стм"

DEFAULT_ROP_TRASH = "Trash"
DEFAULT_MAILRU_TRASH = "&BBoEPgRABDcEOAQ9BDA-"  # «Корзина» в modified-UTF7

ROP_CFG_PATH = os.environ.get("ROP_CFG_PATH", "/root/rop_fwd/config.json")
JOBS_CFG_PATH = os.environ.get("JOBS_CFG_PATH", "/root/asfarm_jobs/config.json")
LOCK_PATH = os.environ.get("RECIPES_LOCK_PATH", "/root/asfarm_jobs/recipes_1c.lock")
STATE_PATH = os.environ.get("RECIPES_STATE_PATH", "/root/asfarm_jobs/recipes-1c-state.json")
LAST_JSON_PATH = os.environ.get("RECIPES_LAST_JSON_PATH", "/root/asfarm_jobs/recipes-1c-last.json")
LAST_LOG_PATH = os.environ.get("RECIPES_LAST_LOG_PATH", "/root/asfarm_jobs/recipes-1c-last.log")

IMAP_TIMEOUT = 30
IMAP_RETRIES = 3
MSK = timezone(timedelta(hours=3))

# колонки МАТРИЦА (0-based индексы): C=артикул(2), S=состав(18), T=свойства(19), U=способ(20)
COL_ART = 2
FIELDS = [
    ("состав", 18, "sostav"),
    ("свойства", 19, "opisanie"),
    ("способ применения", 20, "sposob"),
]

# Связка: начало строки артикула (колонка C) -> код рецептуры 1С.
# Порядок важен: более длинные/специфичные ключи идут РАНЬШЕ коротких.
MAP = [
    ("Dental_40_natural", "АСП10.250318.01"),
    ("Dental_40_zemlyanika", "АСП10.250804.01"),
    ("Dental_100_banan", "АСП10.250805.01"),
    ("Dental_100_zemlyanika", "АСП10.250804.01"),
    ("Dental_20_zemlyanika", "АСП10.250804.01"),
    ("Dental_100", "АСП10.250721.01"),
    ("Dental_40", "АСП10.250721.01"),
    ("Dental20", "АСП10.250721.01"),
    ("Dental50", "АСП02.251121.01"),
    ("extract_romashka", "АС00.260513.2283"),
    ("extract_pihta", "АС00.260513.2284"),
    ("Zub_pasta_det", "АС39.251217.01"),
    ("Irrigator_500", "АС25.260507.01"),
    ("Irrigator_1000", "АС25.260507.01"),
    ("irrigator_new_1", "АС25.260507.01"),
    ("irrigator_new_05", "АС25.260507.01"),
    ("OralLubrikant", "АС00.260129.1020"),
    ("Oral_cherry", "АС00.260129.1274"),
    ("spray_hedonisme", "АС00.260130.1314"),
    ("OptikaSpray_new", "АС00/240312/13"),
    ("CrioGel1l", "АС00.240424.02"),
    ("CrioGel_5", "АС00.240424.02"),
    ("Crio_L25(new)", "АС21.250305.01"),
    ("CrioL50", "АС21.250305.01"),
    ("cryolipolysis25", "АС21.250305.01"),
    ("Cryolipolysis50", "АС21.250305.01"),
    ("энзимная черная мужская", "АС00.260227.1488"),
    ("энзимная арбуз", "АС00.260226.1504"),
]

# палитра эскалации (по нарастанию)
PALETTE = [(244, 204, 204), (234, 153, 153), (224, 102, 102), (204, 0, 0)]

# НАБОРЫ (несколько рецептур-единиц в одной карточке): артикул -> список (ярлык, слово-тип единицы).
# Каждая единица ищется в рецептурах по: слово-тип + признак «для животных». Составы/свойства/
# применение единиц складываются в S/T/U ЧЕРЕЗ АБЗАЦ с пометкой. (владелец 2026-11-03)
ANIMAL_WORDS = ("животн", "собак", "кош", "зоо", "питом")
COMPOSITE = {
    "animal_nabor": [("Спрей", "спрей"), ("Гель", "гель"), ("Паста", "паст")],
}


@dataclass(frozen=True)
class MailboxCfg:
    name: str
    host: str
    user: str
    password: str
    default_trash: str
    priority: int  # выше — предпочтительнее при одинаковой дате отчёта


@dataclass(frozen=True)
class RecipeEmail:
    mailbox: str
    uid: str
    subject: str
    report_date: tuple[int, int, int]
    priority: int

    @property
    def date_iso(self) -> str:
        if self.report_date == (0, 0, 0):
            return ""
        y, m, d = self.report_date
        return f"{y:04d}-{m:02d}-{d:02d}"


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, msg: str) -> None:
        self.lines.append(msg)
        print(msg, file=sys.stderr, flush=True)

    def save(self, path: str) -> None:
        if not path:
            return
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
            os.chmod(p, 0o600)
        except OSError:
            pass


def _dh(v: Any) -> str:
    if not v:
        return ""
    return "".join(
        p.decode(e or "utf-8", "ignore") if isinstance(p, bytes) else str(p)
        for p, e in decode_header(v)
    )


def norm(s: str | None) -> str:
    """Для сравнения: пробелы/переносы/регистр расхождением не считаем."""
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def code_for(cell: str | None) -> tuple[str | None, str | None]:
    c = (cell or "").strip()
    for key, code in MAP:
        if c.startswith(key):
            return key, code
    return None, None


def _is_animal(nm: str) -> bool:
    return any(w in nm for w in ANIMAL_WORDS)


def composite_fields(units: list[tuple[str, str]], data: dict[str, dict[str, str]]):
    """Для набора: по каждой единице найти рецептуру (слово-тип + «для животных»),
    собрать значения в {dk: 'Ярлык: текст\\n\\nЯрлык2: ...'}. Вернуть (srcvals, found, missing)."""
    found, missing = [], []
    for label, typeword in units:
        hit = None
        for _code, d in data.items():
            nm = (d.get("name") or "").lower()
            if typeword in nm and _is_animal(nm):
                hit = (label, d)
                break
        if hit:
            found.append(hit)
        else:
            missing.append(label)
    srcvals = {}
    for _lbl, _col, dk in FIELDS:
        parts = [f"{lbl}: {d[dk]}" for lbl, d in found if d.get(dk)]
        srcvals[dk] = "\n\n".join(parts)
    return srcvals, [l for l, _ in found], missing


def _load_json_file(path: str) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def load_mailboxes() -> list[MailboxCfg]:
    rop_cfg = _load_json_file(ROP_CFG_PATH)
    boxes: list[MailboxCfg] = []

    y_host = os.environ.get("ROP_IMAP_HOST") or rop_cfg.get("Y_HOST") or "imap.yandex.ru"
    y_user = os.environ.get("ROP_USER") or rop_cfg.get("Y_USER") or ""
    y_pw = os.environ.get("ROP_APP_PASS") or rop_cfg.get("Y_PW") or ""
    if y_user and y_pw:
        boxes.append(
            MailboxCfg(
                name="rop_mp",
                host=y_host,
                user=y_user,
                password=y_pw,
                default_trash=os.environ.get("ROP_TRASH", DEFAULT_ROP_TRASH),
                priority=2,
            )
        )

    m_host = os.environ.get("MAILRU_HOST") or rop_cfg.get("M_HOST") or "imap.mail.ru"
    m_user = os.environ.get("MAILRU_USER") or rop_cfg.get("M_USER") or ""
    m_pw = os.environ.get("MAILRU_APP_PASS") or rop_cfg.get("M_PW") or ""
    if m_user and m_pw:
        boxes.append(
            MailboxCfg(
                name="mailru",
                host=m_host,
                user=m_user,
                password=m_pw,
                default_trash=os.environ.get("MAILRU_TRASH", DEFAULT_MAILRU_TRASH),
                priority=1,
            )
        )

    return boxes


def load_gsheets_sa() -> dict[str, Any]:
    raw: Any = os.environ.get("GSHEETS_SA_JSON")
    if not raw:
        jobs_cfg = _load_json_file(JOBS_CFG_PATH)
        raw = jobs_cfg.get("GSHEETS_SA_JSON")
    if not raw:
        raise RuntimeError("Не найден GSHEETS_SA_JSON (ни в env, ни в config.json)")
    if isinstance(raw, dict):
        return raw
    return json.loads(raw)


def parse_report_date(subject: str) -> tuple[int, int, int]:
    m = re.search(r"от\s+(\d{2})\.(\d{2})\.(\d{4})", subject, flags=re.IGNORECASE)
    if not m:
        return (0, 0, 0)
    return (int(m.group(3)), int(m.group(2)), int(m.group(1)))


def is_recipe_email(sender_hdr: str, subject: str) -> bool:
    if SENDER.lower() not in (sender_hdr or "").lower():
        return False
    return (subject or "").strip().lower().startswith(SUBJECT_PREFIX)


def select_candidates(emails: list[RecipeEmail]) -> list[RecipeEmail]:
    """Сортирует письма-рецептуры от самых свежих к старым (при равенстве дат — приоритет rop_mp)."""
    def _uid_num(u: str) -> int:
        return int(u) if u.isdigit() else 0

    return sorted(
        emails,
        key=lambda e: (e.report_date, e.priority, _uid_num(e.uid)),
        reverse=True,
    )


def emails_to_trash(
    all_emails: list[RecipeEmail],
    reconciled_date: tuple[int, int, int],
    chosen: RecipeEmail | None = None,
) -> list[RecipeEmail]:
    """Отбирает только письма-рецептуры, дата которых <= сверенной (плюс выбранное письмо)."""
    result: list[RecipeEmail] = []
    for e in all_emails:
        if chosen is not None and e.mailbox == chosen.mailbox and e.uid == chosen.uid:
            result.append(e)
        elif (
            reconciled_date > (0, 0, 0)
            and e.report_date > (0, 0, 0)
            and e.report_date <= reconciled_date
        ):
            result.append(e)
    return result


def imap_connect(box: MailboxCfg) -> imaplib.IMAP4_SSL:
    last_err: Exception | None = None
    for attempt in range(1, IMAP_RETRIES + 1):
        try:
            ctx = ssl.create_default_context()
            conn = imaplib.IMAP4_SSL(box.host, timeout=IMAP_TIMEOUT, ssl_context=ctx)
            conn.login(box.user, box.password)
            return conn
        except Exception as exc:
            last_err = exc
            if attempt < IMAP_RETRIES:
                time.sleep(3 * attempt)
    assert last_err is not None
    raise last_err


def _extract_fetch_bytes(fetch_data: list[Any]) -> bytes:
    for item in fetch_data or []:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], bytes):
            return item[1]
    return b""


def scan_mailbox_recipes(conn: imaplib.IMAP4_SSL, box: MailboxCfg) -> list[RecipeEmail]:
    typ, _ = conn.select("INBOX", readonly=True)
    if typ != "OK":
        raise RuntimeError(f"{box.name}: не удалось открыть INBOX ({typ})")
    typ, data = conn.uid("search", None, "FROM", SENDER)
    if typ != "OK":
        raise RuntimeError(f"{box.name}: ошибка UID SEARCH ({typ})")
    raw_uids = data[0].split() if data and data[0] else []
    found: list[RecipeEmail] = []
    for raw_uid in raw_uids:
        uid = raw_uid.decode("ascii", "ignore")
        typ, fetched = conn.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
        if typ != "OK":
            continue
        hdr_bytes = _extract_fetch_bytes(fetched)
        if not hdr_bytes:
            continue
        msg = email.message_from_bytes(hdr_bytes)
        from_hdr = _dh(msg.get("From", ""))
        subj = _dh(msg.get("Subject", "")).strip()
        if not is_recipe_email(from_hdr, subj):
            continue
        found.append(
            RecipeEmail(
                mailbox=box.name,
                uid=uid,
                subject=subj,
                report_date=parse_report_date(subj),
                priority=box.priority,
            )
        )
    return found


def resolve_trash_folder(conn: imaplib.IMAP4_SSL, default_trash: str) -> str:
    """Проверяет default_trash, при необходимости ищет папку с флагом \\Trash."""
    try:
        typ, lines = conn.list()
        if typ == "OK" and lines:
            listed_names: list[str] = []
            trash_attr_name: str | None = None
            for raw in lines:
                line = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
                m = re.match(r'\(([^)]*)\)\s+"[^"]*"\s+(?:"([^"]+)"|(\S+))', line)
                if not m:
                    continue
                attrs = m.group(1)
                name = m.group(2) or m.group(3) or ""
                listed_names.append(name)
                if "\\trash" in attrs.lower() and not trash_attr_name:
                    trash_attr_name = name
            if default_trash in listed_names:
                return default_trash
            if trash_attr_name:
                return trash_attr_name
    except Exception:
        pass
    return default_trash


def _quote_mailbox(name: str) -> str:
    if " " in name and not (name.startswith('"') and name.endswith('"')):
        return f'"{name}"'
    return name


def download_xlsx(conn: imaplib.IMAP4_SSL, uid: str) -> str | None:
    conn.select("INBOX", readonly=True)
    typ, fetched = conn.uid("fetch", uid, "(BODY.PEEK[])")
    if typ != "OK":
        return None
    raw_msg = _extract_fetch_bytes(fetched)
    if not raw_msg:
        return None
    msg = email.message_from_bytes(raw_msg)
    for part in msg.walk():
        fn = part.get_filename()
        if fn and _dh(fn).lower().endswith((".xlsx", ".xls")):
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            tmp = tempfile.NamedTemporaryFile(prefix="recipes_1c_", suffix=".xlsx", delete=False)
            try:
                tmp.write(payload)
            finally:
                tmp.close()
            return tmp.name
    return None


def move_emails_to_trash(
    conn: imaplib.IMAP4_SSL,
    box: MailboxCfg,
    items: list[RecipeEmail],
) -> tuple[list[dict[str, str]], list[str]]:
    """Отмечает \\Seen, копирует в Корзину, и ТОЛЬКО после OK помечает \\Deleted + EXPUNGE."""
    moved: list[dict[str, str]] = []
    errors: list[str] = []
    if not items:
        return moved, errors
    trash_folder = resolve_trash_folder(conn, box.default_trash)
    trash_arg = _quote_mailbox(trash_folder)

    typ, _ = conn.select("INBOX", readonly=False)
    if typ != "OK":
        errors.append(f"{box.name}: не удалось открыть INBOX на запись ({typ})")
        return moved, errors

    copied_any = False
    for item in items:
        conn.uid("store", item.uid, "+FLAGS.SILENT", "(\\Seen)")
        typ_copy, resp_copy = conn.uid("copy", item.uid, trash_arg)
        if typ_copy != "OK":
            errors.append(
                f"{box.name}: не удалось скопировать UID {item.uid} в {trash_folder}: {resp_copy}"
            )
            continue
        typ_del, resp_del = conn.uid("store", item.uid, "+FLAGS.SILENT", "(\\Deleted)")
        if typ_del != "OK":
            errors.append(
                f"{box.name}: не удалось пометить \\Deleted UID {item.uid}: {resp_del}"
            )
            continue
        copied_any = True
        moved.append(
            {
                "uid": item.uid,
                "subject": item.subject,
                "date": item.date_iso,
                "trash": trash_folder,
            }
        )
    if copied_any:
        conn.expunge()
    return moved, errors


def parse_1c(path: str) -> dict[str, dict[str, str]]:
    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        data: dict[str, dict[str, str]] = {}
        for r in ws.iter_rows(min_row=2, values_only=True):
            if not r or len(r) < 6:
                continue
            name = r[1]
            if not name:
                continue
            code = str(name).split(",")[-1].strip().replace(" ", "")
            data[code] = {
                "sostav": (r[3] or "").strip(),
                "opisanie": (r[4] or "").strip(),
                "sposob": (r[5] or "").strip(),
                "name": str(name),  # полное имя рецептуры — нужно для поиска единиц набора
            }
        return data
    finally:
        wb.close()


def color_level(bg: dict[str, Any] | None) -> int:
    """Текущий уровень заливки: -1 нет/белая, 0..3 по палитре."""
    if not bg:
        return -1
    r = round(bg.get("red", 0) * 255)
    g = round(bg.get("green", 0) * 255)
    b = round(bg.get("blue", 0) * 255)
    for i, (R, G, B) in enumerate(PALETTE):
        if abs(r - R) <= 8 and abs(g - G) <= 8 and abs(b - B) <= 8:
            return i
    return -1  # белая или любая другая = считаем «снято»


def _cell_req(sheet_id: int, ridx: int, col: int, value: str, level: int | None) -> dict[str, Any]:
    """updateCells: значение + (опц.) цвет заливки + шрифт 7 + OVERFLOW.
    Прочие свойства ячейки (границы, выравнивание) и высота строки не трогаются."""
    fmt: dict[str, Any] = {
        "textFormat": {"fontSize": 7},
        "wrapStrategy": "OVERFLOW_CELL",
    }
    mask = "userEnteredValue,userEnteredFormat.textFormat.fontSize,userEnteredFormat.wrapStrategy"
    if level is not None:
        R, G, B = PALETTE[level]
        fmt["backgroundColor"] = {"red": R / 255, "green": G / 255, "blue": B / 255}
        mask += ",userEnteredFormat.backgroundColor"
    return {
        "updateCells": {
            "rows": [
                {
                    "values": [
                        {
                            "userEnteredValue": {"stringValue": value},
                            "userEnteredFormat": fmt,
                        }
                    ]
                }
            ],
            "fields": mask,
            "start": {"sheetId": sheet_id, "rowIndex": ridx, "columnIndex": col},
        }
    }


def reconcile_rows(
    sheet_id: int,
    rowdata: list[dict[str, Any]],
    data: dict[str, dict[str, str]],
    log: _Logger,
) -> tuple[list[dict[str, Any]], list[str], list[str], list[str], list[str]]:
    requests: list[dict[str, Any]] = []
    filled: list[str] = []
    changed: list[str] = []
    unchanged: list[str] = []
    problems: list[str] = []

    for ridx, row in enumerate(rowdata):
        cells = row.get("values", [])
        art = cells[COL_ART].get("formattedValue", "") if len(cells) > COL_ART else ""
        if not art.strip():
            continue
        comp_key = next((ck for ck in COMPOSITE if art.strip().startswith(ck)), None)
        if comp_key:
            srcvals, found, missing = composite_fields(COMPOSITE[comp_key], data)
            key = comp_key
            if missing:
                log.info(f"  [набор {comp_key}] единицы НЕ найдены в рецептурах: {missing}")
            if not found:
                problems.append(f"стр.{ridx+1} {comp_key}: ни одной единицы набора нет в выгрузке 1С")
                continue
        else:
            key, code = code_for(art)
            if not key:
                continue
            if code not in data:
                problems.append(f"стр.{ridx+1} {key}: кода {code} нет в выгрузке 1С")
                continue
            srcvals = {dk: data[code][dk] for _lbl, _col, dk in FIELDS}

        for label, col, dk in FIELDS:
            new = srcvals.get(dk, "")
            cur = cells[col].get("formattedValue", "") if len(cells) > col else ""
            bg = cells[col].get("userEnteredFormat", {}).get("backgroundColor") if len(cells) > col else None
            if not new:
                continue
            if not cur.strip():
                filled.append(f"стр.{ridx+1} {key} / {label}")
                requests.append(_cell_req(sheet_id, ridx, col, new, level=None))
            elif norm(cur) != norm(new):
                lvl = color_level(bg)
                new_lvl = min((lvl if lvl >= 0 else -1) + 1, 3)
                changed.append(f"стр.{ridx+1} {key} / {label} (заливка ур.{new_lvl})")
                requests.append(_cell_req(sheet_id, ridx, col, new, level=new_lvl))
            else:
                unchanged.append(f"{key}/{label}")

    return requests, filled, changed, unchanged, problems


def _load_last_reconciled_date() -> tuple[int, int, int]:
    st = _load_json_file(STATE_PATH)
    val = st.get("last_reconciled_date", "")
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", str(val))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def _save_state(reconciled_date: tuple[int, int, int], subject: str, source_mailbox: str) -> None:
    if not STATE_PATH or reconciled_date == (0, 0, 0):
        return
    p = Path(STATE_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    y, m, d = reconciled_date
    payload = {
        "last_reconciled_date": f"{y:04d}-{m:02d}-{d:02d}",
        "last_subject": subject,
        "last_source_mailbox": source_mailbox,
        "updated_at": datetime.now(MSK).isoformat(timespec="seconds"),
    }
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def _save_last_json(result: dict[str, Any]) -> None:
    if not LAST_JSON_PATH:
        return
    try:
        p = Path(LAST_JSON_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(p)
    except OSError:
        pass


def _acquire_lock():
    if not LOCK_PATH:
        return None
    p = Path(LOCK_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    fh = open(p, "w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return False
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


def run() -> dict[str, Any]:
    dry_run = os.environ.get("DRY_RUN") == "1"
    keep_email = os.environ.get("KEEP_RECIPE_EMAIL") == "1"
    log = _Logger()
    ts = datetime.now(MSK).isoformat(timespec="seconds")

    result: dict[str, Any] = {
        "ok": False,
        "dry_run": dry_run,
        "keep_email": keep_email,
        "action": "init",
        "reconciled_date": "",
        "source_mailbox": "",
        "source_subject": "",
        "recipes_count": 0,
        "unchanged": 0,
        "filled": 0,
        "changed": 0,
        "written_cells": 0,
        "problems": [],
        "found_emails": {},
        "trashed": {},
        "would_trash": {},
        "mailbox_errors": [],
        "ts": ts,
    }

    lock_fh = _acquire_lock()
    if lock_fh is False:
        log.info("Другой экземпляр recipes_1c.py уже работает — выходим.")
        result["ok"] = True
        result["action"] = "already_running"
        return result

    conns: dict[str, imaplib.IMAP4_SSL] = {}
    box_map: dict[str, MailboxCfg] = {}
    xlsx_path: str | None = None

    try:
        log.info(f"[{ts}] Режим: {'DRY-RUN (ничего не меняю)' if dry_run else 'БОЕВОЙ'}")
        boxes = load_mailboxes()
        if not boxes:
            raise RuntimeError("Не настроен ни один почтовый ящик (rop_mp / mailru)")

        all_emails: list[RecipeEmail] = []
        for box in boxes:
            box_map[box.name] = box
            try:
                conn = imap_connect(box)
                conns[box.name] = conn
                found = scan_mailbox_recipes(conn, box)
                all_emails.extend(found)
                result["found_emails"][box.name] = [
                    {"uid": e.uid, "subject": e.subject, "date": e.date_iso} for e in found
                ]
                log.info(f"Ящик {box.name} ({box.user}): найдено писем-рецептур = {len(found)}")
                for e in found:
                    log.info(f"  - UID {e.uid}: «{e.subject}» ({e.date_iso or 'без даты'})")
            except Exception as exc:
                err = f"{box.name}: {exc}"
                result["mailbox_errors"].append(err)
                log.info(f"[!] Ошибка IMAP {err}")

        if not conns:
            raise RuntimeError("Не удалось подключиться ни к одному почтовому ящику")

        if not all_emails:
            log.info("Писем-рецептур во входящих нет — выходим, ничего не делаю.")
            result["action"] = "no_email"
            result["ok"] = len(result["mailbox_errors"]) == 0
            return result

        candidates = select_candidates(all_emails)
        top = candidates[0]
        prev_reconciled = _load_last_reconciled_date()

        # Защита от отката: если самое свежее письмо в ящиках строго старше уже сверенной даты
        if (
            prev_reconciled > (0, 0, 0)
            and top.report_date > (0, 0, 0)
            and top.report_date < prev_reconciled
        ):
            prev_iso = f"{prev_reconciled[0]:04d}-{prev_reconciled[1]:02d}-{prev_reconciled[2]:02d}"
            log.info(
                f"Самое свежее письмо ({top.date_iso}) старше уже сверенной выгрузки ({prev_iso}) — "
                "таблицу не трогаю, переношу устаревшие дубли в Корзину."
            )
            result["action"] = "superseded_cleanup"
            result["reconciled_date"] = prev_iso
            targets = emails_to_trash(all_emails, prev_reconciled, chosen=None)
            _handle_cleanup(targets, conns, box_map, dry_run, keep_email, result, log)
            result["ok"] = len(result["mailbox_errors"]) == 0
            return result

        # Выбираем самое свежее письмо, у которого есть вложение .xlsx/.xls
        chosen: RecipeEmail | None = None
        for cand in candidates:
            path = download_xlsx(conns[cand.mailbox], cand.uid)
            if path:
                chosen = cand
                xlsx_path = path
                break
            log.info(f"  [!] В письме {cand.mailbox} UID {cand.uid} («{cand.subject}») нет вложения xlsx.")

        if not chosen or not xlsx_path:
            log.info("Ни в одном письме-рецептуре нет вложения xlsx — письма НЕ трогаю.")
            result["action"] = "no_attachment"
            result["problems"].append("Во вложении писем-рецептур нет файла xlsx")
            result["ok"] = False
            return result

        result["source_mailbox"] = chosen.mailbox
        result["source_subject"] = chosen.subject
        result["reconciled_date"] = chosen.date_iso
        log.info(f"Выбрано свежее письмо: [{chosen.mailbox}] UID {chosen.uid} «{chosen.subject}»")

        data = parse_1c(xlsx_path)
        result["recipes_count"] = len(data)
        log.info(f"Рецептур в выгрузке: {len(data)}")
        if not data:
            result["action"] = "empty_xlsx"
            result["problems"].append("Выгрузка 1С пустая (0 рецептур)")
            result["ok"] = False
            return result

        sa_info = load_gsheets_sa()
        creds = Credentials.from_service_account_info(
            sa_info, scopes=["https://www.googleapis.com/auth/spreadsheets"]
        )
        svc = build("sheets", "v4", credentials=creds, cache_discovery=False)

        meta = svc.spreadsheets().get(
            spreadsheetId=SPREADSHEET_ID, fields="sheets.properties"
        ).execute()
        sheet_id = next(
            s["properties"]["sheetId"]
            for s in meta["sheets"]
            if s["properties"]["title"] == SHEET_NAME
        )

        grid = svc.spreadsheets().get(
            spreadsheetId=SPREADSHEET_ID,
            ranges=[SHEET_RANGE],
            includeGridData=True,
            fields="sheets.data.rowData.values(formattedValue,userEnteredFormat.backgroundColor)",
        ).execute()
        rowdata = grid["sheets"][0]["data"][0].get("rowData", [])

        requests, filled, changed, unchanged, problems = reconcile_rows(sheet_id, rowdata, data, log)
        result["unchanged"] = len(unchanged)
        result["filled"] = len(filled)
        result["changed"] = len(changed)
        result["problems"] = problems

        log.info(
            f"Сверка: совпало {len(unchanged)}, заполнено новых {len(filled)}, изменено {len(changed)}"
        )
        for x in filled:
            log.info(f"  [заполнено] {x}")
        for x in changed:
            log.info(f"  [ИЗМЕНЕНО] {x}")
        for x in problems:
            log.info(f"  [!] {x}")

        if not requests:
            log.info("Изменений в МАТРИЦА нет.")
        elif dry_run:
            log.info(f"DRY-RUN: записал бы {len(requests)} ячеек, но ничего не трогаю.")
        else:
            svc.spreadsheets().batchUpdate(
                spreadsheetId=SPREADSHEET_ID, body={"requests": requests}
            ).execute()
            result["written_cells"] = len(requests)
            log.info(f"Записано ячеек: {len(requests)}.")

        if problems:
            log.info("Есть нерешённые связки — письма НЕ удаляю, оставляю в INBOX.")
            result["action"] = "reconciled_with_problems"
            result["ok"] = False
            return result

        if not dry_run and chosen.report_date > (0, 0, 0):
            if chosen.report_date >= prev_reconciled:
                _save_state(chosen.report_date, chosen.subject, chosen.mailbox)

        targets = emails_to_trash(all_emails, chosen.report_date, chosen=chosen)
        _handle_cleanup(targets, conns, box_map, dry_run, keep_email, result, log)
        result["action"] = "dry_run" if dry_run else "reconciled"
        result["ok"] = len(result["mailbox_errors"]) == 0
        return result

    except Exception as exc:
        result["action"] = "error"
        result["error"] = str(exc)
        result["ok"] = False
        log.info(f"[ERROR] {exc}")
        return result
    finally:
        if xlsx_path:
            try:
                os.unlink(xlsx_path)
            except OSError:
                pass
        for name, conn in conns.items():
            try:
                conn.logout()
            except Exception:
                pass
        if lock_fh and lock_fh is not False:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass
        if not dry_run:
            _save_last_json(result)
            log.save(LAST_LOG_PATH)


def _handle_cleanup(
    targets: list[RecipeEmail],
    conns: dict[str, imaplib.IMAP4_SSL],
    box_map: dict[str, MailboxCfg],
    dry_run: bool,
    keep_email: bool,
    result: dict[str, Any],
    log: _Logger,
) -> None:
    by_box: dict[str, list[RecipeEmail]] = {}
    for item in targets:
        by_box.setdefault(item.mailbox, []).append(item)

    if dry_run:
        for mb, items in by_box.items():
            trash_folder = resolve_trash_folder(conns[mb], box_map[mb].default_trash)
            result["would_trash"][mb] = [
                {"uid": e.uid, "subject": e.subject, "date": e.date_iso, "trash": trash_folder}
                for e in items
            ]
            log.info(
                f"DRY-RUN: в {mb} перенёс бы {len(items)} писем в «{trash_folder}»: "
                + ", ".join(f"UID {e.uid} ({e.date_iso})" for e in items)
            )
        return

    if keep_email:
        log.info("KEEP_RECIPE_EMAIL=1 — письма рецептур ОСТАВЛЯЮ в INBOX.")
        return

    for mb, items in by_box.items():
        moved, errs = move_emails_to_trash(conns[mb], box_map[mb], items)
        if moved:
            result["trashed"][mb] = moved
            log.info(
                f"Ящик {mb}: перенесено в Корзину ({len(moved)}): "
                + ", ".join(f"UID {m['uid']} ({m['date']})" for m in moved)
            )
        if errs:
            result["mailbox_errors"].extend(errs)
            for err in errs:
                log.info(f"[!] Ошибка переноса: {err}")


def main() -> None:
    result = run()
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if not result.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    main()
