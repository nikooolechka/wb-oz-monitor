"""Moscow collection windows and independent last-observed timestamps."""
import datetime as dt
import re
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")


def due_window(now):
    local = now.astimezone(MOSCOW)
    day = local.date()
    if local.hour < 9:
        day -= dt.timedelta(days=1)
    hour = 9 if 9 <= local.hour < 15 else 15
    return dt.datetime.combine(day, dt.time(hour), MOSCOW)


def ym_current(health, note, now):
    receipt = health.get("ym_pc", {})
    if not receipt.get("expected") or len(receipt.get("offers", {})) != receipt["expected"]:
        return False
    if any(e["market"] == "ЯМ" for e in health.get("errors", [])):
        return False
    stamp = re.match(r"ЯМ обновлено (\d{4}-\d\d-\d\d \d\d:\d\d)", note)
    if not stamp:
        return False
    try:
        check = dt.datetime.fromisoformat(health.get("ym_checked_at") or health["checked_at"])
        sheet = dt.datetime.fromisoformat(stamp[1]).replace(tzinfo=MOSCOW)
        window = due_window(now)
        return check.tzinfo is not None and window <= check <= now and window <= sheet <= now
    except (KeyError, TypeError, ValueError):
        return False


def update_health(previous, errors, count, now, ym_receipt=None):
    yandex = ym_receipt is not None
    carried = [e for e in previous.get("errors", []) if (e["market"] == "ЯМ") != yandex]
    merged = carried + errors
    old_time = previous.get("checked_at")
    result = {**previous, "errors": merged, "complete": not merged, "written_cells": count,
              "checked_at": now, "hourly_checked_at": previous.get("hourly_checked_at", old_time),
              "ym_checked_at": previous.get("ym_checked_at", old_time) if "ym_pc" in previous else None}
    if yandex:
        result.update(ym_checked_at=now, ym_pc=ym_receipt)
    else:
        result["hourly_checked_at"] = now
    return result
