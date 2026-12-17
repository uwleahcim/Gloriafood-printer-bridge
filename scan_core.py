"""
Shared "mark order ready" logic used by both scanners:

  * the USB barcode scanner typing into redo_improved.py's terminal
    (ScanInputThread), and
  * the phone scanner web page served by scan_server.py.

Marking an order ready only inserts a row into the scanned table (and tells
Shipday for delivery orders). The copy of redo_improved.py that is running
picks the row up in scanned_orders() on its next loop and sends the
customer's "ready" text/email, so the scanner does not need to run on the
same computer as the order printer.
"""

import datetime

import mysql.connector
import requests

import myConst
import order_codes


def mark_order_scanned(order_id, location="", log_prefix="[Scanner]"):
    """
    Insert order_id into the scanned table at `location`.

    Returns a dict:
      ok        True if the row was written
      order_id  the order id
      type      'delivery' / 'pickup' / ... or None if the order was not found
      found     True if the order exists in the orders table
      error     error text when ok is False
      shipday   result text of the Shipday notification for delivery orders
    """
    result = {"ok": False, "order_id": order_id, "type": None,
              "found": False, "error": None, "shipday": None}
    connection = None
    cursor = None
    try:
        connection = mysql.connector.connect(**myConst.mysqlconfig)
        cursor = connection.cursor(dictionary=True)

        sql_query = ("INSERT INTO " + myConst.mysql_scanned_table +
                     " (id, location) VALUES (%s, %s) "
                     "ON DUPLICATE KEY UPDATE location=VALUES(location)")
        cursor.execute(sql_query, (order_id, location))
        connection.commit()
        result["ok"] = True

        # Check if this is a delivery order
        cursor.execute(
            "SELECT type FROM " + myConst.mysql_orders_table + " WHERE id = %s",
            (order_id,)
        )
        row = cursor.fetchone()
        if row:
            result["found"] = True
            result["type"] = str(row.get("type", "pickup")).lower()

        loc_display = f" at '{location}'" if location else ""
        type_display = " [DELIVERY]" if result["type"] == "delivery" else ""
        now_str = datetime.datetime.now().strftime("%-I:%M:%S %p")
        print(f"{log_prefix} Order #{order_id}{type_display} marked READY{loc_display} ({now_str})")
        if not result["found"]:
            print(f"{log_prefix} WARNING: order #{order_id} is not in the orders table")

    except mysql.connector.Error as error:
        result["error"] = f"Database error: {error}"
        print(f"{log_prefix} MySQL error for order #{order_id}: {error}")
    except Exception as e:
        result["error"] = f"Error: {e}"
        print(f"{log_prefix} Error for order #{order_id}: {e}")
    finally:
        if connection is not None and connection.is_connected():
            if cursor is not None:
                cursor.close()
            connection.close()

    # Notify Shipday for delivery orders (Shipday does not know DOS POS orders)
    if result["type"] == "delivery" and not order_codes.is_dos_order_id(order_id):
        result["shipday"] = notify_shipday_ready(order_id, log_prefix=log_prefix)

    return result


def notify_shipday_ready(order_id, log_prefix="[Scanner]"):
    """
    Notify Shipday that a delivery order is ready for driver pickup.

    Steps:
      1. GET /orders/{orderNumber} to find Shipday's internal orderId
      2. PUT /orders/{orderId}/meta to mark ready for pickup

    Returns a short result string.
    """
    if not myConst.shipday_api_key:
        return "Shipday not configured"

    tag = f"{log_prefix}[Shipday]"
    try:
        headers = {
            "Authorization": f"Basic {myConst.shipday_api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json"
        }

        # Step 1: Look up Shipday orderId using GloriaFood order number
        lookup_url = f"https://api.shipday.com/orders/{order_id}"
        resp = requests.get(lookup_url, headers=headers, timeout=10)

        if resp.status_code != 200:
            msg = f"Could not find order #{order_id} in Shipday (HTTP {resp.status_code})"
            print(f"{tag} {msg}")
            return msg

        data = resp.json()
        if isinstance(data, list):
            if len(data) == 0:
                msg = f"Order #{order_id} not found in Shipday"
                print(f"{tag} {msg}")
                return msg
            data = data[0]

        shipday_order_id = data.get("orderId")
        if not shipday_order_id:
            msg = f"No orderId in Shipday response for #{order_id}"
            print(f"{tag} {msg}")
            return msg

        # Step 2: Mark ready for pickup
        ready_url = f"https://api.shipday.com/orders/{shipday_order_id}/meta"
        ready_resp = requests.put(ready_url, headers=headers, json={}, timeout=10)

        if ready_resp.status_code in [200, 202]:
            msg = "Driver notified (Shipday ready for pickup)"
            print(f"{tag} Order #{order_id} marked READY FOR PICKUP in Shipday")
            return msg
        msg = f"Shipday ready-to-pickup failed (HTTP {ready_resp.status_code})"
        print(f"{tag} Ready-to-pickup failed for #{order_id} "
              f"(HTTP {ready_resp.status_code}: {ready_resp.text[:200]})")
        return msg

    except requests.exceptions.Timeout:
        msg = f"Timeout notifying Shipday for order #{order_id}"
        print(f"{tag} {msg}")
        return msg
    except Exception as e:
        msg = f"Error notifying Shipday for order #{order_id}: {e}"
        print(f"{tag} {msg}")
        return msg
