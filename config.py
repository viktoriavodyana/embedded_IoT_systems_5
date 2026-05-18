import os

def try_parse_int(value):
    try:
        return int(value)
    except Exception:
        return None

STORE_API_HOST = os.environ.get("STORE_API_HOST") or "localhost"
STORE_API_PORT = try_parse_int(os.environ.get("STORE_API_PORT")) or 8080
STORE_API_URL  = f"http://{STORE_API_HOST}:{STORE_API_PORT}"
STORE_WS_URL   = f"ws://{STORE_API_HOST}:{STORE_API_PORT}/ws/"
MAP_FILE = "map.html"

MAP_HOST = os.environ.get("MAP_HOST") or "0.0.0.0"
MAP_PORT = try_parse_int(os.environ.get("MAP_PORT")) or 8000

CSV_ACC_FILE = os.environ.get("CSV_ACC_FILE") or ""
CSV_GPS_FILE = os.environ.get("CSV_GPS_FILE") or ""

SMTP_HOST     = os.environ.get("SMTP_HOST")     or "smtp.gmail.com"
SMTP_PORT     = try_parse_int(os.environ.get("SMTP_PORT")) or 587
SMTP_USER     = os.environ.get("SMTP_USER")     or ""
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD") or ""
DEFAULT_SUBSCRIBERS = os.environ.get("DEFAULT_SUBSCRIBERS") or "vodyanayaviktoria@gmail.com"
