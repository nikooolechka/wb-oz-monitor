"""Route a read-only storefront batch through the existing private Windows agents."""
import base64
import datetime as dt
import gzip
import json
import re
import time
import urllib.parse
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

CONTROL = "https://sheets.googleapis.com/v4/spreadsheets/1Gz0zU-fT34Tr3LG-WSMZFVy5sgAFgjyC880_79S3Wms"
MARKER = "YM_STOREFRONT_V1="
NODES = {"AF-BOT": 2, "Lazareva": 0}
OFF_STATUSES = {
    "NO_STOCKS",
    "DISABLED_AUTOMATICALLY",
    "DISABLED_BY_PARTNER",
    "DISABLED_BY_MARKET",
    "ARCHIVED",
    "REJECTED_BY_MARKET",
}

def cell(rows, row, col):
    return str(rows[row][col]).strip() if row < len(rows) and col < len(rows[row]) else ""

def available(rows, node, now):
    col = NODES[node]
    match = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", cell(rows, 3, col))
    if not match:
        return False
    beat = dt.datetime.fromisoformat(match[0]).replace(tzinfo=ZoneInfo("Europe/Moscow"))
    if not -3 <= (now - beat).total_seconds() <= 135:
        return False
    if cell(rows, 1, col) or re.search(r"started|running|working|busy|выполня", cell(rows, 2, col), re.I):
        return False
    if node == "Lazareva":
        request, status = cell(rows, 1, 4), cell(rows, 2, 4)
        if request and not (status.startswith("DONE ") and status.split()[-1] == request.split()[-1]):
            return False
    return True

def command(job):
    source = Path(__file__).with_name("ym_storefront_pc.py").read_bytes()
    source += b"\nrun(" + repr(job).encode("utf-8") + b")\n"
    packed = base64.b64encode(gzip.compress(source)).decode("ascii")
    interpreter = (r"$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" if job["node"] == "AF-BOT"
                   else r"$env:USERPROFILE\asfarm\py\python.exe")
    return ('PS:& "' + interpreter + '" -c "import base64,gzip;exec(gzip.decompress(base64.b64decode(\'' + packed + '\')))"')

def read_rows(gapi):
    return gapi("GET", CONTROL + "/values/" + urllib.parse.quote("Лист1!A1:E4")).get("values", [])

def fetch(gapi, items):
    """Only the cloud writer can commit results. Late responses cannot overwrite the sheet."""
    if not items:
        return {}, [], []
    need = {i["article"]: i for i in items}
    accepted, attempts, messages = {}, [], []
    for node, col in NODES.items():
        now = lambda: dt.datetime.now(dt.timezone.utc)
        queue = read_rows(gapi)
        if not available(queue, node, now()):
            messages.append(node + ": недоступен или занят")
            continue
        job = {"node": node, "nonce": uuid.uuid4().hex, "items": list(need.values())}
        cmd = command(job)
        rng = "Лист1!" + ("C2" if node == "AF-BOT" else "A2")
        if len(cmd) > 26000:
            raise ValueError("Price batch exceeds PC agent capacity")
        if not available(read_rows(gapi), node, now()):
            messages.append(node + ": очередь занята")
            continue
        start = now()
        put = gapi("PUT", CONTROL + "/values/" + urllib.parse.quote(rng) + "?valueInputOption=RAW",
                   {"range": rng, "values": [[cmd]]})
        if put.get("updatedCells") != 1:
            raise RuntimeError("PC queue write not confirmed")
        attempts.append(node)
        deadline = time.monotonic() + 110
        while time.monotonic() < deadline:
            time.sleep(3)
            rows = read_rows(gapi)
            output = cell(rows, 0, col)
            match = re.search(r"^" + MARKER + r"(\{[^\r\n]+\})\s*$", output, re.M)
            if not match:
                continue
            result = json.loads(match[1])
            if result.get("nonce") != job["nonce"] or result.get("node") != node:
                continue
            ts = dt.datetime.fromisoformat(result["collected_at"])
            if not start - dt.timedelta(seconds=10) <= ts <= now() + dt.timedelta(seconds=10):
                messages.append(node + ": неверное время результата")
                break
            if set(result["rows"]) != set(need):
                messages.append(node + ": неполный пакет")
                break
            for article, rec in result["rows"].items():
                state = need[article]["status"]
                priced = state == "PUBLISHED" and rec.get("state") == "priced" and all(type(rec.get(k)) is int for k in ("q", "r")) and 0 < rec["r"] <= rec["q"]
                oos = state in OFF_STATUSES and rec.get("state") == "no_stock"
                if priced or oos:
                    accepted[article] = {**rec, "node": node, "collected_at": result["collected_at"]}
                else:
                    messages.append(article + ": " + str(rec.get("reason", "предложение не подтверждено")))
            break
        else:
            messages.append(node + ": истекло время ожидания")
        need = {a: i for a, i in need.items() if a not in accepted}
        if not need:
            break
    return accepted, attempts, messages
