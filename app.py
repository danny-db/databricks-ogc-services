"""Databricks OGC Services: WMS (rasters) and WFS (vector features) on Databricks Apps.

Any GIS client connects straight to the app; there is no local proxy. Clients
send ``Authorization: Bearer <Databricks OAuth token>`` (QGIS's built-in OAuth2
sign-in, the QGIS Databricks plugin, ArcGIS, GDAL, scripts). The Apps gateway
validates it and forwards the user's token, so every read runs as that user.

Layers are a curated list: rasters (Cloud Optimised GeoTIFFs in UC Volumes) and
feature layers (UC tables or SELECT queries). The list is kept in a UC Volume
file (``LAYERS_CONFIG_PATH``) so admin changes survive restarts and redeploys.
"""

import html
import io
import json
import os
import re
import threading
from dataclasses import asdict
from typing import Dict, Optional

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import wfs
import wms
from ows_common import public_base_url, user_email, user_token, workspace_host

APP_TITLE = "Databricks OGC Services"
BUNDLED_CONFIG = os.path.join(os.path.dirname(__file__), "layers.json")
LAYERS_CONFIG_PATH = os.environ.get("LAYERS_CONFIG_PATH", "").strip()   # e.g. /Volumes/cat/sch/vol/layers.json
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}

rasters: Dict[str, wms.LayerConfig] = {}
features: Dict[str, wfs.FeatureLayer] = {}
_config_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Curated layer list (UC Volume file, with the bundled layers.json as the seed)
# ---------------------------------------------------------------------------

def _parse_config(data) -> None:
    raw_rasters = data if isinstance(data, list) else data.get("rasters", [])   # v1 files were a plain list
    raw_features = [] if isinstance(data, list) else data.get("features", [])
    rasters.clear(); features.clear()
    for item in raw_rasters:
        layer = wms.LayerConfig(**item)
        rasters[layer.name] = layer
    for item in raw_features:
        layer = wfs.FeatureLayer(**item)
        features[layer.name] = layer


def _config_json() -> str:
    def clean(d):
        return {k: v for k, v in d.items() if v not in (None, [], "")}
    return json.dumps({"rasters": [clean(asdict(r)) for r in rasters.values()],
                       "features": [clean(asdict(f)) for f in features.values()]}, indent=2)


def _workspace_client():
    from databricks.sdk import WorkspaceClient
    return WorkspaceClient()        # the app's own service principal (set up by Databricks Apps)


def load_config() -> str:
    """Load the layer list from the UC Volume file, falling back to the bundled seed."""
    if LAYERS_CONFIG_PATH:
        try:
            raw = _workspace_client().files.download(LAYERS_CONFIG_PATH).contents.read()
            _parse_config(json.loads(raw))
            return f"volume:{LAYERS_CONFIG_PATH}"
        except Exception as exc:
            print(f"[config] could not read {LAYERS_CONFIG_PATH} ({exc}); using the bundled layers.json")
    with open(BUNDLED_CONFIG, encoding="utf-8") as handle:
        _parse_config(json.load(handle))
    return "bundled"


def save_config() -> str:
    body = _config_json()
    if LAYERS_CONFIG_PATH:
        _workspace_client().files.upload(LAYERS_CONFIG_PATH, io.BytesIO(body.encode("utf-8")), overwrite=True)
        return LAYERS_CONFIG_PATH
    with open(BUNDLED_CONFIG, "w", encoding="utf-8") as handle:   # local dev only: not persistent on Apps
        handle.write(body)
    return "layers.json"


CONFIG_SOURCE = load_config()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def require_admin(request: Request) -> str:
    token = user_token(request)
    if not ADMIN_EMAILS:
        raise HTTPException(status_code=403, detail="No admins are set for this app: redeploy it with "
                                                    "admin_emails (ADMIN_EMAILS) to manage layers.")
    if (user_email(request) or "").lower() not in ADMIN_EMAILS:
        raise HTTPException(status_code=403, detail="Only the app's admins can change layers.")
    return token


_SQL_START = re.compile(r"^\s*(\(\s*)*(select|with)\b", re.IGNORECASE)
_SQL_WRITE = re.compile(r"\b(insert|update|delete|merge|drop|create|alter|truncate|grant|revoke|copy|call|optimize|vacuum)\b",
                        re.IGNORECASE)
_SQL_SIDE_EFFECT = re.compile(r"\bhttp_request\s*\(", re.IGNORECASE)   # would fire as every viewer, on every pan
_SQL_REFUSED = "A SQL layer must be one read-only SELECT (or WITH ... SELECT)."


def _sql_code(sql_text: str):
    """The SQL with string literals and backtick names blanked and comments removed, so the checks
    see only code; plus, for each kept character, its index in sql_text. Raises ValueError on an
    unterminated string, name or comment."""
    out, pos, i, n = [], [], 0, len(sql_text)
    while i < n:
        ch, nxt = sql_text[i], sql_text[i + 1:i + 2]
        if ch in "'\"`":
            raw = (ch != "`" and i > 0 and sql_text[i - 1] in "rR"
                   and (i < 2 or not (sql_text[i - 2].isalnum() or sql_text[i - 2] == "_")))
            end = i + 1
            while end < n:
                if sql_text[end] == "\\" and ch != "`" and not raw:
                    end += 2
                elif sql_text[end] == ch and sql_text[end + 1:end + 2] == ch:   # '' or `` inside
                    end += 2
                elif sql_text[end] == ch:
                    break
                else:
                    end += 1
            if end >= n:
                raise ValueError("unterminated quote")
            out.append(" x "); pos += [i, i, i]
            i = end + 1
        elif ch == "-" and nxt == "-":
            end = sql_text.find("\n", i)
            i = n if end < 0 else end
        elif ch == "/" and nxt == "*":
            depth, i = 1, i + 2
            while i < n and depth:
                if sql_text.startswith("/*", i):
                    depth, i = depth + 1, i + 2
                elif sql_text.startswith("*/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
            if depth:
                raise ValueError("unterminated comment")
        else:
            out.append(ch); pos.append(i)
            i += 1
    return "".join(out), pos


def validate_select(sql_text: str) -> str:
    """A curated SQL layer must be a single read-only SELECT: it runs as every viewer.
    Returns the SQL exactly as entered (one trailing semicolon dropped)."""
    text = (sql_text or "").strip()
    try:
        code, pos = _sql_code(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=_SQL_REFUSED)
    stripped = code.rstrip()
    if stripped.endswith(";"):                # drop that semicolon only (not one inside a comment)
        cut = pos[len(stripped) - 1]
        text = (text[:cut] + text[cut + 1:]).strip()
        code = stripped[:-1]
    code = code.strip()
    if (not code or ";" in code or not _SQL_START.match(code) or _SQL_WRITE.search(code)
            or _SQL_SIDE_EFFECT.search(code)):
        raise HTTPException(status_code=400, detail=_SQL_REFUSED)
    return text


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(title=APP_TITLE)


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/wms")
@app.get("/api/wms")
def wms_endpoint(request: Request, token: str = Depends(user_token)) -> Response:
    return wms.handle(request, rasters, token)


@app.get("/wfs")
@app.get("/api/wfs")
def wfs_endpoint(request: Request, token: str = Depends(user_token)) -> Response:
    return wfs.handle(request, features, token)


@app.get("/api/whoami")
def whoami(request: Request, token: str = Depends(user_token)) -> Dict[str, Optional[str]]:
    """Who the app sees, and the scopes on the forwarded token (never the token itself)."""
    import base64
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        scopes = claims.get("scope")
    except Exception:
        scopes = None
    return {"user": user_email(request), "workspace": workspace_host(), "token_scopes": scopes}


@app.get("/api/layers")
def list_layers(_: str = Depends(user_token)) -> Response:
    return Response(_config_json(), media_type="application/json")


@app.get("/layer-extent/{layer_name}")
def layer_extent(layer_name: str, token: str = Depends(user_token)) -> Response:
    if layer_name in rasters:
        layer = wms.get_layer_metadata(rasters[layer_name], token)
        bbox = layer.bbox
        if layer.crs and layer.crs.upper() != "EPSG:4326":
            bbox = list(wms.transform_bounds(layer.crs, "EPSG:4326", *bbox, densify_pts=21))
        return Response(json.dumps({"layer": layer_name, "kind": "raster", "epsg4326_bounds": bbox}),
                        media_type="application/json")
    if layer_name in features:
        try:
            bounds = wfs.layer_bbox(features[layer_name], token)
        except Exception as exc:            # read as the caller: no grant means no extent
            denied = "PERMISSION" in str(exc).upper() or "403" in str(exc)
            raise HTTPException(status_code=403 if denied else 500,
                                detail="You can't read this layer" if denied else "Couldn't read the layer's extent")
        return Response(json.dumps({"layer": layer_name, "kind": "feature", "epsg4326_bounds": bounds}),
                        media_type="application/json")
    raise HTTPException(status_code=404, detail=f"Layer {layer_name} not found")


# ------------------------------------------------------------------ admin

@app.post("/admin/rasters")
def add_raster(request: Request, _: str = Depends(require_admin), name: str = Form(...), title: str = Form(...),
               path: str = Form(...), crs: str = Form(""), bands: str = Form("")) -> RedirectResponse:
    name = re.sub(r"[^A-Za-z0-9_]", "_", name.strip())
    if not path.strip().startswith("/Volumes/"):
        raise HTTPException(status_code=400, detail="Raster path must be a /Volumes/... file")
    with _config_lock:
        rasters[name] = wms.LayerConfig(name=name, title=title.strip(), path=path.strip(),
                                        crs=crs.strip() or None,
                                        bands=[int(b) for b in bands.split(",") if b.strip()] or None)
        where = save_config()
    return RedirectResponse(f"/admin?msg=Raster+{name}+saved+to+{where}", status_code=303)


@app.post("/admin/features")
def add_feature(request: Request, _: str = Depends(require_admin), name: str = Form(...), title: str = Form(...),
                geometry_column: str = Form(...), table: str = Form(""), sql: str = Form(""),
                id_column: str = Form(""), max_features: int = Form(wfs.DEFAULT_COUNT)) -> RedirectResponse:
    name = re.sub(r"[^A-Za-z0-9_]", "_", name.strip())
    table, sql = table.strip(), sql.strip()
    if bool(table) == bool(sql):
        raise HTTPException(status_code=400, detail="Give either a table (catalog.schema.table) or a SQL query")
    if table and not re.fullmatch(r"[^.\s`]+\.[^.\s`]+\.[^.\s`]+", table):
        raise HTTPException(status_code=400, detail="Table must be catalog.schema.table")
    with _config_lock:
        features[name] = wfs.FeatureLayer(name=name, title=title.strip(), geometry_column=geometry_column.strip(),
                                          table=table or None, sql=validate_select(sql) if sql else None,
                                          id_column=id_column.strip() or None, max_features=int(max_features))
        wfs.forget_layer(name)
        where = save_config()
    return RedirectResponse(f"/admin?msg=Feature+layer+{name}+saved+to+{where}", status_code=303)


@app.post("/admin/{kind}/{name}/delete")
def delete_layer(kind: str, name: str, _: str = Depends(require_admin)) -> RedirectResponse:
    registry = rasters if kind == "rasters" else features if kind == "features" else None
    if registry is None or name not in registry:
        raise HTTPException(status_code=404, detail="Layer not found")
    with _config_lock:
        del registry[name]
        save_config()
    return RedirectResponse(f"/admin?msg={name}+deleted", status_code=303)


# ------------------------------------------------------------------ pages

PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:980px;margin:32px auto;padding:0 20px;color:#1b3139;background:#f9f7f4}}
h1{{color:#ff3621;margin-bottom:4px}} h2{{border-bottom:2px solid #eee;padding-bottom:6px;margin-top:32px}}
code,pre{{background:#fff;border:1px solid #e6e1d9;border-radius:6px;padding:2px 6px;font-size:13px}}
pre{{padding:12px;overflow:auto}} table{{border-collapse:collapse;width:100%;background:#fff}}
td,th{{border:1px solid #e6e1d9;padding:6px 8px;text-align:left;font-size:14px;vertical-align:top}}
form.inline{{display:inline}} input,textarea{{width:100%;padding:6px;margin:3px 0 8px;font:inherit;box-sizing:border-box}}
button{{background:#ff3621;color:#fff;border:0;border-radius:6px;padding:7px 14px;cursor:pointer}}
button.del{{background:#888;padding:3px 8px}} .msg{{background:#e7f5ea;border:1px solid #9fd3a8;padding:8px;border-radius:6px}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:24px}} .muted{{color:#6b7b80;font-size:13px}}
</style></head><body>{body}</body></html>"""


def connect_section(request: Request) -> str:
    base = public_base_url(request)
    host = workspace_host()
    return f"""
<h2>Connect a GIS tool</h2>
<table>
<tr><th>Service</th><th>URL</th></tr>
<tr><td>WMS 1.3.0 (rasters)</td><td><code>{base}/wms</code></td></tr>
<tr><td>WFS 2.0 (vector features)</td><td><code>{base}/wfs</code></td></tr>
</table>
<p>Every request needs a Databricks sign-in. Clients send <code>Authorization: Bearer &lt;Databricks OAuth token&gt;</code>;
data is read as you, with your Unity Catalog permissions.</p>
<ul>
<li><b>QGIS</b>: use the <b>Databricks DBSQL Connector</b> plugin → <i>Add Databricks Map Service</i>, or set up QGIS's built-in
OAuth2 sign-in (Authorization Code with PKCE; authorise <code>https://{host}/oidc/v1/authorize</code>,
token <code>https://{host}/oidc/v1/token</code>, scope <code>all-apis offline_access</code>, redirect <code>http://localhost:8020/</code>,
and the client ID of an OAuth app connection your account admin registers for QGIS).</li>
<li><b>ArcGIS, GDAL and scripts</b>: see the connection guides in the project's <code>docs/</code> folder.</li>
</ul>"""


@app.get("/", response_class=HTMLResponse)
@app.get("/connect", response_class=HTMLResponse)
def home(request: Request, _: str = Depends(user_token)) -> HTMLResponse:
    rows = "".join(f"<tr><td>WMS</td><td><code>{html.escape(n)}</code></td><td>{html.escape(r.title)}</td></tr>" for n, r in rasters.items())
    rows += "".join(f"<tr><td>WFS</td><td><code>{wfs.PREFIX}:{html.escape(n)}</code></td><td>{html.escape(f.title)}</td></tr>" for n, f in features.items())
    body = f"""<h1>{APP_TITLE}</h1><p class="muted">Signed in as {html.escape(user_email(request) or 'unknown')}
· <a href="/admin">Manage layers</a></p>{connect_section(request)}
<h2>Layers</h2><table><tr><th>Service</th><th>Name</th><th>Title</th></tr>{rows or '<tr><td colspan=3>No layers yet</td></tr>'}</table>"""
    return HTMLResponse(PAGE.format(title=APP_TITLE, body=body))


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, msg: str = "", _: str = Depends(user_token)) -> HTMLResponse:
    can_edit = bool(ADMIN_EMAILS) and (user_email(request) or "").lower() in ADMIN_EMAILS

    def del_btn(kind, name):
        return (f'<form class="inline" method="post" action="/admin/{kind}/{html.escape(name)}/delete">'
                f'<button class="del">Delete</button></form>') if can_edit else ""
    r_rows = "".join(f"<tr><td><code>{html.escape(n)}</code></td><td>{html.escape(r.title)}</td><td><code>{html.escape(r.path)}</code></td>"
                     f"<td>{del_btn('rasters', n)}</td></tr>" for n, r in rasters.items())
    f_rows = "".join(f"<tr><td><code>{html.escape(n)}</code></td><td>{html.escape(f.title)}</td>"
                     f"<td><code>{html.escape(f.table or (f.sql or '')[:120])}</code></td><td>{html.escape(f.geometry_column)}</td>"
                     f"<td>{del_btn('features', n)}</td></tr>" for n, f in features.items())
    forms = """
<div class="grid"><form method="post" action="/admin/rasters"><h3>Add a raster (WMS)</h3>
Name<input name="name" required> Title<input name="title" required>
Volume path<input name="path" placeholder="/Volumes/catalog/schema/volume/file.tif" required>
CRS (optional)<input name="crs" placeholder="auto-detect"> Bands (optional)<input name="bands" placeholder="1,2,3">
<button>Save raster</button></form>
<form method="post" action="/admin/features"><h3>Add a feature layer (WFS)</h3>
Name<input name="name" required> Title<input name="title" required>
Table<input name="table" placeholder="catalog.schema.table">
or SQL (one read-only SELECT)<textarea name="sql" rows="4" placeholder="SELECT id, name, ST_POINT(lon, lat, 4326) AS geom FROM ..."></textarea>
Geometry column<input name="geometry_column" required placeholder="geom"> ID column (optional, enables paging)<input name="id_column">
Max features per request<input name="max_features" type="number" value="10000">
<button>Save feature layer</button></form></div>""" if can_edit else '<p class="muted">You can view layers; only admins can change them.</p>'
    body = f"""<h1>Manage layers</h1><p class="muted"><a href="/">← Connect</a> · stored in <code>{html.escape(CONFIG_SOURCE if not LAYERS_CONFIG_PATH else LAYERS_CONFIG_PATH)}</code></p>
{f'<p class="msg">{html.escape(msg)}</p>' if msg else ''}
<h2>Rasters (WMS)</h2><table><tr><th>Name</th><th>Title</th><th>Path</th><th></th></tr>{r_rows or '<tr><td colspan=4>None</td></tr>'}</table>
<h2>Feature layers (WFS)</h2><table><tr><th>Name</th><th>Title</th><th>Source</th><th>Geometry</th><th></th></tr>{f_rows or '<tr><td colspan=5>None</td></tr>'}</table>
{forms}"""
    return HTMLResponse(PAGE.format(title="Manage layers", body=body))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("DATABRICKS_APP_PORT", 8000)))  # nosec B104 - Databricks Apps routes traffic to the container; required
