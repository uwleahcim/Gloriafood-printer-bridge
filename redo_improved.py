import json
from escpos.escpos import Escpos
import requests
import time
import rfc3339
import iso8601
import pytz
import datetime
import re
from escpos.printer import Network
import phonenumbers 
import sys
import argparse
from twilio.rest import Client
import os
import copy
import mysql.connector
import myConst
import local_secrets
import menuPOS
from PIL import Image, ImageDraw, ImageFont
from collections import OrderedDict
import qrcode
import traceback
import smtplib
from email.mime.text import MIMEText
import threading
import socket
import atexit
import math

# ============================================================================
# MONKEY-PATCH: Suppress escpos __del__ errors
# The escpos library's __del__ method throws OSError when sockets are already
# closed. This is harmless but clutters the logs. We patch it to suppress these.
# ============================================================================
_original_escpos_del = Escpos.__del__

def _quiet_escpos_del(self):
    """Patched __del__ that suppresses socket errors during cleanup."""
    try:
        _original_escpos_del(self)
    except (OSError, socket.error, BrokenPipeError, AttributeError):
        pass  # Ignore socket cleanup errors - they're harmless

Escpos.__del__ = _quiet_escpos_del

subject = "Email Subject"
body = "This is the body of the text message"
sender = "chinaskywinchester@gmail.com"
recipients = ["uwleahcim@gmail.com"]
password = local_secrets.gmail_app_password


# ============================================================================
# PRINTER MANAGER CLASS - Handles connection, reconnection, and retry logic
# ============================================================================
class PrinterManager:
    """
    Manages network printer connections with automatic reconnection and retry logic.
    Ensures print jobs are completed exactly once even after connection failures.
    """
    
    def __init__(self, name, ip, profile="TM-T88V", max_retries=3, retry_delay=2):
        self.name = name
        self.ip = ip
        self.profile = profile
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self.printer = None
        self.connected = False
        self.lock = threading.Lock()
        # Set when an operation fails after all retries. While set, further
        # operations fail immediately so one stuck printer cannot stall the
        # whole loop (which triggered the "hung" alarm and a restart).
        # Cleared at the start of each loop by open_all_printers().
        self.down_this_cycle = False
        
    def connect(self):
        """Establish connection to the printer."""
        with self.lock:
            try:
                if self.printer is not None:
                    try:
                        self.printer.close()
                    except:
                        pass
                
                self.printer = Network(self.ip, profile=self.profile, timeout=10)
                self.printer.open()
                # Set socket-level timeout to prevent indefinite hangs on send/recv
                if hasattr(self.printer, 'device') and self.printer.device is not None:
                    self.printer.device.settimeout(10)
                self.connected = True
                print(f"[PrinterManager] Connected to {self.name} ({self.ip})")
                return True
            except Exception as e:
                print(f"[PrinterManager] Failed to connect to {self.name} ({self.ip}): {e}")
                self.connected = False
                self.printer = None
                return False
    
    def disconnect(self):
        """Close the printer connection safely."""
        with self.lock:
            if self.printer is not None:
                try:
                    # Try to close the socket directly first to prevent __del__ issues
                    if hasattr(self.printer, 'device') and self.printer.device is not None:
                        try:
                            self.printer.device.close()
                        except:
                            pass
                    self.printer.close()
                except (OSError, socket.error, BrokenPipeError):
                    # These are expected when the connection is already broken
                    pass
                except Exception as e:
                    # Log unexpected errors but don't crash
                    print(f"[PrinterManager] Unexpected error closing {self.name}: {e}")
                finally:
                    # Ensure printer object is cleared to prevent __del__ from trying again
                    try:
                        if hasattr(self.printer, 'device'):
                            self.printer.device = None
                    except:
                        pass
                    self.printer = None
            self.connected = False
    
    def reconnect(self):
        """Attempt to reconnect to the printer."""
        print(f"[PrinterManager] Attempting to reconnect to {self.name}...")
        self.disconnect()
        time.sleep(1)  # Brief pause before reconnecting
        return self.connect()
    
    def is_connection_error(self, error):
        """Check if an error is a connection-related error."""
        return isinstance(error, (BrokenPipeError, ConnectionResetError, 
                                  ConnectionRefusedError, socket.error, OSError))
    
    def execute_with_retry(self, operation, *args, **kwargs):
        """
        Execute a printer operation with automatic retry on connection failure.
        
        Args:
            operation: A callable that takes the printer as first argument
            *args, **kwargs: Additional arguments for the operation
            
        Returns:
            True if operation succeeded, False otherwise
        """
        if self.down_this_cycle:
            return False

        last_error = None
        
        for attempt in range(self.max_retries):
            try:
                if not self.connected or self.printer is None:
                    if not self.connect():
                        time.sleep(self.retry_delay * (attempt + 1))
                        continue
                
                # Execute the operation
                operation(self.printer, *args, **kwargs)
                return True
                
            except Exception as e:
                last_error = e
                print(f"[PrinterManager] {self.name} operation failed (attempt {attempt + 1}/{self.max_retries}): {e}")
                
                if self.is_connection_error(e):
                    self.connected = False
                    if attempt < self.max_retries - 1:
                        print(f"[PrinterManager] Will retry after reconnecting...")
                        time.sleep(self.retry_delay * (attempt + 1))
                        self.reconnect()
                else:
                    # Non-connection error, don't retry
                    break
        
        print(f"[PrinterManager] {self.name} operation failed after {self.max_retries} attempts. Last error: {last_error}")
        if last_error is None or self.is_connection_error(last_error):
            # Printer unreachable or stuck (not a bad-data error for one ticket)
            print(f"[PrinterManager] Skipping {self.name} for the rest of this cycle")
            self.down_this_cycle = True
        return False
    
    # Convenience methods that wrap common printer operations
    def set(self, **kwargs):
        """Set printer formatting with retry."""
        return self.execute_with_retry(lambda p: p.set(**kwargs))
    
    def text(self, txt):
        """Print text with retry."""
        return self.execute_with_retry(lambda p: p.text(txt))
    
    def image(self, img):
        """Print image with retry."""
        return self.execute_with_retry(lambda p: p.image(img))
    
    def cut(self):
        """Cut paper with retry."""
        return self.execute_with_retry(lambda p: p.cut())
    
    def open(self):
        """Open printer connection (for compatibility with existing code)."""
        return self.connect()


# ============================================================================
# PRINT JOB TRACKER - Prevents duplicate prints
# ============================================================================
class PrintJobTracker:
    """
    Tracks which printers have successfully printed for each order.
    Prevents duplicate prints when recovering from errors.

    The state is saved to PRINT_STATE_FILE after every change, so a restart of
    this script (e.g. after the "order system is hung" alarm) does not forget
    what was already printed. Without this, a restart while one printer was
    stuck reprinted every unfinished order on ALL printers.
    Entries older than PRINT_STATE_MAX_AGE are dropped.
    """

    def __init__(self, state_file=None, max_age=None):
        # Structure: {order_id(str): {'ts': epoch, 'printers': {printer_name: {'ticket': bool, 'batch': bool}}}}
        self.print_status = {}
        self.lock = threading.Lock()
        self.state_file = state_file
        self.max_age = max_age
        self._load()

    @staticmethod
    def _key(order_id):
        return str(order_id)

    def _load(self):
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, 'r') as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.print_status = data
                self._prune()
                print(f"[PrintJobTracker] Loaded print state for {len(self.print_status)} orders from {self.state_file}")
        except Exception as e:
            print(f"[PrintJobTracker] Could not load {self.state_file}: {e}")
            self.print_status = {}

    def _prune(self):
        if not self.max_age:
            return
        cutoff = time.time() - self.max_age
        for k in [k for k, v in self.print_status.items() if v.get('ts', 0) < cutoff]:
            del self.print_status[k]

    def _save(self):
        """Write state atomically. Caller must hold self.lock."""
        if not self.state_file:
            return
        try:
            self._prune()
            tmp_file = self.state_file + ".tmp"
            with open(tmp_file, 'w') as f:
                json.dump(self.print_status, f)
            os.replace(tmp_file, self.state_file)
        except Exception as e:
            print(f"[PrintJobTracker] Error saving {self.state_file}: {e}")

    def _printer_entry(self, order_id, printer_name):
        """Get (creating if needed) the entry for an order/printer. Caller must hold self.lock."""
        entry = self.print_status.setdefault(self._key(order_id), {'ts': time.time(), 'printers': {}})
        return entry['printers'].setdefault(printer_name, {'ticket': False, 'batch': False})

    def _get(self, order_id, printer_name, kind):
        entry = self.print_status.get(self._key(order_id))
        if entry is None:
            return False
        return entry['printers'].get(printer_name, {}).get(kind, False)

    def start_order(self, order_id):
        """Initialize tracking for a new order."""
        with self.lock:
            if self._key(order_id) not in self.print_status:
                self.print_status[self._key(order_id)] = {'ts': time.time(), 'printers': {}}

    def mark_ticket_printed(self, order_id, printer_name):
        """Mark that a ticket was successfully printed for an order on a specific printer."""
        with self.lock:
            self._printer_entry(order_id, printer_name)['ticket'] = True
            self._save()

    def mark_batch_printed(self, printer_name, order_ids):
        """Mark that a batch was printed for multiple orders on a specific printer."""
        with self.lock:
            for order_id in order_ids:
                self._printer_entry(order_id, printer_name)['batch'] = True
            self._save()

    def is_ticket_printed(self, order_id, printer_name):
        """Check if a ticket was already printed for an order on a specific printer."""
        with self.lock:
            return self._get(order_id, printer_name, 'ticket')

    def is_batch_printed(self, printer_name, order_ids):
        """Check if batch was printed for all orders in the list on a specific printer."""
        with self.lock:
            return all(self._get(order_id, printer_name, 'batch') for order_id in order_ids)

    def printed_count(self, order_id):
        """How many tickets and batch slips have printed for this order so far."""
        with self.lock:
            entry = self.print_status.get(self._key(order_id))
            if entry is None:
                return 0
            return sum(int(v.get("ticket", False)) + int(v.get("batch", False)) for v in entry["printers"].values())

    def clear_order(self, order_id):
        """Remove tracking for an order (after it's fully processed)."""
        with self.lock:
            if self._key(order_id) in self.print_status:
                del self.print_status[self._key(order_id)]
                self._save()

    def clear_all(self):
        """Clear all tracking data."""
        with self.lock:
            self.print_status.clear()
            self._save()


# ============================================================================
# INITIALIZE PRINTER MANAGERS (IPs configured in myConst.py)
# ============================================================================
takeoutPtrMgr = PrinterManager("takeout", myConst.printer_ips['takeout'])
linePtrMgr = PrinterManager("line", myConst.printer_ips['line'])
appPtrMgr = PrinterManager("app", myConst.printer_ips['app'])
sushiPtrMgr = PrinterManager("sushi", myConst.printer_ips['sushi'])
barPtrMgr = PrinterManager("bar", myConst.printer_ips['bar'])
ricePtrMgr = takeoutPtrMgr  # Same as takeout
soupPtrMgr = takeoutPtrMgr  # Same as takeout

# Dictionary mapping names to printer managers
printerManagers = {
    'takeout': takeoutPtrMgr,
    'line': linePtrMgr,
    'app': appPtrMgr,
    'sushi': sushiPtrMgr,
    'rice': ricePtrMgr,
    'bar': barPtrMgr,
    'soup': soupPtrMgr
}

# Global print job tracker (persisted next to this script so restarts don't reprint)
PRINT_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "print_state.json")
PRINT_STATE_MAX_AGE = 12 * 3600  # forget orders after 12 hours
printJobTracker = PrintJobTracker(PRINT_STATE_FILE, PRINT_STATE_MAX_AGE)


# NOTE: Legacy printer objects removed - they were causing OSError spam
# during garbage collection. All printing now uses PrinterManager instances.


batch_flag = 1

# Stations that no longer print anything (tickets or batch slips).
# Rice and soup used to print on the takeout printer.
DISABLED_STATIONS = {"PTR_RICE", "PTR_SOUP"}

# Stations that get an individual ticket but never a batch slip
NO_BATCH_STATIONS = {"PTR_TAKEOUT", "PTR_SUSHI", "PTR_BAR"}

send_sms = 1
always_load_data = 0
holiday_flag = 0
# holiday_str = "New Year's"
holiday_str = "Christmas"
chinasky_number = '+17817296899'
preorder_tinyurl = ""
status_tinyurl = ""

account_sid = local_secrets.twilio_account_sid
auth_token = local_secrets.twilio_auth_token
client = Client(account_sid, auth_token)

est_tz = pytz.timezone('US/Eastern')
cur_tz = est_tz
utc_tz = pytz.utc

# ============================================================================
# DELIVERY TIME ESTIMATION (Google Routes API + Haversine fallback)
# ============================================================================

# In-memory cache: {(lat, lng) rounded to 3 decimals -> (minutes, timestamp)}
# Cache entries expire after 15 minutes to reflect changing traffic conditions.
_delivery_time_cache = {}
_DELIVERY_CACHE_TTL = 900  # 15 minutes in seconds


def _round_coords(lat, lng):
    """Round coordinates to 3 decimal places (~110m) for cache key."""
    return (round(float(lat), 3), round(float(lng), 3))


def _haversine_estimate(client_lat, client_lng, speed_mph=25):
    """
    Fallback: Estimate delivery time using Haversine distance with 1.4x road factor.
    
    Returns:
        Estimated minutes (int), minimum 5
    """
    try:
        lat1 = math.radians(myConst.restaurant_lat)
        lon1 = math.radians(myConst.restaurant_lng)
        lat2 = math.radians(float(client_lat))
        lon2 = math.radians(float(client_lng))
        dlat = lat2 - lat1
        dlon = lon2 - lon1
        a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
        straight_line_miles = 3959 * 2 * math.asin(math.sqrt(a))
        road_miles = straight_line_miles * 1.4  # road winding factor
        drive_minutes = max(5, round(road_miles / speed_mph * 60))
        print(f"[Delivery][Haversine] {straight_line_miles:.2f} mi straight -> {road_miles:.2f} mi road -> est {drive_minutes} min @ {speed_mph} mph")
        return drive_minutes
    except Exception as e:
        print(f"[Delivery][Haversine] Error: {e}")
        return 15


def _google_routes_estimate(client_lat, client_lng):
    """
    Call Google Routes API for accurate driving time with traffic.
    
    Uses the Routes API computeRoutes endpoint:
    https://developers.google.com/maps/documentation/routes/compute_route_directions
    
    Returns:
        Estimated minutes (int) or None if API call fails
    """
    api_key = myConst.google_routes_api_key
    if not api_key:
        return None
    
    url = "https://routes.googleapis.com/directions/v2:computeRoutes"
    
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": "routes.duration,routes.distanceMeters,routes.staticDuration"
    }
    
    body = {
        "origin": {
            "location": {
                "latLng": {
                    "latitude": myConst.restaurant_lat,
                    "longitude": myConst.restaurant_lng
                }
            }
        },
        "destination": {
            "location": {
                "latLng": {
                    "latitude": float(client_lat),
                    "longitude": float(client_lng)
                }
            }
        },
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE",
        "computeAlternativeRoutes": False,
        "languageCode": "en-US",
        "units": "IMPERIAL"
    }
    
    try:
        response = requests.post(url, headers=headers, json=body, timeout=5)
        
        if response.status_code != 200:
            print(f"[Delivery][GoogleRoutes] API error {response.status_code}: {response.text[:200]}")
            return None
        
        data = response.json()
        
        if not data.get("routes"):
            print(f"[Delivery][GoogleRoutes] No routes returned")
            return None
        
        route = data["routes"][0]
        
        # duration is a string like "1234s" (seconds with traffic)
        # staticDuration is without traffic
        duration_str = route.get("duration", "0s")
        duration_seconds = int(duration_str.rstrip("s"))
        duration_minutes = max(5, math.ceil(duration_seconds / 60))
        
        # Distance for logging
        distance_meters = route.get("distanceMeters", 0)
        distance_miles = distance_meters / 1609.34
        
        # Static duration for comparison
        static_str = route.get("staticDuration", duration_str)
        static_seconds = int(static_str.rstrip("s"))
        static_minutes = math.ceil(static_seconds / 60)
        
        print(f"[Delivery][GoogleRoutes] {distance_miles:.1f} mi, {duration_minutes} min (traffic), {static_minutes} min (no traffic)")
        
        return duration_minutes
        
    except requests.exceptions.Timeout:
        print(f"[Delivery][GoogleRoutes] Request timed out")
        return None
    except requests.exceptions.ConnectionError:
        print(f"[Delivery][GoogleRoutes] Connection error")
        return None
    except Exception as e:
        print(f"[Delivery][GoogleRoutes] Error: {e}")
        return None


def estimate_delivery_minutes(client_lat, client_lng, speed_mph=25):
    """
    Estimate delivery driving time in minutes.
    
    Strategy:
        1. Check in-memory cache (keyed by rounded lat/lng, 15min TTL)
        2. Try Google Routes API (traffic-aware driving time)
        3. Fall back to Haversine formula if API fails or no API key
    
    Args:
        client_lat: Client latitude (string or float from GloriaFood)
        client_lng: Client longitude (string or float from GloriaFood)
        speed_mph: Average speed for Haversine fallback (from config)
    
    Returns:
        Estimated delivery time in minutes (int), minimum 5
    """
    if not client_lat or not client_lng:
        print("[Delivery] No client lat/lng, using 15 min default")
        return 15
    
    try:
        cache_key = _round_coords(client_lat, client_lng)
    except (ValueError, TypeError):
        print(f"[Delivery] Invalid coordinates: {client_lat}, {client_lng}")
        return 15
    
    # Check cache
    now = time.time()
    if cache_key in _delivery_time_cache:
        cached_minutes, cached_time = _delivery_time_cache[cache_key]
        age = now - cached_time
        if age < _DELIVERY_CACHE_TTL:
            print(f"[Delivery] Cache hit: {cached_minutes} min (age {int(age)}s)")
            return cached_minutes
        else:
            # Expired
            del _delivery_time_cache[cache_key]
    
    # Try Google Routes API first
    google_minutes = _google_routes_estimate(client_lat, client_lng)
    
    if google_minutes is not None:
        # Cache the result
        _delivery_time_cache[cache_key] = (google_minutes, now)
        print(f"[Delivery] Google Routes: {google_minutes} min (cached)")
        return google_minutes
    
    # Fallback to Haversine
    haversine_minutes = _haversine_estimate(client_lat, client_lng, speed_mph)
    # Cache fallback result too (shorter TTL would be nice but keep it simple)
    _delivery_time_cache[cache_key] = (haversine_minutes, now)
    print(f"[Delivery] Haversine fallback: {haversine_minutes} min (cached)")
    return haversine_minutes


def get_effective_ahead_time(row, base_ahead_time, config):
    """
    Calculate effective fire-ahead time for an order.
    For pickup: just the base aheadtime (food prep time).
    For delivery: base aheadtime + estimated drive time + delivery buffer.
    
    Args:
        row: Order row from database (dict)
        base_ahead_time: Minutes ahead for food prep (from config)
        config: Full config dict with delivery_buffer, delivery_speed_mph
    
    Returns:
        Effective ahead time in minutes (int)
    """
    order_type = str(row.get("type", "pickup")).lower()
    
    if order_type == "delivery":
        delivery_min = estimate_delivery_minutes(
            row.get("latitude"),
            row.get("longitude"),
            config.get('delivery_speed_mph', 25)
        )
        delivery_buffer = config.get('delivery_buffer', 10)
        effective = base_ahead_time + delivery_min + delivery_buffer
        print(f"[Delivery] Order {row.get('id')}: prep={base_ahead_time} + drive={delivery_min} + buffer={delivery_buffer} = {effective} min ahead")
        return effective
    else:
        return base_ahead_time


def format_delivery_address(row):
    """
    Format a readable delivery address from order data.
    Tries client_address first, then client_address_parts.
    
    Args:
        row: Order row (dict) with client_address and/or client_address_parts
    
    Returns:
        Formatted address string, or empty string if no address
    """
    # Try the full address first
    if row.get("client_address"):
        return str(row["client_address"]).strip()
    
    # Try to build from parts
    parts = row.get("client_address_parts")
    if parts:
        if isinstance(parts, str):
            try:
                parts = json.loads(parts)
            except:
                return parts.strip()
        
        if isinstance(parts, dict):
            # Check for full_address in parts (legacy format)
            if parts.get("full_address"):
                return str(parts["full_address"]).strip()
            
            # Build from components
            address_components = []
            if parts.get("street"):
                address_components.append(parts["street"])
            if parts.get("city"):
                address_components.append(parts["city"])
            if parts.get("zipcode"):
                address_components.append(parts["zipcode"])
            
            addr = ", ".join(address_components)
            
            # Add apartment/floor info if present
            extra = []
            if parts.get("floor"):
                extra.append(f"Floor: {parts['floor']}")
            if parts.get("apartment"):
                extra.append(f"Apt: {parts['apartment']}")
            if parts.get("intercom"):
                extra.append(f"Intercom: {parts['intercom']}")
            if parts.get("more_address"):
                extra.append(parts["more_address"])
            
            if extra:
                addr += " (" + ", ".join(extra) + ")"
            
            return addr
    
    return ""


# ============================================================================
# FONT PATH - Resolve relative to script location so it works from any cwd
# ============================================================================
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = os.path.join(_SCRIPT_DIR, "NotoSansMonoCJKtc-Regular.otf")
if not os.path.exists(FONT_PATH):
    print(f"[WARNING] Font file not found at: {FONT_PATH}")
    print(f"[WARNING] Chinese text printing will fail. Place the font in: {_SCRIPT_DIR}")


# ============================================================================
# HEARTBEAT SYSTEM - Detects when main loop hangs
# ============================================================================
# Writes a heartbeat file each loop cycle. A companion watchdog.py script
# (or the internal watchdog thread) monitors this file and alerts if stale.

HEARTBEAT_FILE = "redo_heartbeat.json"
HEARTBEAT_MAX_AGE = 300  # seconds before heartbeat is considered stale (5 min)

_heartbeat_loop_count = 0
_heartbeat_last_beat = None


def write_heartbeat(loop_step="complete"):
    """
    Write heartbeat file with current timestamp and loop info.
    Called at the end of each successful main loop iteration.
    
    Args:
        loop_step: Description of current step (for debugging hangs)
    """
    global _heartbeat_loop_count, _heartbeat_last_beat
    _heartbeat_loop_count += 1
    _heartbeat_last_beat = time.time()
    
    heartbeat_data = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "timestamp_epoch": _heartbeat_last_beat,
        "loop_count": _heartbeat_loop_count,
        "loop_step": loop_step,
        "pid": os.getpid()
    }
    
    try:
        # Write atomically: write to temp file then rename
        tmp_file = HEARTBEAT_FILE + ".tmp"
        with open(tmp_file, 'w') as f:
            json.dump(heartbeat_data, f)
        os.replace(tmp_file, HEARTBEAT_FILE)
    except Exception as e:
        print(f"[Heartbeat] Error writing heartbeat: {e}")


def read_heartbeat():
    """Read heartbeat file and return data dict, or None if missing/corrupt."""
    try:
        with open(HEARTBEAT_FILE, 'r') as f:
            return json.load(f)
    except:
        return None


class WatchdogThread(threading.Thread):
    """
    Internal watchdog thread that monitors the main loop heartbeat.
    
    If no heartbeat is received within max_age seconds, sounds an alarm
    so the operator knows to restart the script.
    
    This runs as a daemon thread so it dies with the main process.
    """
    
    def __init__(self, max_age=HEARTBEAT_MAX_AGE, check_interval=30):
        super().__init__(daemon=True, name="WatchdogThread")
        self.max_age = max_age
        self.check_interval = check_interval
        self._stop_event = threading.Event()
        self._alarm_active = False
    
    def stop(self):
        self._stop_event.set()
    
    def run(self):
        print(f"[Watchdog] Started - will alert if no heartbeat for {self.max_age}s")
        # Wait for the first heartbeat to be written before monitoring
        time.sleep(self.max_age)
        
        while not self._stop_event.is_set():
            try:
                heartbeat = read_heartbeat()
                
                if heartbeat is None:
                    age = float('inf')
                    step = "no heartbeat file"
                else:
                    age = time.time() - heartbeat.get("timestamp_epoch", 0)
                    step = heartbeat.get("loop_step", "unknown")
                
                if age > self.max_age:
                    if not self._alarm_active:
                        self._alarm_active = True
                        print(f"\n{'!'*60}")
                        print(f"  [Watchdog] ALERT: Main loop appears HUNG!")
                        print(f"  Last heartbeat: {int(age)}s ago (max: {self.max_age}s)")
                        print(f"  Last step: {step}")
                        print(f"  PID: {os.getpid()}")
                        print(f"  Action: Restart redo_improved.py")
                        print(f"{'!'*60}\n")
                    
                    # Sound alarm every check_interval while hung
                    try:
                        os.system('afplay /System/Library/Sounds/Sosumi.aiff')
                        say("Warning. Order system is hung. Please restart.")
                        os.system('afplay /System/Library/Sounds/Sosumi.aiff')
                    except:
                        pass
                else:
                    if self._alarm_active:
                        print(f"[Watchdog] Main loop recovered (heartbeat age: {int(age)}s)")
                        self._alarm_active = False
                
            except Exception as e:
                print(f"[Watchdog] Error: {e}")
            
            self._stop_event.wait(self.check_interval)


# ============================================================================
# TERMINAL FOCUS THREAD - Keep terminal in foreground for barcode scanner
# ============================================================================
# Barcode scanners act as keyboard input devices. If the terminal loses focus,
# scanned barcodes go to the wrong application. This thread periodically
# brings Terminal.app back to the foreground using AppleScript (macOS only).

class TerminalFocusThread(threading.Thread):
    """
    Daemon thread that periodically brings the Terminal window to the foreground.
    Ensures barcode scanner input always goes to redo_improved.py.
    macOS only - uses osascript/AppleScript.
    """
    
    def __init__(self, interval=5):
        super().__init__(daemon=True, name="TerminalFocusThread")
        self.interval = interval
        self._stop_event = threading.Event()
    
    def stop(self):
        self._stop_event.set()
    
    def run(self):
        print(f"[Focus] Terminal focus keepalive started (every {self.interval}s)")
        while not self._stop_event.is_set():
            try:
                # Bring Terminal.app to foreground (works for both Terminal.app and iTerm2)
                os.system('''osascript -e 'tell application "System Events"' '''
                          '''-e 'set frontApp to name of first application process whose frontmost is true' '''
                          '''-e 'if frontApp is not "Terminal" and frontApp is not "iTerm2" then' '''
                          '''-e 'tell application "Terminal" to activate' '''
                          '''-e 'end if' '''
                          '''-e 'end tell' 2>/dev/null''')
            except:
                pass
            self._stop_event.wait(self.interval)


# ============================================================================
# SCAN INPUT THREAD - Accept order IDs from terminal to mark as ready
# ============================================================================
# Replaces the standalone testScan.py script. Type an order ID number
# directly into the terminal to mark it as ready (inserts into scanned table).
# Type a non-number string to set the location for subsequent scans.
#
# For delivery orders, also notifies Shipday that the order is ready for
# driver pickup via PUT /orders/{orderId}/meta.
#
# Usage while redo_improved.py is running:
#   Type a location name (e.g. "counter", "window"), press Enter
#   Type an order ID number, press Enter -> marks order ready at that location
#   Type another order ID number, press Enter -> same location
#   Type a new location name to change location

class ScanInputThread(threading.Thread):
    """
    Background thread that reads order IDs from stdin and inserts them
    into the scanned table, triggering the ready SMS/email flow.
    
    For delivery orders, also calls Shipday's Ready to Pickup API.
    
    - Numeric input -> order ID, insert into scanned table with current location
    - Non-numeric input -> set as the current location string
    """
    
    def __init__(self):
        super().__init__(daemon=True, name="ScanInputThread")
        self.location = ""
    
    def run(self):
        print(f"[Scanner] Ready - type order IDs to mark as ready")
        print(f"[Scanner] Type a location name first (e.g. 'counter'), then order IDs")
        
        while True:
            try:
                line = input()
                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                
                try:
                    order_id = int(line)
                    self._mark_order_scanned(order_id)
                except ValueError:
                    self.location = line
                    print(f"[Scanner] Location set to: '{self.location}'")
            
            except EOFError:
                # stdin closed (e.g. running in background without terminal)
                print("[Scanner] stdin closed, scan input disabled")
                break
            except Exception as e:
                print(f"[Scanner] Error: {e}")
    
    def _mark_order_scanned(self, order_id):
        """Insert order into scanned table to trigger ready flow."""
        connection = None
        order_type = None
        try:
            connection = mysql.connector.connect(**myConst.mysqlconfig)
            cursor = connection.cursor(dictionary=True)
            
            sql_query = ("INSERT INTO " + myConst.mysql_scanned_table + 
                        " (id, location) VALUES (%s, %s) "
                        "ON DUPLICATE KEY UPDATE location=VALUES(location)")
            cursor.execute(sql_query, (order_id, self.location))
            connection.commit()
            
            # Check if this is a delivery order
            cursor.execute(
                "SELECT type FROM " + myConst.mysql_orders_table + " WHERE id = %s",
                (order_id,)
            )
            row = cursor.fetchone()
            if row:
                order_type = str(row.get("type", "pickup")).lower()
            
            loc_display = f" at '{self.location}'" if self.location else ""
            type_display = " [DELIVERY]" if order_type == "delivery" else ""
            now_str = datetime.datetime.now().strftime("%-I:%M:%S %p")
            print(f"[Scanner] Order #{order_id}{type_display} marked READY{loc_display} ({now_str})")
            
        except mysql.connector.Error as error:
            print(f"[Scanner] MySQL error for order #{order_id}: {error}")
        except Exception as e:
            print(f"[Scanner] Error for order #{order_id}: {e}")
        finally:
            if connection and connection.is_connected():
                cursor.close()
                connection.close()
        
        # Notify Shipday for delivery orders
        if order_type == "delivery":
            self._notify_shipday_ready(order_id)
    
    def _notify_shipday_ready(self, order_id):
        """
        Notify Shipday that a delivery order is ready for driver pickup.
        
        Steps:
          1. GET /orders/{orderNumber} to find Shipday's internal orderId
          2. PUT /orders/{orderId}/meta to mark ready for pickup
        """
        if not myConst.shipday_api_key:
            return
        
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
                print(f"[Scanner][Shipday] Could not find order #{order_id} in Shipday (HTTP {resp.status_code})")
                return
            
            data = resp.json()
            if isinstance(data, list):
                if len(data) == 0:
                    print(f"[Scanner][Shipday] Order #{order_id} not found in Shipday")
                    return
                data = data[0]
            
            shipday_order_id = data.get("orderId")
            if not shipday_order_id:
                print(f"[Scanner][Shipday] No orderId in Shipday response for #{order_id}")
                return
            
            # Step 2: Mark ready for pickup
            ready_url = f"https://api.shipday.com/orders/{shipday_order_id}/meta"
            ready_resp = requests.put(ready_url, headers=headers, json={}, timeout=10)
            
            if ready_resp.status_code in [200, 202]:
                print(f"[Scanner][Shipday] Order #{order_id} marked READY FOR PICKUP in Shipday")
            else:
                print(f"[Scanner][Shipday] Ready-to-pickup failed for #{order_id} (HTTP {ready_resp.status_code}: {ready_resp.text[:200]})")
        
        except requests.exceptions.Timeout:
            print(f"[Scanner][Shipday] Timeout notifying Shipday for order #{order_id}")
        except Exception as e:
            print(f"[Scanner][Shipday] Error notifying Shipday for order #{order_id}: {e}")


url_gloriafood = "https://pos.globalfoodsoft.com/pos/order/pop"
headers_gloriafood = [
    {"Authorization": local_secrets.gloriafood_restaurant_key, "Accept": "application/json", "Glf-Api-Version": "2"}
]

mysqlconfig = {
    'user': 'chinasky_chinasky',
    'password': local_secrets.mysql_password,
    'host': '98.142.109.154',
    'database': 'chinasky_test',
    'connection_timeout': 10,
}
mysql_table = "Orders2"


def say(msg="Finish", voice="Samantha"):
    os.system(f'say -v {voice} {msg}')


def send_email(subject, body, sender, recipients, password):
    msg = MIMEText(body, 'html')
    msg['Subject'] = subject
    msg['From'] = sender
    msg['To'] = ', '.join(recipients)
    with smtplib.SMTP_SSL('smtp.gmail.com', 465) as smtp_server:
        smtp_server.login(sender, password)
        smtp_server.sendmail(sender, recipients, msg.as_string())
    print("Message sent! to: " + recipients[0])


def get_kitchen_readable_time(rfc3999_UTC_time_string) -> str:
    if rfc3999_UTC_time_string is None or rfc3999_UTC_time_string == 'None':
        return "ASAP"
    else:
        return iso8601.parse_date(rfc3999_UTC_time_string).astimezone(cur_tz).strftime("%-I:%M")


def get_readable_phone(phone_string) -> str:
    return phonenumbers.format_number(phonenumbers.parse(phone_string, "US"), phonenumbers.PhoneNumberFormat.NATIONAL)


# ============================================================================
# IMPROVED PRINT FUNCTIONS WITH RETRY AND DUPLICATE PREVENTION
# ============================================================================

def safe_printer_operation(printer_mgr, operation_name, operation_func):
    """
    Safely execute a printer operation with error handling.
    
    Args:
        printer_mgr: PrinterManager instance
        operation_name: Description of the operation (for logging)
        operation_func: Callable that takes the printer manager and executes the operation
        
    Returns:
        True if successful, False otherwise
    """
    try:
        return operation_func(printer_mgr)
    except Exception as e:
        print(f"[SafePrint] {operation_name} failed on {printer_mgr.name}: {e}")
        traceback.print_exc()
        return False


def print_batch_improved(batchDict, order_ids):
    """
    Print batch tickets with retry logic and duplicate prevention.
    """
    fontSize_chinese = 48
    results = {}  # Track success per printer
    
    for ptr in batchDict:
        if ptr == "time":
            print(batchDict["time"])
            if len(batchDict["time"]) == 0:
                timeStr = "N/A"
            elif batchDict["time"][0] is None or batchDict["time"] == []:
                timeStr = "N/A"
            elif str(min(batchDict["time"])) in [None, 'None'] or str(max(batchDict["time"])) in [None, 'None']:
                timeStr = "N/A"
            elif len(batchDict["time"]) > 0:
                timeStr = get_kitchen_readable_time(str(min(batchDict["time"]))) + "-" + get_kitchen_readable_time(str(max(batchDict["time"])))
            continue

        if not ptr.startswith("PTR_"):
            continue  # bookkeeping keys such as "time_by_ptr"

        # Skip certain printers for batch
        if ptr in NO_BATCH_STATIONS or ptr in DISABLED_STATIONS:
            continue

        if len(batchDict.get(ptr, [])) == 0:
            continue

        # Header time range: only the orders actually on this printer's batch
        ptr_times = [t for t in batchDict.get("time_by_ptr", {}).get(ptr, {}).values() if t is not None]
        ptrTimeStr = timeStr
        if ptr_times:
            ptrTimeStr = get_kitchen_readable_time(str(min(ptr_times))) + "-" + get_kitchen_readable_time(str(max(ptr_times)))
            
        keyPtrStr = ptr[4:].lower()
        printer_mgr = printerManagers.get(keyPtrStr)
        
        if printer_mgr is None:
            print(f"[PrintBatch] No printer manager for {keyPtrStr}")
            continue
        
        # Check if batch already printed for these orders on this printer
        if printJobTracker.is_batch_printed(keyPtrStr, order_ids):
            print(f"[PrintBatch] Batch already printed on {keyPtrStr}, skipping")
            results[keyPtrStr] = True
            continue
        
        print_flag = False
        success = True
        
        try:
            # Print header
            if not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=2, height=2, 
                                   density=8, invert=False, smooth=False, flip=False, 
                                   double_width=False, double_height=False, custom_size=True):
                success = False
                continue
                
            if not printer_mgr.text(keyPtrStr + "\n"):
                success = False
                continue
                
            if not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=3, height=3,
                                   density=8, invert=True, smooth=False, flip=False,
                                   double_width=False, double_height=False, custom_size=True):
                success = False
                continue
                
            if not printer_mgr.text(" " + ptrTimeStr + " \n"):
                success = False
                continue
            
            # Print items
            for item in batchDict[ptr]:
                codePosStr = item["name"].split(':')[0]
                quantityStr = str(item["quantity"]).rjust(2).ljust(3)
                
                if menuPOS.itemPOS.get(codePosStr) is not None:
                    if int(menuPOS.itemPOS[codePosStr][ptr].strip() or 0):
                        print_flag = True
                        kitchentxt = menuPOS.itemPOS[codePosStr]["NAME_KITCHEN"][0:20]
                        
                        if menuPOS.itemPOS[codePosStr]['NAME_CHINESE']:
                            chinesetxt = menuPOS.itemPOS[codePosStr]['NAME_CHINESE']
                            myFont_chinese = ImageFont.truetype(FONT_PATH, fontSize_chinese)
                            (myFont_chinese_ascent, myFont_chinese_descent) = myFont_chinese.getmetrics()
                            img_chinese = Image.new('1', (myConst.printer_width_dots, myFont_chinese_ascent + 4), color='white')
                            drawChinese = ImageDraw.Draw(img_chinese)
                            drawChinese.text((0, 0), quantityStr + chinesetxt, font=myFont_chinese)
                            
                            if not printer_mgr.image(img_chinese):
                                success = False
                                break
                            if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=2,
                                                   density=8, invert=False, smooth=False, flip=False,
                                                   double_width=False, double_height=False, custom_size=True):
                                success = False
                                break
                            if not printer_mgr.text("   "):
                                success = False
                                break
                        else:
                            if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=2,
                                                   density=8, invert=False, smooth=False, flip=False,
                                                   double_width=False, double_height=False, custom_size=True):
                                success = False
                                break
                            if not printer_mgr.text(quantityStr):
                                success = False
                                break
                        
                        if not printer_mgr.set(align='left', font='b', bold=True, underline=0, width=2, height=2,
                                               density=8, invert=False, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=True):
                            success = False
                            break
                        if not printer_mgr.text(kitchentxt.ljust(19)):
                            success = False
                            break
                        if not printer_mgr.set(align='left', font='a', bold=False, underline=0, width=1, height=1,
                                               density=8, invert=False, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=False):
                            success = False
                            break
                        if not printer_mgr.text("{:.2f}".format(item["total_item_price"]).rjust(8) + "\n"):
                            success = False
                            break
                        
                        if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=1, height=2,
                                               density=8, invert=False, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=True):
                            success = False
                            break
                        
                        if item["instructions"]:
                            if not printer_mgr.text("  INSTR: " + item["instructions"].strip() + "\n"):
                                success = False
                                break
                        
                        for option in item["options"]:
                            if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=1, height=1,
                                                   density=8, invert=False, smooth=False, flip=False,
                                                   double_width=False, double_height=False, custom_size=True):
                                success = False
                                break
                            option_text = option["name"].split(':')[1].lstrip() if len(option["name"].split(':')) > 1 else option["name"].split(':')[0].lstrip()
                            if not printer_mgr.text("         " + option_text + "\n"):
                                success = False
                                break
                        
                        if not success:
                            break
            
            if success and print_flag:
                time.sleep(2)
                printer_mgr.cut()
                printJobTracker.mark_batch_printed(keyPtrStr, order_ids)
                print(f"[PrintBatch] Successfully printed batch on {keyPtrStr}")
            
            results[keyPtrStr] = success
            
        except Exception as e:
            print(f"[PrintBatch] Exception printing batch on {keyPtrStr}: {e}")
            traceback.print_exc()
            results[keyPtrStr] = False
    
    return results


def print_ticket_improved(row, batchDict):
    """
    Print a ticket with retry logic and duplicate prevention.
    Returns True if all required prints succeeded, False otherwise.
    """
    order_id = row["id"]
    printJobTracker.start_order(order_id)
    
    PTR_DICT_flags = {'PTR_TAKEOUT': 0, 'PTR_APP': 0, 'PTR_LINE': 0, 'PTR_SUSHI': 0, 'PTR_BAR': 0, 'PTR_SOUP': 0, 'PTR_RICE': 0}
    fontSize_chinese = 48
    all_success = True
    
    try:
        items = json.loads(row["items"])
        sortedItems = []
        optionItems = []
        extraItems = []
        
        for item in items:
            for i in range(len(item["options"])):
                item["options"][i].pop('id', None)
            
            itemPosStr = item["name"].split(':')[0]
            if menuPOS.itemPOS.get(itemPosStr) is None:
                extraItems.append(item)
                print(itemPosStr + " is not in POS")
                continue
            else:
                for ptr in PTR_DICT_flags:
                    PTR_DICT_flags[ptr] = PTR_DICT_flags[ptr] or int(menuPOS.itemPOS[itemPosStr][ptr].strip() or 0)
                    if batchDict.get(ptr) is None:
                        batchDict[ptr] = []

                    # Don't add this order's items to a batch printer that already
                    # printed them. An order stays unfinished (printed=False) while
                    # any one printer is stuck, so it comes back every cycle; without
                    # this check its items were reprinted on the working batch
                    # printers each time a new order fired alongside it.
                    if ptr in DISABLED_STATIONS:
                        continue
                    if printJobTracker.is_batch_printed(ptr[4:].lower(), [order_id]):
                        continue

                    if int(menuPOS.itemPOS[itemPosStr][ptr].strip() or 0):
                        # Remember which orders this batch printer is printing, so its
                        # header time range only covers those orders
                        batchDict.setdefault("time_by_ptr", {}).setdefault(ptr, {})[order_id] = row["fulfill_at"]
                        if batchDict.get(ptr) is None:
                            batchDict[ptr] = []
                        
                        for i in range(len(batchDict[ptr])):
                            sortedBatchPosStr = batchDict[ptr][i]["name"].split(':')[0]
                            if sortedBatchPosStr == itemPosStr:
                                # Only combine items if BOTH options AND instructions match
                                item_instructions = (item.get("instructions") or "").strip()
                                batch_instructions = (batchDict[ptr][i].get("instructions") or "").strip()
                                
                                if item["options"] == batchDict[ptr][i]["options"] and item_instructions == batch_instructions:
                                    beforetemp = batchDict[ptr][i]["quantity"]
                                    addtemp = item["quantity"]
                                    batchDict[ptr][i]["quantity"] = beforetemp + addtemp
                                    break
                                else:
                                    continue
                            if int(menuPOS.itemPOS[itemPosStr]["PRIORITY"]) < int(menuPOS.itemPOS[sortedBatchPosStr]["PRIORITY"]):
                                batchDict[ptr].insert(i, copy.deepcopy(item))
                                break
                        else:
                            batchDict[ptr].append(copy.deepcopy(item))
            
            # Handle soup options
            try:
                for i in range(len(item["options"])):
                    if item["options"][i]["group_name"] == "Soup" or item["options"][i]["group_name"] == "Sushi Soup":
                        addZeroStr = ''
                        if item["options"][i]["group_name"] == "Sushi Soup":
                            addZeroStr = '0'
                        PTR_DICT_flags['PTR_SOUP'] = 1
                        for soupName in ['01', '02', '03', '04']:
                            if item["options"][i]["name"].split(':')[0] == addZeroStr + soupName:
                                for j in range(len(optionItems)):
                                    if optionItems[j]['name'] == '8' + soupName:
                                        optionItems[j]['quantity'] = int(optionItems[j]['quantity']) + int(item['quantity'])
                                        break
                                else:
                                    optionItems.append({'name': '8' + soupName, 'total_item_price': 0.0, 'price': 0.0, 'instructions': '', 'options': [], 'quantity': item["quantity"]})
            except:
                print("option not working")
            
            # Sort items by priority
            for i in range(len(sortedItems)):
                sortedItemPosStr = sortedItems[i]["name"].split(':')[0]
                if int(menuPOS.itemPOS[itemPosStr]["PRIORITY"]) < int(menuPOS.itemPOS[sortedItemPosStr]["PRIORITY"]):
                    sortedItems.insert(i, copy.deepcopy(item))
                    break
            else:
                sortedItems.append(copy.deepcopy(item))
        
        sortedItems = sortedItems + extraItems
        
        # Print debug info
        tempstr = ''
        for key in PTR_DICT_flags:
            tempstr = tempstr + str(PTR_DICT_flags[key]) + "\t"
        print(tempstr)
        
        # Print to each printer
        for key in PTR_DICT_flags:
            if key in DISABLED_STATIONS:
                continue
            if batch_flag == 1:
                if key == 'PTR_LINE' or key == 'PTR_SOUP':
                    continue
            
            keyPtrStr = key[4:].lower()
            printer_mgr = printerManagers.get(keyPtrStr)
            
            if printer_mgr is None:
                continue
            
            # Check if already printed on this printer
            if printJobTracker.is_ticket_printed(order_id, keyPtrStr):
                print(f"[PrintTicket] Order {order_id} already printed on {keyPtrStr}, skipping")
                continue
            
            print_flag = False
            success = True
            
            try:
                if keyPtrStr == "takeout":
                    # Takeout printer - full receipt
                    if row["id"] < 1000:
                        fontSize_id = 80
                    else:
                        fontSize_id = 20
                    
                    msg_id = str(row["id"])
                    qr = qrcode.QRCode(
                        version=1,
                        error_correction=qrcode.constants.ERROR_CORRECT_H,
                        box_size=8,
                        border=5,
                    )
                    qr.add_data(int(msg_id))
                    qr.make(fit=True)
                    img_qr = qr.make_image(fill_color="black", back_color="white")
                    # Convert to PIL Image mode '1' (B&W) for compatibility
                    # Newer qrcode versions return a wrapper that paste() can't handle directly
                    if not isinstance(img_qr, Image.Image):
                        img_qr = img_qr.get_image()
                    img_qr = img_qr.convert('1')
                    img_qr_width, img_qr_height = img_qr.size
                    img_width = myConst.printer_width_dots
                    img_height = img_qr_height
                    img = Image.new('1', (img_width, img_height), color='white')
                    img.paste(img_qr, (0, 0))
                    draw = ImageDraw.Draw(img)
                    myFont_id = ImageFont.truetype(FONT_PATH, fontSize_id)
                    myFont_restaurant_id = ImageFont.truetype(FONT_PATH, 20)
                    
                    draw.text((img_width/2 + 40, img_height/2 + 10), msg_id, font=myFont_id, anchor="ms")
                    draw.text((img_width/2 + 40, img_height/2 + 25), myConst.restaurantID[row["restaurant_id"]], font=myFont_restaurant_id, anchor="mt")
                    
                    if not printer_mgr.image(img):
                        success = False
                    elif not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=4, height=3,
                                             density=8, invert=True, smooth=False, flip=False,
                                             double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text("  " + get_kitchen_readable_time(str(row["fulfill_at"])) + "  \n"):
                        success = False
                    elif not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=3, height=2,
                                             density=8, invert=False, smooth=False, flip=False,
                                             double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text(get_readable_phone(row["client_phone"]) + "\n"):
                        success = False
                    elif not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=2,
                                             density=8, invert=True, smooth=False, flip=False,
                                             double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text((row["client_first_name"] + " " + row["client_last_name"])[0:20].ljust(20).rjust(21) + "\n"):
                        success = False
                    else:
                        # --- DELIVERY INFO ON TAKEOUT RECEIPT ---
                        order_type = str(row.get("type", "pickup")).lower()
                        if success and order_type == "delivery":
                            # Print prominent DELIVERY banner
                            if not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=3, height=3,
                                                     density=8, invert=True, smooth=False, flip=False,
                                                     double_width=False, double_height=False, custom_size=True):
                                success = False
                            elif not printer_mgr.text(" ** DELIVERY ** \n"):
                                success = False
                            else:
                                # Print delivery address
                                delivery_addr = format_delivery_address(row)
                                if delivery_addr:
                                    if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=1, height=2,
                                                             density=8, invert=False, smooth=False, flip=False,
                                                             double_width=False, double_height=False, custom_size=True):
                                        success = False
                                    elif not printer_mgr.text("ADDR: " + delivery_addr[0:40] + "\n"):
                                        success = False
                                    elif len(delivery_addr) > 40:
                                        if not printer_mgr.text("      " + delivery_addr[40:80] + "\n"):
                                            success = False
                                
                                # Print address parts detail (floor, apt, intercom)
                                if success:
                                    parts = row.get("client_address_parts")
                                    if parts:
                                        if isinstance(parts, str):
                                            try:
                                                parts = json.loads(parts)
                                            except:
                                                parts = None
                                        if isinstance(parts, dict):
                                            detail_parts = []
                                            if parts.get("floor"):
                                                detail_parts.append(f"Fl:{parts['floor']}")
                                            if parts.get("apartment"):
                                                detail_parts.append(f"Apt:{parts['apartment']}")
                                            if parts.get("intercom"):
                                                detail_parts.append(f"Int:{parts['intercom']}")
                                            if detail_parts:
                                                if not printer_mgr.text("      " + " ".join(detail_parts) + "\n"):
                                                    success = False
                        
                        # --- END DELIVERY INFO ---
                        if success:
                            if not printer_mgr.set(align='left', font='a', bold=False, underline=0, width=1, height=1,
                                                     density=8, invert=False, smooth=False, flip=False,
                                                     double_width=False, double_height=False, custom_size=True):
                                success = False
                            elif not printer_mgr.text(str(row["instructions"]) + "\n"):
                                success = False
                            else:
                                print_flag = True
                        
                elif PTR_DICT_flags[key]:
                    # Kitchen printers
                    if not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=2, height=2,
                                           density=8, invert=False, smooth=False, flip=False,
                                           double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text(keyPtrStr + "\n"):
                        success = False
                    elif not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=4, height=3,
                                             density=8, invert=True, smooth=False, flip=False,
                                             double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text("  " + get_kitchen_readable_time(str(row["fulfill_at"])) + "  \n"):
                        success = False
                    elif not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=1,
                                             density=8, invert=False, smooth=False, flip=False,
                                             double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text(get_readable_phone(row["client_phone"]) + "\n"):
                        success = False
                    elif not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=1,
                                             density=8, invert=True, smooth=False, flip=False,
                                             double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text((row["client_first_name"] + " " + row["client_last_name"])[0:20].ljust(20).rjust(21) + "\n"):
                        success = False
                    else:
                        # --- DELIVERY BANNER ON KITCHEN TICKET ---
                        order_type = str(row.get("type", "pickup")).lower()
                        if success and order_type == "delivery":
                            if not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=2, height=2,
                                                     density=8, invert=True, smooth=False, flip=False,
                                                     double_width=False, double_height=False, custom_size=True):
                                success = False
                            elif not printer_mgr.text(" DELIVERY \n"):
                                success = False
                        
                        # Print instructions
                        if success:
                            if not printer_mgr.set(align='left', font='a', bold=False, underline=0, width=1, height=2,
                                                     density=8, invert=False, smooth=False, flip=False,
                                                     double_width=False, double_height=False, custom_size=True):
                                success = False
                            elif not printer_mgr.text(str(row["instructions"]) + "\n"):
                                success = False
                            else:
                                print_flag = True
                
                if not success:
                    all_success = False
                    continue
                
                # Print items
                addItems = []
                if key == 'PTR_SOUP':
                    addItems = optionItems
                
                for item in (sortedItems + addItems):
                    codePosStr = item["name"].split(':')[0]
                    quantityStr = str(item["quantity"]).rjust(2).ljust(3)
                    
                    if menuPOS.itemPOS.get(codePosStr) is not None:
                        if int(menuPOS.itemPOS[codePosStr][key].strip() or 0):
                            kitchentxt = menuPOS.itemPOS[codePosStr]["NAME_KITCHEN"][0:20]
                            
                            if menuPOS.itemPOS[codePosStr]['NAME_CHINESE']:
                                chinesetxt = menuPOS.itemPOS[codePosStr]['NAME_CHINESE']
                                myFont_chinese = ImageFont.truetype(FONT_PATH, fontSize_chinese)
                                (myFont_chinese_ascent, myFont_chinese_descent) = myFont_chinese.getmetrics()
                                img_chinese = Image.new('1', (myConst.printer_width_dots, myFont_chinese_ascent + 4), color='white')
                                drawChinese = ImageDraw.Draw(img_chinese)
                                drawChinese.text((0, 0), quantityStr + chinesetxt, font=myFont_chinese)
                                
                                if not printer_mgr.image(img_chinese):
                                    success = False
                                    break
                                if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=2,
                                                       density=8, invert=False, smooth=False, flip=False,
                                                       double_width=False, double_height=False, custom_size=True):
                                    success = False
                                    break
                                if not printer_mgr.text("   "):
                                    success = False
                                    break
                            else:
                                if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=2,
                                                       density=8, invert=False, smooth=False, flip=False,
                                                       double_width=False, double_height=False, custom_size=True):
                                    success = False
                                    break
                                if not printer_mgr.text(quantityStr):
                                    success = False
                                    break
                            
                            if not printer_mgr.set(align='left', font='b', bold=True, underline=0, width=2, height=2,
                                                   density=8, invert=False, smooth=False, flip=False,
                                                   double_width=False, double_height=False, custom_size=True):
                                success = False
                                break
                            if not printer_mgr.text(kitchentxt.ljust(19)):
                                success = False
                                break
                            if not printer_mgr.set(align='left', font='a', bold=False, underline=0, width=1, height=1,
                                                   density=8, invert=False, smooth=False, flip=False,
                                                   double_width=False, double_height=False, custom_size=False):
                                success = False
                                break
                            if not printer_mgr.text("{:.2f}".format(item["total_item_price"]).rjust(8) + "\n"):
                                success = False
                                break
                            
                            if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=1, height=2,
                                                   density=8, invert=False, smooth=False, flip=False,
                                                   double_width=False, double_height=False, custom_size=True):
                                success = False
                                break
                            
                            if item["instructions"]:
                                if not printer_mgr.text("  INSTR: " + item["instructions"].strip() + "\n"):
                                    success = False
                                    break
                            
                            for option in item["options"]:
                                if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=1, height=1,
                                                       density=8, invert=False, smooth=False, flip=False,
                                                       double_width=False, double_height=False, custom_size=True):
                                    success = False
                                    break
                                option_text = option["name"].split(':')[1].lstrip() if len(option["name"].split(':')) > 1 else option["name"].split(':')[0].lstrip()
                                if not printer_mgr.text("         " + option_text + "\n"):
                                    success = False
                                    break
                            
                            if not success:
                                break
                    
                    elif key == "PTR_TAKEOUT":
                        # Extra items on takeout receipt
                        if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=2, height=2,
                                               density=8, invert=False, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=True):
                            success = False
                            break
                        if not printer_mgr.text(quantityStr):
                            success = False
                            break
                        if not printer_mgr.set(align='left', font='b', bold=True, underline=0, width=2, height=2,
                                               density=8, invert=False, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=True):
                            success = False
                            break
                        if not printer_mgr.text(item["name"][0:20].ljust(19)):
                            success = False
                            break
                        if not printer_mgr.set(align='left', font='a', bold=False, underline=0, width=1, height=1,
                                               density=8, invert=False, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=False):
                            success = False
                            break
                        if not printer_mgr.text("{:.2f}".format(item["total_item_price"]).rjust(8) + "\n"):
                            success = False
                            break
                        
                        if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=1, height=2,
                                               density=8, invert=False, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=True):
                            success = False
                            break
                        
                        if item["instructions"]:
                            if not printer_mgr.text("  INSTR: " + item["instructions"].strip() + "\n"):
                                success = False
                                break
                        
                        for option in item["options"]:
                            if not printer_mgr.set(align='left', font='a', bold=True, underline=0, width=1, height=1,
                                                   density=8, invert=False, smooth=False, flip=False,
                                                   double_width=False, double_height=False, custom_size=True):
                                success = False
                                break
                            option_text = option["name"].split(':')[1].lstrip() if len(option["name"].split(':')) > 1 else option["name"].split(':')[0].lstrip()
                            if not printer_mgr.text("         " + option_text + "\n"):
                                success = False
                                break
                        
                        if not success:
                            break
                
                if not success:
                    all_success = False
                    continue
                
                # Print footer for takeout
                if key == "PTR_TAKEOUT":
                    if not printer_mgr.set(align='right', font='a', bold=False, underline=0, width=1, height=1,
                                           density=8, invert=False, smooth=False, flip=False,
                                           double_width=False, double_height=False, custom_size=False):
                        success = False
                    elif not printer_mgr.text("tax:  " + str("{:.2f}".format(row["tax_value"])) + "\n"):
                        success = False
                    elif not printer_mgr.set(align='right', font='a', bold=True, underline=0, width=2, height=2,
                                             density=8, invert=False, smooth=False, flip=False,
                                             double_width=False, double_height=False, custom_size=True):
                        success = False
                    elif not printer_mgr.text("TOTAL: " + str("{:.2f}".format((float(row["sub_total_price"]) + float(row["tax_value"])))) + "\n"):
                        success = False
                    
                    if success and row["payment"] == "ONLINE":
                        if not printer_mgr.set(align='center', font='a', bold=True, underline=0, width=3, height=2,
                                               density=8, invert=True, smooth=False, flip=False,
                                               double_width=False, double_height=False, custom_size=True):
                            success = False
                        elif not printer_mgr.text(" PAID: " + row["payment"] + " \n"):
                            success = False
                
                if success and print_flag and key != 'PTR_APP':
                    printer_mgr.cut()
                
                if success:
                    printJobTracker.mark_ticket_printed(order_id, keyPtrStr)
                    print(f"[PrintTicket] Order {order_id} successfully printed on {keyPtrStr}")
                else:
                    all_success = False
                    print(f"[PrintTicket] Order {order_id} failed to print on {keyPtrStr}")
                    
            except Exception as e:
                print(f"[PrintTicket] Exception printing order {order_id} on {keyPtrStr}: {e}")
                traceback.print_exc()
                all_success = False
        
        return all_success
        
    except Exception as err:
        print(f"[PrintTicket] Unexpected error for order {order_id}: {err}")
        traceback.print_exc()
        return False


def fire_orders_improved(ahead_time, config=None):
    """
    Fire orders with improved error handling and retry logic.
    Only marks orders as 'fired' with printed=True if ALL printers succeeded.
    
    For delivery orders, the effective ahead time is increased by the estimated
    delivery driving time plus a configurable buffer. This means delivery orders
    fire earlier than pickup orders to account for transit time.
    
    Args:
        ahead_time: Base minutes ahead (food prep time) from config
        config: Full config dict with delivery_buffer, delivery_speed_mph
    """
    if config is None:
        config = {'delivery_buffer': 10, 'delivery_speed_mph': 25}
    
    print("firing orders")
    connection = mysql.connector.connect(**myConst.mysqlconfig)
    cursor = connection.cursor(dictionary=True)
    fired_ids = []
    
    try:
        # Use a wider SQL window to capture delivery orders that need more lead time.
        # Max possible: ahead_time + max_delivery_drive + buffer
        # We use ahead_time + 60 as a safe upper bound for the SQL query,
        # then do precise per-order filtering in Python.
        max_window = ahead_time + 60  # generous SQL window
        
        sql_select_query = """
            SELECT * FROM {} 
            WHERE (status='accepted' OR (status='fired' AND printed=False)) 
            AND (fulfill_at < DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s MINUTE));
        """.format(myConst.mysql_orders_table)
        cursor.execute(sql_select_query, (max_window,))
        result = cursor.fetchall()
        
        cut_flag = 0
        batchDict = {'time': []}
        order_ids = []
        
        if result is None or len(result) == 0:
            print("Nothing to fire")
            return []
        
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        
        for row in result:
            # Calculate per-order effective ahead time
            effective_ahead = get_effective_ahead_time(row, ahead_time, config)
            
            # Check if this specific order should fire now
            fire_threshold = now_utc + datetime.timedelta(minutes=effective_ahead)
            
            fulfill_at = row.get("fulfill_at")
            if fulfill_at is None:
                # ASAP order - always fire
                should_fire = True
            elif isinstance(fulfill_at, str):
                fulfill_dt = iso8601.parse_date(fulfill_at)
                should_fire = fulfill_dt <= fire_threshold
            elif isinstance(fulfill_at, datetime.datetime):
                if fulfill_at.tzinfo is None:
                    fulfill_dt = fulfill_at.replace(tzinfo=datetime.timezone.utc)
                else:
                    fulfill_dt = fulfill_at
                should_fire = fulfill_dt <= fire_threshold
            else:
                should_fire = True
            
            if not should_fire:
                order_type = str(row.get("type", "pickup")).lower()
                if order_type == "delivery":
                    print(f"[FireOrders] Delivery order {row['id']} not ready yet (need {effective_ahead} min ahead)")
                continue
            
            cut_flag = 1
            batchDict['time'].append(row["fulfill_at"])
            order_ids.append(row["id"])
            
            # Print individual ticket
            count_before = printJobTracker.printed_count(row["id"])
            printed = print_ticket_improved(row, batchDict)
            # Pause between orders only if something actually printed, so retried
            # orders waiting on a stuck printer don't slow every cycle down
            if printJobTracker.printed_count(row["id"]) != count_before:
                time.sleep(4)
            
            # Only mark as successfully printed if print succeeded
            fired_ids.append(('fired', printed, row["id"]))
        
        print(batchDict['time'])
        
        # Print batch tickets
        if batch_flag == 1 and order_ids:
            batch_results = print_batch_improved(batchDict, order_ids)
            print(f"[FireOrders] Batch print results: {batch_results}")
            
            # An order only counts as printed once its batch slips printed too.
            # Otherwise a stuck line/app printer never got the order again.
            batch_orders = batchDict.get("time_by_ptr", {})
            for i, (status, printed, oid) in enumerate(fired_ids):
                for ptr, ptr_orders in batch_orders.items():
                    if ptr in NO_BATCH_STATIONS or ptr in DISABLED_STATIONS:
                        continue
                    if oid in ptr_orders and not printJobTracker.is_batch_printed(ptr[4:].lower(), [oid]):
                        print(f"[FireOrders] Order {oid} batch slip not printed on {ptr[4:].lower()}, will retry")
                        fired_ids[i] = (status, False, oid)
                        break
        
        # Cut app printer at the end
        if cut_flag:
            appPtrMgr = printerManagers.get('app')
            if appPtrMgr:
                appPtrMgr.cut()
        
    except mysql.connector.Error as error:
        print(f"For fire_orders, Failed to get records from database: {error}")
        return []
    finally:
        if connection.is_connected():
            cursor.close()
            connection.close()
            print("MySQL connection is closed for fire_orders")
    
    return fired_ids


def update_fire_orders(fired_ids):
    """Update the database with fired order status."""
    print(fired_ids)
    if fired_ids:
        connection = mysql.connector.connect(**myConst.mysqlconfig)
        cursor = connection.cursor(dictionary=True)
        try:
            sql_update_query = "UPDATE " + myConst.mysql_orders_table + " SET status = %s, printed = %s WHERE id = %s"
            cursor.executemany(sql_update_query, fired_ids)
            connection.commit()
        except mysql.connector.Error as error:
            print(f"For update_fire_orders, Failed to update records to database: {error}")
        finally:
            if connection.is_connected():
                cursor.close()
                connection.close()
                print("MySQL connection is closed for update_fire_orders")
    else:
        print("nothing to fire")


def open_all_printers():
    """Open connections to all printers."""
    print("Opening printer connections...")
    for name, mgr in printerManagers.items():
        # Skip duplicates (rice and soup point to same printer as takeout)
        if name in ['rice', 'soup']:
            continue
        mgr.down_this_cycle = False
        mgr.connect()


def close_all_printers():
    """Close all printer connections."""
    print("Closing printer connections...")
    for name, mgr in printerManagers.items():
        if name in ['rice', 'soup']:
            continue
        mgr.disconnect()


# ============================================================================
# REMAINING FUNCTIONS FROM ORIGINAL CODE
# ============================================================================

def convert_into_mysql_type(orderdata, desc):
    if orderdata is None:
        return None
    elif type(orderdata) == list:
        return json.dumps(orderdata)
    elif type(orderdata) == dict:
        return json.dumps(orderdata)
    elif type(orderdata) == bool:
        return int(orderdata)
    elif mysql.connector.FieldType.get_info(desc[1]) == 'DATETIME':
        # Python < 3.11 fromisoformat() rejects a trailing 'Z' (GloriaFood sends UTC as ...Z)
        if isinstance(orderdata, str) and orderdata.endswith('Z'):
            orderdata = orderdata[:-1] + '+00:00'
        return datetime.datetime.fromisoformat(orderdata)
    else:
        pass
    return orderdata


def insert_varibles_into_table(order):
    cur_status = ""
    connection = None
    try:
        connection = mysql.connector.connect(**mysqlconfig)
        cursor = connection.cursor(buffered=True)
        cursor.execute("SELECT status FROM " + mysql_table + " WHERE id=%s", (order['id'],))
        row = cursor.fetchone()
        if row:
            cur_status = row[0]
        else:
            cur_status = ""
    except mysql.connector.Error as error:
        print(f"Failed to SELECT status in MySQL table {error}")
        cur_status = ""
    finally:
        if connection and connection.is_connected():
            cursor.close()
            connection.close()
            print("MySQL connection is closed for SELECT status")
    
    try:
        connection = mysql.connector.connect(**mysqlconfig)
        cursor = connection.cursor(buffered=True)
        
        if ((order["status"] == "pending" and (cur_status == "" or cur_status == "timed_out"))
            or (order["status"] == "accepted" and (cur_status == "" or cur_status == "pending" or cur_status == "timed_out"))
            or (order["status"] == "rejected")
            or (order["status"] == "canceled")
            or (order["status"] == "timed_out" and (cur_status == "" or cur_status == "pending"))):
            
            cursor.execute("SELECT * FROM " + mysql_table + " LIMIT 1")
            
            select_line = ''
            values_line = ''
            duplicates = ''
            records = list()
            
            for desc in cursor.description:
                if desc[0] in order:
                    select_line = select_line + desc[0] + ", "
                    values_line = values_line + "%s, "
                    duplicates = duplicates + desc[0] + "=" + "VALUES(" + desc[0] + "), "
                    if desc[0] == 'printed':
                        records.append(False)
                    else:
                        records.append(convert_into_mysql_type(order[desc[0]], desc))
            select_line = select_line[:-2]
            values_line = values_line[:-2]
            duplicates = duplicates[:-2]
            
            mySql_insert_query = "INSERT INTO " + mysql_table + " (" + select_line + ") VALUES (" + values_line + ") ON DUPLICATE KEY UPDATE " + duplicates + ";"
            
            cursor.execute(mySql_insert_query, tuple(records))
            connection.commit()
            print("Record inserted successfully into " + mysql_table + " table")
        else:
            print("Skip Record inserted since " + cur_status + " superceds " + order["status"])
            pass
    except mysql.connector.Error as error:
        print(f"Failed to insert into MySQL table {error}")
    finally:
        if connection and connection.is_connected():
            cursor.close()
            connection.close()
            print("MySQL connection is closed")


def insert_order_by_fulfill_at(order, json_data):
    if order["fulfill_at"] is None:
        json_data.append(order)
        print("new " + order["status"] + ": " + str(order["id"]) + ":\t" + "ASAP" + "\t " + order["client_first_name"] + " " + order["client_last_name"])
    else:
        for i in range(len(json_data)):
            if json_data[i]["fulfill_at"] is None:
                json_data.insert(i, order)
                break
            elif order["fulfill_at"] < json_data[i]["fulfill_at"]:
                json_data.insert(i, order)
                break
        else:
            json_data.append(order)
        print("new " + order["status"] + ": " + str(order["id"]) + ":\t" + iso8601.parse_date(order["fulfill_at"]).astimezone(est_tz).strftime("%m-%d %I:%M %p") + "\t " + order["client_first_name"] + " " + order["client_last_name"])
    return json_data


def save_json_file(file_name_str, json_data):
    try:
        with open(file_name_str, 'w') as outfile:
            json.dump(json_data, outfile)
    except:
        print("error opening to update" + file_name_str)
        pass
    print("saved new order to " + file_name_str)


def read_json_file(file_name_str):
    try:
        if os.stat(file_name_str).st_size != 0:
            try:
                with open(file_name_str) as f:
                    return json.load(f)
            except IOError:
                print("error opening to load " + file_name_str)
                return []
        else:
            print("empty file" + file_name_str)
            return []
    except IOError:
        print("no file" + file_name_str)
        return []


def poll_api():
    print("start polling api")
    polled_data = {"count": 0, "orders": []}
    for header_gloriafood in headers_gloriafood:
        try:
            r = requests.post(url_gloriafood, headers=header_gloriafood, timeout=15)
            polled_data["count"] = polled_data["count"] + r.json()["count"]
            polled_data["orders"] = polled_data["orders"] + r.json()["orders"]
        except requests.exceptions.Timeout:
            print("[poll_api] GloriaFood API request timed out (15s)")
        except requests.exceptions.ConnectionError:
            print("[poll_api] GloriaFood API connection error")
        except Exception as e:
            print(f"[poll_api] error polling: {e}")
    return polled_data


def send_order_sms(order):
    print("sms order status: " + order['status'])
    if order["fulfill_at"] is None:
        timeStr = 'ASAP'
        dateStr = 'today'
    else:
        timeStr = iso8601.parse_date(str(order["fulfill_at"])).astimezone(est_tz).strftime("%-I:%M %p")
        dateStr = iso8601.parse_date(str(order["fulfill_at"])).astimezone(est_tz).strftime("%m-%d")
        if dateStr == "12-24" or dateStr == "12-31":
            dateStr = "on " + holiday_str + " Eve"
        elif dateStr == datetime.datetime.now().strftime("%m-%d"):
            dateStr = "today"
        else:
            dateStr = "on " + datetime.datetime.now().strftime("%m-%d")
    
    # Determine order type for message wording
    order_type = str(order.get("type", "pickup")).lower()
    is_delivery = (order_type == "delivery")
    
    if is_delivery:
        ready_action = "is on its way for delivery now"
        ready_instruction = "Your driver is en route"
        fulfill_word = "delivery"
    else:
        ready_action = "is ready for pick up now"
        ready_instruction = "Have your order number or phone number ready"
        fulfill_word = "pickup"
    
    message = None
    if order["status"] == 'ready':
        print("ready sms to: " + order['client_first_name'] + " " + order['client_last_name'] + " " + order['client_email'])
        subject = "China Sky Order #: " + str(order['id']) + (" - Out for Delivery" if is_delivery else " is Ready")
        body = "Dear " + order['client_first_name'] + ",<br><br>" + "Your China Sky order #: " + str(order["id"]) + " " + ready_action + ".<br><br>" + ready_instruction + "<br><br>Thank you<br><br>Check Order Status: " + '<a href="https://www.chinaskywinchester.com/status.php?orderid=' + str(order['id']) + '">https://www.chinaskywinchester.com/status.php</a>'
        recipients = [order['client_email']]
        send_email(subject, body, sender, recipients, password)
        message = client.messages.create(
            body=order["client_first_name"].capitalize() + " " + order["client_last_name"].capitalize() + ",\n\n" + "Your China Sky order #: " + str(order["id"]) + " " + ready_action + ".\n\n" + ready_instruction + "\n\nThank you\n\nCheck Order Status: \nhttps://www.chinaskywinchester.com/status.php?orderid=" + str(order['id']),
            from_=chinasky_number,
            to=order["client_phone"]
        )
        time.sleep(1)
    elif order["status"] == 'pending':
        print("pending sms")
    elif order["status"] == 'canceled' or order["status"] == 'rejected':
        print("pending sms")
        message = client.messages.create(
            body=order["client_first_name"].capitalize() + " " + order["client_last_name"].capitalize() + ",\n\n" + order["status"].upper() + " China Sky order #: " + str(order["id"]) + " for a " + timeStr + " " + fulfill_word + " " + dateStr + ".\n\n" + "You can reorder at www.chinaskywinchester.com\n\nThank you\n\nCheck Order Status: \nhttps://www.chinaskywinchester.com/status.php?orderid=" + str(order['id']),
            from_=chinasky_number,
            to=order["client_phone"]
        )
        time.sleep(1)
    else:
        print("NOT ready or pending sms")
    
    try:
        if message:
            print(message.sid)
    except:
        print("error sms")


def scanned_orders():
    rows = []
    connection = mysql.connector.connect(**myConst.mysqlconfig)
    cursor = connection.cursor(dictionary=True)
    try:
        sql_select_query = "SELECT id, location FROM " + myConst.mysql_scanned_table
        cursor.execute(sql_select_query)
        rows = cursor.fetchall()
    except mysql.connector.Error as error:
        print(f"For scanned SELECT, Failed to update records to database: {error}")
    finally:
        if connection.is_connected():
            cursor.close()
            connection.close()
            print("MySQL connection is closed for scanned SELECT")
    
    for row in rows:
        connection = mysql.connector.connect(**myConst.mysqlconfig)
        cursor = connection.cursor(dictionary=True)
        try:
            sql_update_query = "UPDATE " + myConst.mysql_orders_table + " SET status = %s, location = %s WHERE id = %s"
            cursor.execute(sql_update_query, ('ready', row['location'], row['id']))
            connection.commit()
        except mysql.connector.Error as error:
            print(f"For scanned UPDATE, Failed to update records to database: {error}")
        finally:
            if connection.is_connected():
                cursor.close()
                connection.close()
                print("MySQL connection is closed for scanned UPDATE")
        
        connection = mysql.connector.connect(**myConst.mysqlconfig)
        cursor = connection.cursor(dictionary=True)
        try:
            sql_delete_query = "DELETE FROM " + myConst.mysql_scanned_table + " WHERE id = %s AND location = %s"
            cursor.execute(sql_delete_query, (row['id'], row['location']))
            connection.commit()
        except mysql.connector.Error as error:
            print(f"For scanned DELETE, Failed to update records to database: {error}")
        finally:
            if connection.is_connected():
                cursor.close()
                connection.close()
                print("MySQL connection is closed for scanned DELETE")
        
        connection = mysql.connector.connect(**myConst.mysqlconfig)
        cursor = connection.cursor(dictionary=True)
        sms_send_flag = 0
        try:
            sql_select_query = "SELECT * FROM " + myConst.mysql_orders_table + " WHERE id = %s AND ((DATE_ADD(scan_time, INTERVAL 3 MINUTE) < UTC_TIMESTAMP()) OR scan_time IS NULL)"
            cursor.execute(sql_select_query, (row['id'],))
            smsrow = cursor.fetchone()
            while smsrow is not None:
                print(smsrow)
                send_order_sms(smsrow)
                sms_send_flag = 1
                smsrow = cursor.fetchone()
        except mysql.connector.Error as error:
            print(f"For scanned SELECT, Failed to select records to database: {error}")
        finally:
            if connection.is_connected():
                cursor.close()
                connection.close()
                print("MySQL connection is closed for scanned SELECT")
        
        if sms_send_flag:
            connection = mysql.connector.connect(**myConst.mysqlconfig)
            cursor = connection.cursor(dictionary=True)
            try:
                sql_update_query = "UPDATE " + myConst.mysql_orders_table + " SET scan_time = %s WHERE id = %s"
                cursor.execute(sql_update_query, (datetime.datetime.now(datetime.timezone.utc), row['id']))
                connection.commit()
            except mysql.connector.Error as error:
                print(f"For scanned UPDATE, Failed to update records to database: {error}")
            finally:
                if connection.is_connected():
                    cursor.close()
                    connection.close()
                    print("MySQL connection is closed for scanned UPDATE scan_time")


# ============================================================================
# SHIPDAY INTEGRATION - Poll delivery status from Shipday
# ============================================================================
# GloriaFood auto-syncs delivery orders to Shipday. This function polls
# Shipday each cycle to get the current delivery stage and writes it back
# to MySQL. Shipday uses the GloriaFood order ID as the orderNumber.
#
# Shipday delivery stages (from activityLog timestamps):
#   PLACED -> ASSIGNED -> STARTED -> PICKED_UP -> ARRIVED -> DELIVERED
#                                                          -> FAILED
#
# MySQL mapping:
#   shipday_status column = raw Shipday stage (for tracking/display)
#   status column updated only on terminal states:
#     ALREADY_DELIVERED -> 'delivered'
#     FAILED_DELIVERY   -> 'failed_delivery'

SHIPDAY_API_BASE = "https://api.shipday.com"


def _get_shipday_headers():
    """Build Shipday API request headers."""
    return {
        "Authorization": f"Basic {myConst.shipday_api_key}",
        "Accept": "application/json"
    }


def _determine_shipday_stage(order_data):
    """
    Determine the current delivery stage from a Shipday order response.
    
    Checks activityLog timestamps in reverse order (most advanced wins).
    Also checks orderStatus.orderState for terminal states.
    
    Args:
        order_data: Shipday order object (dict) from API response
    
    Returns:
        Tuple of (stage_string, carrier_name_or_None)
    """
    carrier_name = None
    
    # Get carrier info if assigned
    assigned_carrier = order_data.get("assignedCarrier")
    if assigned_carrier and assigned_carrier.get("name"):
        carrier_name = assigned_carrier["name"]
    
    # Check orderState for terminal states
    order_status = order_data.get("orderStatus", {})
    order_state = order_status.get("orderState", "")
    
    if order_state == "ALREADY_DELIVERED":
        return ("DELIVERED", carrier_name)
    elif order_state == "FAILED_DELIVERY":
        return ("FAILED", carrier_name)
    elif order_state == "INCOMPLETE":
        return ("INCOMPLETE", carrier_name)
    
    # For active orders, check activityLog timestamps to determine stage
    activity = order_data.get("activityLog", {})
    
    # Check from most advanced to least
    if activity.get("deliveryTime"):
        return ("DELIVERED", carrier_name)
    elif activity.get("failedDeliveryTime"):
        return ("FAILED", carrier_name)
    elif activity.get("arrivedTime"):
        return ("ARRIVED", carrier_name)
    elif activity.get("pickedUpTime"):
        return ("PICKED_UP", carrier_name)
    elif activity.get("startTime"):
        return ("STARTED", carrier_name)
    elif activity.get("assignedTime"):
        return ("ASSIGNED", carrier_name)
    else:
        return ("PLACED", carrier_name)


def poll_shipday_order(order_id):
    """
    Poll Shipday API for a single order's delivery status.
    
    Args:
        order_id: GloriaFood order ID (used as orderNumber in Shipday)
    
    Returns:
        Dict with keys: stage, carrier, raw_response, or None on failure
    """
    try:
        url = f"{SHIPDAY_API_BASE}/orders/{order_id}"
        response = requests.get(url, headers=_get_shipday_headers(), timeout=10)
        
        if response.status_code == 404:
            # Order not yet synced to Shipday, or wrong orderNumber
            print(f"[Shipday] Order #{order_id} not found in Shipday")
            return None
        
        if response.status_code != 200:
            print(f"[Shipday] API error {response.status_code} for order #{order_id}: {response.text[:200]}")
            return None
        
        data = response.json()
        
        # API returns an array - get the first (and usually only) result
        if isinstance(data, list):
            if len(data) == 0:
                print(f"[Shipday] Order #{order_id}: empty response")
                return None
            data = data[0]
        
        stage, carrier = _determine_shipday_stage(data)
        
        # Extract tracking link (Shipday provides this as a customer-facing URL)
        tracking_link = data.get("trackingLink") or None
        
        return {
            "stage": stage,
            "carrier": carrier,
            "tracking_link": tracking_link,
            "raw": data
        }
        
    except requests.exceptions.Timeout:
        print(f"[Shipday] Timeout polling order #{order_id}")
        return None
    except requests.exceptions.ConnectionError:
        print(f"[Shipday] Connection error polling order #{order_id}")
        return None
    except Exception as e:
        print(f"[Shipday] Error polling order #{order_id}: {e}")
        return None


def poll_shipday_deliveries():
    """
    Poll Shipday for status updates on all active delivery orders.
    
    Queries MySQL for delivery orders that haven't reached a terminal state,
    polls Shipday for each, and updates MySQL with the current delivery stage.
    
    Only runs if shipday_api_key is configured in myConst.py.
    """
    if not myConst.shipday_api_key:
        return
    
    connection = None
    try:
        connection = mysql.connector.connect(**myConst.mysqlconfig)
        cursor = connection.cursor(dictionary=True)
        
        # Find active delivery orders: only those already fired/ready (not still waiting to print)
        # Limited to last 24 hours to avoid polling old historical orders
        sql_select = """
            SELECT id, status, shipday_status, shipday_tracking_link FROM {} 
            WHERE type = 'delivery' 
            AND status IN ('fired', 'ready')
            AND (shipday_status IS NULL OR shipday_status NOT IN ('DELIVERED', 'FAILED', 'INCOMPLETE'))
            AND fulfill_at > DATE_SUB(UTC_TIMESTAMP(), INTERVAL 24 HOUR)
        """.format(myConst.mysql_orders_table)
        
        cursor.execute(sql_select)
        delivery_orders = cursor.fetchall()
        
        if not delivery_orders:
            return
        
        print(f"[Shipday] Polling {len(delivery_orders)} active delivery order(s)")
        
        for row in delivery_orders:
            order_id = row["id"]
            current_shipday_status = row.get("shipday_status", "")
            
            result = poll_shipday_order(order_id)
            if result is None:
                continue
            
            new_stage = result["stage"]
            carrier = result["carrier"]
            tracking_link = result["tracking_link"]
            
            # Skip if nothing changed (stage same AND no new tracking link to store)
            current_tracking = row.get("shipday_tracking_link", "")
            if new_stage == current_shipday_status and (not tracking_link or tracking_link == current_tracking):
                continue
            
            print(f"[Shipday] Order #{order_id}: {current_shipday_status or 'N/A'} -> {new_stage}" +
                  (f" (driver: {carrier})" if carrier else "") +
                  (f" tracking: {tracking_link}" if tracking_link and tracking_link != current_tracking else ""))
            
            # Build MySQL update
            update_fields = ["shipday_status = %s"]
            update_values = [new_stage]
            
            if carrier:
                update_fields.append("shipday_carrier = %s")
                update_values.append(carrier)
            
            if tracking_link:
                update_fields.append("shipday_tracking_link = %s")
                update_values.append(tracking_link)
            
            # Update main status for terminal states
            if new_stage == "DELIVERED":
                update_fields.append("status = %s")
                update_values.append("delivered")
                print(f"[Shipday] Order #{order_id} DELIVERED - updating status")
            elif new_stage == "FAILED":
                update_fields.append("status = %s")
                update_values.append("failed_delivery")
                print(f"[Shipday] Order #{order_id} FAILED DELIVERY - updating status")
            
            update_values.append(order_id)
            
            sql_update = "UPDATE {} SET {} WHERE id = %s".format(
                myConst.mysql_orders_table,
                ", ".join(update_fields)
            )
            
            try:
                update_conn = mysql.connector.connect(**myConst.mysqlconfig)
                update_cursor = update_conn.cursor()
                update_cursor.execute(sql_update, tuple(update_values))
                update_conn.commit()
            except mysql.connector.Error as error:
                print(f"[Shipday] MySQL error updating order #{order_id}: {error}")
            finally:
                if update_conn and update_conn.is_connected():
                    update_cursor.close()
                    update_conn.close()
            
            # Small delay between API calls to be nice to Shipday's rate limit
            time.sleep(0.5)
    
    except mysql.connector.Error as error:
        print(f"[Shipday] MySQL error fetching delivery orders: {error}")
    except Exception as e:
        print(f"[Shipday] Error in poll_shipday_deliveries: {e}")
        traceback.print_exc()
    finally:
        if connection and connection.is_connected():
            cursor.close()
            connection.close()


def main():
    # Parse command line arguments
    parser = argparse.ArgumentParser(
        description='Restaurant order printing system - polls GloriaFood API and prints orders',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python redo_improved.py                          # Default settings (15 min ahead, 30 sec poll)
    python redo_improved.py --aheadtime 20           # Fire orders 20 minutes ahead
    python redo_improved.py --wait_time 60           # Poll every 60 seconds
    python redo_improved.py --aheadtime 10 --wait_time 15  # Both custom
    python redo_improved.py --no-scan                # Disable scan input (background mode)

Runtime Configuration:
    You can change settings while the app is running by editing
    the config file: redo_config.txt
    
    Format (one per line):
        aheadtime=15
        wait_time=30
        delivery_buffer=10
        delivery_speed_mph=25
    
    The app checks this file each loop cycle and applies changes automatically.
    
Delivery Support:
    Delivery orders automatically fire earlier than pickup orders.
    Fire time = aheadtime + estimated_drive_time + delivery_buffer
    Drive time is estimated using Google Routes API (or Haversine fallback).

Scan Input (replaces testScan.py):
    While running, type directly into the terminal:
      counter          <- sets location to "counter"
      1170054692       <- marks order #1170054692 as ready at "counter"
      1170054693       <- marks order #1170054693 as ready at "counter"
      window           <- changes location to "window"
      1170054694       <- marks order #1170054694 as ready at "window"
    Use --no-scan to disable this when running as a background service.
        """
    )
    parser.add_argument('--aheadtime', type=int, default=15,
                        help='Minutes ahead of fulfill time to fire/send orders (default: 15)')
    parser.add_argument('--wait_time', type=int, default=30,
                        help='Seconds between polling cycles (default: 30)')
    parser.add_argument('--delivery_buffer', type=int, default=10,
                        help='Extra minutes buffer for delivery orders (default: 10)')
    parser.add_argument('--delivery_speed_mph', type=int, default=25,
                        help='Assumed average driving speed in mph (default: 25)')
    parser.add_argument('--config', type=str, default='redo_config.txt',
                        help='Config file path for runtime changes (default: redo_config.txt)')
    parser.add_argument('--no-scan', action='store_true',
                        help='Disable scan input from terminal (for background/service mode)')
    parser.add_argument('--no-focus', action='store_true',
                        help='Disable terminal focus keepalive (for non-barcode-scanner use)')
    parser.add_argument('--focus-interval', type=int, default=5,
                        help='Seconds between terminal refocus checks (default: 5)')
    
    args = parser.parse_args()
    
    # Initial values from command line
    config = {
        'wait_time': args.wait_time,
        'aheadtime': args.aheadtime,
        'delivery_buffer': args.delivery_buffer,
        'delivery_speed_mph': args.delivery_speed_mph
    }
    config_file = args.config
    
    # Create initial config file if it doesn't exist
    if not os.path.exists(config_file):
        save_config(config_file, config)
        print(f"Created config file: {config_file}")
    
    google_api_status = "ACTIVE" if myConst.google_routes_api_key else "NOT SET (using Haversine fallback)"
    shipday_status = "ACTIVE" if myConst.shipday_api_key else "NOT SET (delivery tracking disabled)"
    
    print("=" * 60)
    print("  REDO.PY - IMPROVED VERSION (with Delivery Support)")
    print("=" * 60)
    print(f"  Ahead Time:       {config['aheadtime']} minutes (food prep)")
    print(f"  Poll Interval:    {config['wait_time']} seconds")
    print(f"  Delivery Buffer:  {config['delivery_buffer']} minutes")
    print(f"  Delivery Speed:   {config['delivery_speed_mph']} mph (Haversine fallback)")
    print(f"  Google Routes:    {google_api_status}")
    print(f"  Shipday:          {shipday_status}")
    print(f"  Heartbeat File:   {HEARTBEAT_FILE}")
    print(f"  Heartbeat Stale:  {HEARTBEAT_MAX_AGE}s ({HEARTBEAT_MAX_AGE // 60} min)")
    print(f"  Config File:      {config_file}")
    print("=" * 60)
    if not myConst.google_routes_api_key:
        print("  NOTE: Set google_routes_api_key in myConst.py for")
        print("        accurate traffic-aware delivery times.")
    if not myConst.shipday_api_key:
        print("  NOTE: Set shipday_api_key in myConst.py for")
        print("        delivery driver tracking via Shipday.")
    print(f"  TIP: Edit {config_file} to change settings at runtime")
    print(f"  TIP: Run watchdog.py in another terminal for monitoring")
    if not args.no_scan:
        print(f"  SCAN: Type order IDs below to mark orders ready")
        print(f"        Type a location name first, then order IDs")
        if not args.no_focus:
            print(f"  FOCUS: Terminal keepalive ON (every {args.focus_interval}s for barcode scanner)")
        else:
            print(f"  FOCUS: Disabled (--no-focus)")
    else:
        print(f"  SCAN: Disabled (--no-scan)")
    print("=" * 60)
    print()
    
    consecutive_errors = 0
    max_consecutive_errors = 5
    
    # Start internal watchdog thread
    watchdog = WatchdogThread(max_age=HEARTBEAT_MAX_AGE, check_interval=30)
    watchdog.start()
    
    # Start scan input thread (unless --no-scan)
    if not args.no_scan:
        scanner = ScanInputThread()
        scanner.start()
        
        # Start terminal focus keepalive (unless --no-focus)
        if not args.no_focus:
            focus_thread = TerminalFocusThread(interval=args.focus_interval)
            focus_thread.start()
    
    # Write initial heartbeat
    write_heartbeat("startup")
    
    while True:
        try:
            write_heartbeat("config_check")
            
            # Check for config file changes
            new_config = load_config(config_file, config)
            if new_config != config:
                print("\n" + "=" * 60)
                print("  CONFIG CHANGED - Applying new settings")
                print("=" * 60)
                if new_config['aheadtime'] != config['aheadtime']:
                    print(f"  Ahead Time:       {config['aheadtime']} -> {new_config['aheadtime']} minutes")
                if new_config['wait_time'] != config['wait_time']:
                    print(f"  Poll Interval:    {config['wait_time']} -> {new_config['wait_time']} seconds")
                if new_config.get('delivery_buffer') != config.get('delivery_buffer'):
                    print(f"  Delivery Buffer:  {config.get('delivery_buffer')} -> {new_config.get('delivery_buffer')} minutes")
                if new_config.get('delivery_speed_mph') != config.get('delivery_speed_mph'):
                    print(f"  Delivery Speed:   {config.get('delivery_speed_mph')} -> {new_config.get('delivery_speed_mph')} mph")
                print("=" * 60 + "\n")
                config = new_config
            
            write_heartbeat("polling_api")
            
            # Poll for new orders
            polled_data = poll_api()
            print("poll_api")
            
            write_heartbeat("processing_orders")
            
            for order in polled_data["orders"]:
                # Log delivery orders specially
                order_type = str(order.get("type", "pickup")).lower()
                if order_type == "delivery":
                    print(f"[DELIVERY ORDER] #{order.get('id')} to: {order.get('client_address', 'N/A')}")
                
                save_json_file(order["status"] + "_data.json", insert_order_by_fulfill_at(order, read_json_file(order["status"] + "_data.json")))
                insert_varibles_into_table(order)
                if send_sms:
                    send_order_sms(order)
            
            print("insert poll")
            
            write_heartbeat("opening_printers")
            
            # Open printer connections
            open_all_printers()
            print("open printers")
            
            write_heartbeat("firing_orders")
            print("update_fire_orders")
            
            # Fire orders using improved function (pass full config for delivery calc)
            fired_ids = fire_orders_improved(config['aheadtime'], config)
            update_fire_orders(fired_ids)
            
            print("update_fire_orders DONE")
            
            write_heartbeat("scanned_orders")
            print("scanned_orders")
            
            scanned_orders()
            print("scanned_orders DONE")
            
            # Poll Shipday for delivery status updates
            write_heartbeat("shipday_poll")
            poll_shipday_deliveries()
            
            print(f"loop {datetime.datetime.now().strftime('%-I:%M')} | ahead={config['aheadtime']}min wait={config['wait_time']}s dlvr_buf={config.get('delivery_buffer', 10)}min")
            
            # Write heartbeat on successful loop completion
            write_heartbeat("complete")
            
            # Reset error counter on success
            consecutive_errors = 0
            
        except Exception as e:
            consecutive_errors += 1
            print(f"ERROR in main loop: {e}")
            traceback.print_exc()
            
            # Alert based on severity
            if consecutive_errors >= max_consecutive_errors:
                print("CRITICAL: Multiple consecutive errors!")
                os.system('afplay /System/Library/Sounds/Sosumi.aiff')
                os.system('afplay /System/Library/Sounds/Sosumi.aiff')
                say("Critical Printer Error!")
                os.system('afplay /System/Library/Sounds/Sosumi.aiff')
                os.system('afplay /System/Library/Sounds/Sosumi.aiff')
            else:
                print(f"Error #{consecutive_errors}, will retry...")
                # Close and reopen printers on error
                close_all_printers()
                time.sleep(2)
        
        finally:
            # Always close printer connections at end of loop
            # This ensures clean state for next iteration
            close_all_printers()
        
        time.sleep(config['wait_time'])


def load_config(config_file, defaults):
    """Load configuration from file. Returns defaults if file doesn't exist or has errors."""
    config = defaults.copy()
    
    try:
        if os.path.exists(config_file):
            with open(config_file, 'r') as f:
                for line in f:
                    line = line.strip()
                    if '=' in line and not line.startswith('#'):
                        key, value = line.split('=', 1)
                        key = key.strip()
                        value = value.strip()
                        
                        if key == 'aheadtime':
                            config['aheadtime'] = int(value)
                        elif key == 'wait_time':
                            config['wait_time'] = int(value)
                        elif key == 'delivery_buffer':
                            config['delivery_buffer'] = int(value)
                        elif key == 'delivery_speed_mph':
                            config['delivery_speed_mph'] = int(value)
    except Exception as e:
        print(f"Warning: Could not read config file: {e}")
    
    return config


def save_config(config_file, config):
    """Save configuration to file."""
    try:
        with open(config_file, 'w') as f:
            f.write("# REDO.PY Runtime Configuration\n")
            f.write("# Edit this file while the app is running to change settings\n")
            f.write("# Changes are applied on the next loop cycle\n")
            f.write("#\n")
            f.write(f"# aheadtime: Minutes ahead of fulfill time to fire orders (food prep time)\n")
            f.write(f"aheadtime={config['aheadtime']}\n")
            f.write(f"#\n")
            f.write(f"# wait_time: Seconds between polling cycles\n")
            f.write(f"wait_time={config['wait_time']}\n")
            f.write(f"#\n")
            f.write(f"# delivery_buffer: Extra minutes to add for delivery orders\n")
            f.write(f"delivery_buffer={config.get('delivery_buffer', 10)}\n")
            f.write(f"#\n")
            f.write(f"# delivery_speed_mph: Assumed average driving speed for delivery\n")
            f.write(f"delivery_speed_mph={config.get('delivery_speed_mph', 25)}\n")
    except Exception as e:
        print(f"Warning: Could not save config file: {e}")


if __name__ == "__main__":
    print("Starting REDO.PY - IMPROVED VERSION")
    main()