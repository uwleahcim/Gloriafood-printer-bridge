"""
Turn a scanned QR / barcode into an order id for the database.

Two kinds of tickets carry QR codes:

  * GloriaFood tickets: the plain numeric GloriaFood order id
    (e.g. "1277291885").
  * DOS POS tickets (via the DOS POS printer bridge): "DOS-YYMMDD###", the
    ticket date plus the DOS order number zero-padded to 3 digits
    (e.g. "DOS-261217042" is DOS order 42 on 2026-12-17).

DOS order numbers restart every day, so the date is what makes the code
unique. DOS orders are stored in the same orders table as GloriaFood orders
with id = int(YYMMDD###) (e.g. 261217042). GloriaFood ids are already above
900,000,000 and only grow, and YYMMDD### stays below 1,000,000,000 until the
year 2100, so the two can never collide.

Pure standard library so scan_server.py --dry-run can use it without secrets.
"""

import datetime
import re

DOS_PREFIX = "DOS-"
MAX_ORDER_ID_DIGITS = 12

# DOS-YYMMDD### (DOS order numbers are 1-999 per day).
_DOS_FULL = re.compile(r"^DOS-(\d{6})(\d{3})$", re.IGNORECASE)
# The old undated format (DOS-042) is refused on purpose: it does not say which
# day it is from, so it could mark the wrong order ready and text the wrong person.


def is_dos_order_id(order_id):
    """True if a database id came from a DOS POS ticket (YYMMDD### form)."""
    return 0 < int(order_id) < 1_000_000_000


def display_order_number(order_id):
    """What to show people: GloriaFood id as-is, DOS id as its daily number."""
    order_id = int(order_id)
    if is_dos_order_id(order_id):
        return str(order_id % 1000)
    return str(order_id)


def parse_scan_code(code):
    """
    Return the database order id for a scanned code, or None if the code is
    not an order (the scanners then treat it as a location name).
    """
    code = str(code).strip()
    if code.isdigit() and len(code) <= MAX_ORDER_ID_DIGITS:
        return int(code)
    m = _DOS_FULL.match(code)
    if m:
        yymmdd, number = m.groups()
        try:
            datetime.datetime.strptime(yymmdd, "%y%m%d")
        except ValueError:
            return None
        return int(yymmdd) * 1000 + int(number)
    return None


def looks_like_order_code(code):
    """True for anything that should be sent as an order rather than a location."""
    code = str(code).strip()
    return code.isdigit() or code.upper().startswith(DOS_PREFIX)
