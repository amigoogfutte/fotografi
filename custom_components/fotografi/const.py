"""Konstanter for Fotografi."""

DOMAIN = "fotografi"
APP_URL = "/fotografi-app"
PANEL_URL_PATH = "fotografi"
STORAGE_DIR = "fotografi"
VERSION = "1.5.0"

# Mapper på NAS'en som typisk indeholder billeder (der ledes i /media/<lager>/<navn>)
BILLED_MAPPENAVNE = ["billeder", "fotos", "foto", "fotografier", "photos", "photo", "pictures", "billede", "mobilbilleder", "camera uploads"]
UDELUK_STANDARD = ["Backup", "Film", "Musik", "Music"]
SCAN_HVER_TIME = 6

# Stednavne hentes fra OpenStreetMap (Nominatim). Højst ét opslag i sekundet.
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
USER_AGENT = "Fotografi-HomeAssistant/" + VERSION + " (github.com/amigoogfutte/Fotografi)"
STED_GITTER = 0.02  # ca. 2 km – billeder inden for samme felt får samme stednavn
