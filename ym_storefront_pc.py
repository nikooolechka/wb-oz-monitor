"""Read only the seller's storefront offers. Invoked on an assigned Windows agent."""
import concurrent.futures
import datetime
import json
import os
import re
import time
import urllib.parse
import urllib.request

BUSINESS = "2489351"
MARKER = "YM_STOREFRONT_V1="
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
           "Accept-Language": "ru-RU,ru;q=0.9", "Cookie": "yandex_gid=213"}
IDENTITIES = {"AF-BOT": ("af-bot", "af-bot"), "Lazareva": ("servaf", "lazareva")}
OFF_STATUSES = {
    "NO_STOCKS",
    "DISABLED_AUTOMATICALLY",
    "DISABLED_BY_PARTNER",
    "DISABLED_BY_MARKET",
    "ARCHIVED",
    "REJECTED_BY_MARKET",
}

# The same seller and Partner market SKU were verified on the live card on 23 November.
STOREFRONT_ALIASES = {("Dental_100_zemlyanika", "5942516064"): "Dental_100_klubnika"}

def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())

def price_value(field):
    amount = field["amount"]
    if amount.get("currency") not in ("RUR", "RUB") or int(amount.get("fracPart") or 0):
        raise ValueError("currency_or_fraction")
    value = int(amount["intPart"])
    if value <= 0:
        raise ValueError("nonpositive_price")
    return value

def parse_offer(raw, item):
    pairs = set()
    for match in re.finditer(r'"productServiceSnippets"\s*:\s*(?=\{)', raw):
        collection, _ = json.JSONDecoder().raw_decode(raw, match.end())
        for obj in collection.values():
            snippet = obj.get("productSnippet", {})
            if snippet.get("type") != "MODEL_CARD_LAYOUT":
                continue
            payload = snippet.get("productPayload", {})
            tracking = snippet.get("baobabPayload", {})
            seller = payload.get("targetLinkParams", {}).get("offerLinkParams", {}).get("businessId")
            if str(seller) != BUSINESS or str(tracking.get("marketSku")) != item["sku"]:
                continue
            article = tracking.get("shopSku") or ""
            alias = STOREFRONT_ALIASES.get((item["article"], item["sku"]))
            if norm(article) != norm(item["article"]) and not (alias and article == alias):
                continue
            price = payload.get("price", {})
            actual = price_value(price["actualPrice"])
            old = price_value(price["oldPrice"]) if price.get("oldPrice") else actual
            if actual > old:
                raise ValueError("conflicting_price")
            pairs.add((old, actual))
    if item["status"] in OFF_STATUSES and not pairs:
        # Unavailable is attested by the store's Partner API, not absence of markup.
        return {"state": "no_stock"}
    if item["status"] == "PUBLISHED" and len(pairs) == 1:
        q, r = pairs.pop()
        return {"state": "priced", "q": q, "r": r}
    raise ValueError("offer_status_conflict" if pairs else "own_offer_missing")

def read_card(item):
    url = item["url"]
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "market.yandex.ru" or not re.fullmatch(r"/(?:card|product)/[^/]+/\d+/?", parts.path):
        return {"state": "error", "reason": "invalid_card_link"}
    for attempt in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=12) as response:
                final = urllib.parse.urlsplit(response.url)
                if final.netloc != parts.netloc or final.path.rstrip("/").split("/")[-1] != parts.path.rstrip("/").split("/")[-1]:
                    raise ValueError("unexpected_card_redirect")
                raw = response.read(9_000_001).decode("utf-8", errors="replace")
            if len(raw) < 50000 or len(raw) >= 9_000_001 or not any(k in raw for k in ['"productServiceSnippets"', '"relCanonical"', '"Product"']):
                raise ValueError("incomplete_card")
            return parse_offer(raw, item)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            reason = str(exc)[:90] if isinstance(exc, ValueError) else type(exc).__name__
            if attempt == 0:
                time.sleep(2)
    return {"state": "error", "reason": reason}

def run(job):
    who = tuple(os.environ.get(k, "").lower() for k in ("COMPUTERNAME", "USERNAME"))
    if who != IDENTITIES[job["node"]]:
        raise RuntimeError("wrong_worker")
    items = job["items"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        rows = dict(zip((i["article"] for i in items), pool.map(read_card, items)))
    result = {"nonce": job["nonce"], "node": job["node"], "host": who[0],
              "collected_at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "rows": rows}
    print(MARKER + json.dumps(result, ensure_ascii=True, separators=(",", ":")), flush=True)
