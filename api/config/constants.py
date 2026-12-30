import logging
import os
import secrets
from dotenv import load_dotenv


load_dotenv()


def load_jwt_secret():
    ''' Get the JWT secret, or a random one valid until the process restarts '''
    secret = os.getenv("JWT_SECRET")
    if secret:
        return secret
    logging.getLogger("uvicorn.error").warning(
        "JWT_SECRET no está configurado: las sesiones se cerrarán al reiniciar la API."
    )
    return secrets.token_urlsafe(48)


# API
API_PREFIX = "/api"
CORS_ORIGINS = [
    origin.strip().rstrip("/")
    for origin in (
        os.getenv("CORS_ORIGINS")
        or "http://localhost:3000,http://127.0.0.1:3000,https://crane-beige.vercel.app"
    ).split(",")
]

# Secret key for JWT authentication
JWT_SECRET = load_jwt_secret()
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM") or "HS256"
JWT_EXPIRATION_TIME_MINUTES = int(
    os.getenv("JWT_EXPIRATION_TIME_MINUTES") or 480)

# Initial administrator, created on startup if it does not exist
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")

# Sqlite database file path
SQLITE_FILE = "sqlite:///./sql_app.db"

# Prometheus and Alert Manager constants
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://127.0.0.1:9090").rstrip("/")
PROMETHEUS_QUERY_TIMEOUT_SECONDS = float(
    os.getenv("PROMETHEUS_QUERY_TIMEOUT_SECONDS") or 10
)
PROMETHEUS_SCRAPE_INTERVAL = "5s"
PROMETHEUS_APP_SCRAPES_FILE = "api/files/monitoring/prometheus/scrape/apps.yml"
PROMETHEUS_NETWORK_NAME = "crane-prometheus-net"
PROMETHEUS_NETWORK_DRIVER = "bridge"
MONITORING_SERVICE_NAME = "monitoring"
TARGET_PORT = "8080"

# OPA constants
OPA_RBAC_CONFIG_NAME = "rbac"
OPA_RBAC_CONFIG_FILE = "api/files/rules/policy/rbac.rego"
OPA_APPLIED_RBAC_FILE = "api/files/rules/applied/rbac.rego"
OPA_ALERT_RULES_CONFIG_NAME = "alert_rules"
OPA_ALERT_RULES_CONFIG_FILE = "api/files/rules/policy/alert.json"
OPA_SERVER_URL = os.getenv("OPA_SERVER_URL", "http://127.0.0.1:8181").rstrip("/")
OPA_RBAC_PACKAGE = "rbac.authz"
OPA_RBAC_RULE_NAME = "allow"
RULES_SERVICE_NAME = "rules"


# Docker compose constants
TEMP_FILES_PATH = "api/files/temp"
MONITORING_FILES_PATH = "api/files/monitoring"
RULES_FILES_PATH = "api/files/rules"
REMOVE_TEMP_FILES = False

# ANTES DE PUSHEAR METER COMO VARIABLES DE ENTORNO
GOOGLE_CLIENT_ID=os.getenv("GOOGLE_CLIENT_ID")
