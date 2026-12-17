import csv
import menuPOS
import local_secrets

printer_width_dots = 512

mysqlconfig = {
  'user': 'chinasky_chinasky',
  'password': local_secrets.mysql_password,
  'host': '98.142.109.154',
  'database': 'chinasky_test',
  'connection_timeout': 10,
}

mysql_orders_table = "Orders2"
mysql_scanned_table = "scanned"

restaurantID = {
    170048: "Online",
    343344: "PreOrder",
    423967: "Test",
    419971: "PreOrder",
    604481: "PreOrder",
    653886: "Test",
    1: "Phone",
    2: "DOS"
}
DOS_RESTAURANT_ID = 2   # orders uploaded from the DOS POS (dos_orders.py), never printed here

# ============================================================================
# RESTAURANT LOCATION (27 Converse Pl, Winchester, MA 01890)
# ============================================================================
restaurant_lat = 42.4529
restaurant_lng = -71.1370

# ============================================================================
# GOOGLE ROUTES API
# Used for accurate delivery time estimation with real-time traffic.
# Get your key at: https://console.cloud.google.com/apis/credentials
# Enable "Routes API" in your Google Cloud project.
# Falls back to Haversine distance estimate if key is empty or API fails.
# ============================================================================
google_routes_api_key = local_secrets.google_routes_api_key  # set in local_secrets.py

# ============================================================================
# SHIPDAY API
# Used to poll delivery order status from Shipday's dispatch system.
# GloriaFood auto-syncs orders to Shipday. This polls Shipday each cycle
# to get driver/delivery status updates and writes them back to MySQL.
# Get your API key from: Shipday Dashboard > Integrations tab
# Leave empty to disable Shipday polling.
# ============================================================================
shipday_api_key = local_secrets.shipday_api_key  # set in local_secrets.py

# ============================================================================
# PRINTER IP ADDRESSES (Epson TM-T88V network printers)
# ============================================================================
printer_ips = {
    'takeout': '10.27.1.11',
    'line':    '10.27.1.16',
    'app':     '10.27.1.13',
    'sushi':   '10.27.1.14',
    'bar':     '10.27.1.15',
    # rice and soup share the takeout printer (mapped in redo_improved.py)
}
