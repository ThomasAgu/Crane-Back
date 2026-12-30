''' The key that Alertmanager shows to the API. Without it, any app could invent alerts about the others. '''
import logging
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import requests
from fastapi import Header, HTTPException

from api.config.constants import ALERTMANAGER_API_URL, ALERTMANAGER_KEY_FILE

logger = logging.getLogger("api-log")


def ensure_key():
    ''' Create the key the first time. Alertmanager reads it from the same folder in every request '''
    path = Path(ALERTMANAGER_KEY_FILE)
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(32), encoding="utf-8")


def reload_alertmanager():
    ''' Make Alertmanager read its configuration, which can be older than this version of the API '''
    server = urlsplit(ALERTMANAGER_API_URL)
    try:
        requests.post(f"{server.scheme}://{server.netloc}/-/reload", timeout=5).raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Could not reload Alertmanager: %s", exc)


def verify_alertmanager(authorization: str = Header("")):
    path = Path(ALERTMANAGER_KEY_FILE)
    key = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if not key or not secrets.compare_digest(authorization.encode(), f"Bearer {key}".encode()):
        raise HTTPException(status_code=401, detail="Invalid Alertmanager key")
