"""Settings"""

import os
from appdirs import user_data_dir
from mcsc_gui.core.user_settings import UserSettings
_user_settings = UserSettings().user_settings

DEBUG = os.environ.get("MCSC_DEBUG", "").lower() in {"1", "true", "yes"}
# MISC APP SETTINGS
# The data folder keeps the historical "mcsc" name so existing installs keep their data
DATA_DIR_PATH = user_data_dir("mcsc")
LOG_DIR_PATH = os.path.join(DATA_DIR_PATH, "logs")
TELEMETRY_DIR_PATH = os.path.join(DATA_DIR_PATH, "telemetry")
TELEMETRY_API = "https://mcscreator.altervista.org/telemetry/receiver.php"
PACKAGE_NAME = "minecraft-server-creator"
PYPI_PACKAGE_URL = f"https://pypi.org/pypi/{PACKAGE_NAME}/json"

# DB
BACKEND = "json"
USER_SETTINGS_FILENAME = "user_settings.json"
USER_SETTINGS_PATH = os.path.join(DATA_DIR_PATH, "config")
USER_SETTINGS_FILE_PATH = os.path.join(USER_SETTINGS_PATH, USER_SETTINGS_FILENAME)

# TRANSLATION SETTINGS
DEFAULT_LANGUAGE = _user_settings.get("language", "en")
AVAILABLE_LANGAGUES = ["en", "it"]

# SERVERS SETTINGS (server management is handled by the pymcsc library)
SERVER_DIR_PATH = os.path.join(DATA_DIR_PATH, "servers")
SERVERS_JSON_PATH = os.path.join(DATA_DIR_PATH, "config", "servers.json")
JAR_VERSIONS_FILTER = "stable"  # "stable", "none"
MAX_LOG_LINES = 300
SERVER_STOP_TIMEOUT = 60  # seconds before a server that doesn't stop gets killed
# Java runtimes downloaded by pymcsc (shared by every server, never removed automatically)
JAVA_DIR_PATH = os.path.join(DATA_DIR_PATH, "java")

# BACKUPS (archives are created by pymcsc in BACKUPS_DIR_PATH/<server id>/)
BACKUPS_DIR_PATH = os.path.join(DATA_DIR_PATH, "backups")
# Per-server app preferences (automatic backup override), keyed by server id
SERVER_PREFS_PATH = os.path.join(DATA_DIR_PATH, "config", "server_prefs.json")
# History of the server stats (players, CPU, RAM) for the trend charts (SQLite)
STATS_DB_PATH = os.path.join(DATA_DIR_PATH, "stats.db")
# What happened to the servers, shown in the Dashboard (SQLite)
ACTIVITY_DB_PATH = os.path.join(DATA_DIR_PATH, "activity.db")

# MODS AND PLUGINS (contacted only when the user searches or checks for updates)
MODRINTH_API = "https://api.modrinth.com/v2"

# ACCESS FROM OUTSIDE (public address, reachability check, port opened on the router)
# Asked only when the user opens the dialog or clicks Check (see the README privacy policy)
PUBLIC_IP_API = "https://api.ipify.org"
REACHABILITY_API = "https://api.mcstatus.io/v2/status/java"
# Ports opened on the router and not confirmed closed yet (normally empty while nothing runs)
PORT_MAPPINGS_PATH = os.path.join(DATA_DIR_PATH, "config", "port_mappings.json")
PORT_CLOSE_TIMEOUT = 10  # seconds the app waits for the router when it quits
