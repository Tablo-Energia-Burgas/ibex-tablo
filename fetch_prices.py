#!/usr/bin/env python3
"""Тегли цените „Ден напред“ за България от ENTSO-E и ги записва в data.json.

Нужен е API ключ в променливата на средата ENTSOE_TOKEN.
Използва само стандартната библиотека на Python 3.9+.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API = "https://web-api.tp.entsoe.eu/api"
DOMAIN = "10YCA-BULGARIA-R"  # ценова зона България
TZ = ZoneInfo("Europe/Sofia")
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")
FETCH_DAYS_BACK = 35      # колко дни назад се теглят при всяко пускане
INITIAL_DAYS_BACK = 360   # колко дни назад се теглят при първото пускане (ENTSO-E позволява до 1 година)
HISTORY_DAYS = 800        # колко дни се пазят във файла
RETRY_WAITS = (10, 30, 60, 120)  # секунди изчакване между опитите за връзка


def local(tag):
    return tag.split("}")[-1]


def children(el, name):
    return [c for c in el if local(c.tag) == name]


def child(el, name):
    found = children(el, name)
    return found[0] if found else None


def local_midnight_utc(d):
    return datetime(d.year, d.month, d.day, tzinfo=TZ).astimezone(timezone.utc)


def fetch_xml(token, start, end):
    params = {
        "securityToken": token,
        "documentType": "A44",
        "in_Domain": DOMAIN,
        "out_Domain": DOMAIN,
        "periodStart": start.strftime("%Y%m%d%H%M"),
        "periodEnd": end.strftime("%Y%m%d%H%M"),
    }
    url = API + "?" + urllib.parse.urlencode(params)
    last_error = None
    for wait in RETRY_WAITS + (None,):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ibex-tablo/1.0"})
            with urllib.request.urlopen(req, timeout=90) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            # 400 често носи обяснение (например „няма данни“) в тялото
            if e.code == 400 and "Acknowledgement_MarketDocument" in body:
                return body
            last_error = "HTTP %s: %s" % (e.code, body[:300])
            if e.code in (401, 403):
                break
        except Exception as e:  # мрежова грешка
            last_error = str(e)
        if wait is not None:
            print("Неуспешен опит (%s). Нов опит след %d сек." % (last_error, wait))
            time.sleep(wait)
    raise RuntimeError("Грешка при връзка с ENTSO-E: %s" % last_error)


def parse(xml_text):
    """Връща (слотове, съобщение). Слотовете са речник: начало на 15 мин. (UTC) -> цена."""
    root = ET.fromstring(xml_text)
    if local(root.tag) == "Acknowledgement_MarketDocument":
        reason = child(root, "Reason")
        text = child(reason, "text").text if reason is not None and child(reason, "text") is not None else ""
        return {}, text or "Няма данни"
    slots = {}
    for ts in root.iter():
        if local(ts.tag) != "TimeSeries":
            continue
        for period in children(ts, "Period"):
            interval = child(period, "timeInterval")
            start = datetime.strptime(child(interval, "start").text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            end = datetime.strptime(child(interval, "end").text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            res = child(period, "resolution").text  # PT15M, PT30M, PT60M
            minutes = int(res[2:-1])
            points = {}
            for pt in children(period, "Point"):
                points[int(child(pt, "position").text)] = float(child(pt, "price.amount").text)
            total = int((end - start).total_seconds() // 60 // minutes)
            prev = None
            for pos in range(1, total + 1):
                price = points.get(pos, prev)  # липсваща позиция = същата цена като предишната
                if price is None:
                    continue
                prev = price
                t0 = start + timedelta(minutes=(pos - 1) * minutes)
                for k in range(minutes // 15):
                    slots[t0 + timedelta(minutes=15 * k)] = price
    return slots, ""


def hourly(slots):
    """Групира 15-минутните цени по местен час (средно). Връща {дата: [24 стойности]}."""
    groups = defaultdict(list)
    for t, price in slots.items():
        lt = t.astimezone(TZ)
        groups[(lt.date(), lt.hour)].append(price)
    days = {}
    for (d, h), values in groups.items():
        arr = days.setdefault(d.isoformat(), [None] * 24)
        arr[h] = round(sum(values) / len(values), 2)
    return days


def merge(old, fresh):
    """Добавя новите цени към старите. Липсващ час в новите не изтрива вече записана цена.

    Денят в ENTSO-E започва в 01:00 българско време, затова първият час на най-стария
    изтеглен ден винаги липсва.
    """
    days = dict(old)
    for d, values in fresh.items():
        before = old.get(d) or [None] * 24
        days[d] = [b if v is None else v for v, b in zip(values, before)]
    return days


def load_existing():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    token = os.environ.get("ENTSOE_TOKEN", "").strip()
    if not token:
        print("Липсва ENTSOE_TOKEN (API ключ от ENTSO-E).", file=sys.stderr)
        return 1

    today = datetime.now(TZ).date()
    # При първо пускане се тегли цялата история (до 1 година назад), после само последните дни.
    have = len(load_existing().get("days", {}))
    back = FETCH_DAYS_BACK if have >= 300 else INITIAL_DAYS_BACK
    print("Теглене на %d дни назад (налични дни във файла: %d)" % (back, have))
    start = local_midnight_utc(today - timedelta(days=back))
    slots = {}
    for offset in (2, 1):  # първо опитваме с утрешния ден, после без него
        end = local_midnight_utc(today + timedelta(days=offset))
        slots, message = parse(fetch_xml(token, start, end))
        if slots:
            break
        print("Няма данни до +%d дни: %s" % (offset, message))
    if not slots:
        print("ENTSO-E не върна цени.", file=sys.stderr)
        return 1

    fresh = hourly(slots)
    old = load_existing()
    days = merge(old.get("days", {}), fresh)
    cutoff = (today - timedelta(days=HISTORY_DAYS)).isoformat()
    days = {d: v for d, v in sorted(days.items()) if d >= cutoff}

    if days == old.get("days"):
        print("Няма промени в цените.")
        return 0

    out = {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "ENTSO-E Transparency Platform, Day-ahead prices, BG",
        "unit": "EUR/MWh",
        "days": days,
    }
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    print("Записани дни: %d (последен: %s)" % (len(days), max(days)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
