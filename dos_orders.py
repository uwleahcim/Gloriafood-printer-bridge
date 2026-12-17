"""
DOS POS takeout orders -> the orders table, without printing them.

The DOS POS printer bridge (Ubuntu VM on the Mac Studio, printbridge/) prints
each DOS takeout receipt with a "DOS-YYMMDD###" QR code and serves the orders
it printed at http://<bridge>:8099/dos-orders. Each loop, redo_improved.py
calls upload_dos_orders(), which fetches that feed and writes the orders into
the orders table with id YYMMDD### (see order_codes.py), already marked
fired + printed so fire_orders_improved() never prints them. Scanning the QR
then marks the order ready and texts the customer like a GloriaFood order.

Turned on by dos_feed_url and dos_feed_key in local_secrets.py; when either
is empty this does nothing.
"""

import datetime
import json

import mysql.connector
import pytz
import requests

import local_secrets
import myConst
import order_codes

DOS_RESTAURANT_ID = myConst.DOS_RESTAURANT_ID
LOCAL_TZ = pytz.timezone("America/New_York")

FEED_URL = getattr(local_secrets, "dos_feed_url", "")
FEED_KEY = getattr(local_secrets, "dos_feed_key", "")


def enabled():
    return bool(FEED_URL and FEED_KEY)


def fetch_dos_orders(hours=24, timeout=5):
    """Orders the bridge printed in the last `hours` hours ([] on any error)."""
    if not enabled():
        return []
    try:
        r = requests.get(FEED_URL, params={"hours": hours},
                         headers={"X-Feed-Key": FEED_KEY}, timeout=timeout)
        if r.status_code != 200:
            print(f"[DOS] feed answered HTTP {r.status_code}")
            return []
        return r.json().get("orders", [])
    except requests.exceptions.RequestException as e:
        print(f"[DOS] feed not reachable: {e.__class__.__name__}")
    except ValueError:
        print("[DOS] feed sent something that is not JSON")
    return []


def _phone(digits):
    digits = "".join(ch for ch in str(digits or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return "+1" + digits if len(digits) == 10 else ""


def _items(order):
    items = []
    for i, it in enumerate(order.get("items") or []):
        price = float(it.get("price") or 0)
        qty = int(it.get("quantity") or 1)
        items.append({
            "kitchen_internal_name": it.get("name", ""),
            "id": i + 1,
            "name": it.get("name", ""),
            "total_item_price": price,
            "price": round(price / qty, 2) if qty else price,
            "quantity": qty,
            "instructions": "",
            "type": "item",
            "options": [],
        })
    return items


def to_row(order):
    """The orders-table row for one feed order (None if it can't be used)."""
    order_id = order_codes.parse_scan_code(order.get("code", ""))
    if order_id is None or not order_codes.is_dos_order_id(order_id):
        return None
    try:
        local = datetime.datetime.strptime(f"{order['date']} {order['time']}", "%Y-%m-%d %H:%M")
    except (KeyError, ValueError):
        local = datetime.datetime.now()
    when = LOCAL_TZ.localize(local).astimezone(pytz.utc).replace(tzinfo=None)
    name = str(order.get("name") or "").strip()
    first, _, last = name.partition(" ")
    kind = "delivery" if str(order.get("type", "")).lower() == "delivery" else "pickup"
    return {
        "id": order_id,
        "type": kind,
        "status": "fired",         # fired + printed: fire_orders_improved() skips it
        "printed": 1,
        "payment": "DOS",
        "accepted_at": when,
        "fulfill_at": when,
        "updated_at": when,
        "for_later": 0,
        "instructions": "",
        "restaurant_id": DOS_RESTAURANT_ID,
        "client_id": 0,
        "client_first_name": (first or f"DOS #{order.get('number', '')}")[:30],
        "client_last_name": last[:30],
        "client_email": "",
        "client_phone": _phone(order.get("phone")),
        "ready": 0,
        "total_price": float(order.get("total") or 0),
        "sub_total_price": float(order.get("sub_total") or 0),
        "tax_value": float(order.get("tax") or 0),
        "items": json.dumps(_items(order)),
        "pos_sent": when,
        "pos_send": when,
    }


# A reprint can change the items, total, name or phone; it never moves the
# order back from ready (status, location and scan_time are left alone).
_UPDATE_ON_REPRINT = ("client_first_name", "client_last_name", "client_phone",
                      "total_price", "sub_total_price", "tax_value", "items", "type")


def upload_dos_orders(dry_run=False):
    """Fetch the bridge's DOS orders and upsert them. Returns how many were written."""
    if not enabled():
        return 0
    rows = [r for r in (to_row(o) for o in fetch_dos_orders()) if r]
    if not rows or dry_run:
        for r in rows:
            print(f"[DOS] would upload order {r['id']} ({r['client_phone'] or 'no phone'})")
        return 0
    cols = list(rows[0].keys())
    sql = ("INSERT INTO " + myConst.mysql_orders_table + " (" + ", ".join(cols) + ") VALUES (" +
           ", ".join(["%s"] * len(cols)) + ") ON DUPLICATE KEY UPDATE " +
           ", ".join(f"{c}=VALUES({c})" for c in _UPDATE_ON_REPRINT))
    connection = None
    try:
        connection = mysql.connector.connect(**myConst.mysqlconfig)
        cursor = connection.cursor()
        cursor.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
        connection.commit()
        cursor.close()
        print(f"[DOS] {len(rows)} DOS order(s) in the last day are in the database")
        return len(rows)
    except mysql.connector.Error as e:
        print(f"[DOS] database error: {e}")
        return 0
    finally:
        if connection is not None and connection.is_connected():
            connection.close()
