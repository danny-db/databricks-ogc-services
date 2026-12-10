"""Shared pieces for the WMS and WFS endpoints: who is calling, and where we live.

Databricks Apps authenticates every request at its gateway. Browsers sign in
interactively; GIS clients (QGIS, ArcGIS, GDAL, scripts) send
``Authorization: Bearer <Databricks OAuth token>``. Either way the gateway
forwards the caller's own token to the app as ``x-forwarded-access-token``, so
the app reads Unity Catalog data *as that user*: their grants, row filters and
column masks apply. The app never sees or stores long-lived credentials.
"""

import os
from typing import Optional

from fastapi import HTTPException, Request


def user_token(request: Request) -> str:
    """The signed-in user's Databricks token, forwarded by the Apps gateway."""
    token = request.headers.get("x-forwarded-access-token", "")
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Sign in to Databricks: send 'Authorization: Bearer <Databricks OAuth token>'.",
        )
    return token


def user_email(request: Request) -> Optional[str]:
    return request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-preferred-username")


def public_base_url(request: Request) -> str:
    """The app's public https URL, as the caller sees it (not the internal localhost:8000)."""
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    if host and not host.startswith(("localhost", "127.0.0.1", "0.0.0.0")):  # nosec B104 - compares a hostname, binds nothing
        return f"https://{host}"
    app_url = os.environ.get("DATABRICKS_APP_URL", "").rstrip("/")
    if app_url:
        return app_url
    return str(request.base_url).rstrip("/")


def workspace_host() -> str:
    host = os.environ.get("DATABRICKS_HOST", "").strip()
    host = host[len("https://"):] if host.startswith("https://") else host
    return host.rstrip("/")


def warehouse_http_path() -> Optional[str]:
    """HTTP path of the SQL warehouse attached to the app (resource key ``sql-warehouse``)."""
    path = os.environ.get("DATABRICKS_WAREHOUSE_HTTP_PATH", "").strip()
    if path:
        return path
    wid = os.environ.get("DATABRICKS_WAREHOUSE_ID", "").strip()
    return f"/sql/1.0/warehouses/{wid}" if wid else None
