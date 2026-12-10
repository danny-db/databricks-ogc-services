# Connect GDAL/OGR, Python and web maps

Anything that can send an HTTP header can use the services. Get a Databricks OAuth token, and send it as `Authorization: Bearer <token>`.

## Get a token

```bash
databricks auth login --host https://<workspace-host>                  # once (opens the browser)
databricks auth token --profile <profile> | jq -r .access_token        # ~1 hour; the CLI refreshes it
```

For unattended jobs, use a **service principal** (OAuth machine-to-machine) with *Can use* on the app: the app then reads data with the service principal's permissions. Personal access tokens are **not** accepted by Databricks Apps.

## GDAL / OGR

GDAL sends extra headers from `GDAL_HTTP_HEADERS`:

```bash
export GDAL_HTTP_HEADERS="Authorization: Bearer $(databricks auth token --profile <profile> | jq -r .access_token)"

# WFS: list layers, inspect one, export to GeoPackage
ogrinfo -ro "WFS:https://<app-url>/wfs"
ogrinfo -ro -so "WFS:https://<app-url>/wfs" dbx:<layer>
ogr2ogr -f GPKG layer.gpkg "WFS:https://<app-url>/wfs" dbx:<layer>

# WMS: render a GeoTIFF of an area
gdal_translate -outsize 1024 0 \
  "WMS:https://<app-url>/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=<layer>&CRS=EPSG:4326&BBOX=-44,112,-10,154&FORMAT=image/png" \
  map.tif
```

Tools built on GDAL (FME, R `sf`, GeoPandas via `pyogrio`) can use the same setting.

## Python

```python
import json, subprocess, requests
import geopandas as gpd

app = "https://<app-url>"
token = json.loads(subprocess.check_output(["databricks", "auth", "token", "--profile", "<profile>"]))["access_token"]
r = requests.get(f"{app}/wfs", headers={"Authorization": f"Bearer {token}"}, params={
    "SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature", "TYPENAMES": "dbx:<layer>",
    "OUTPUTFORMAT": "application/json", "BBOX": "-37.9,144.9,-37.7,145.1,urn:ogc:def:crs:EPSG::4326"})
r.raise_for_status()
gdf = gpd.GeoDataFrame.from_features(r.json()["features"], crs="EPSG:4326")
```

With the Databricks SDK, `WorkspaceClient().config.authenticate()` returns the same header.

## Web maps

A browser page must add the header itself, so it needs a token from your own sign-in flow (OAuth with PKCE against `https://<workspace-host>/oidc/v1/authorize`). The simplest route is to host the web map **as part of a Databricks App**: the page and the services then share the user's Databricks session.

## Request reference

| Request | Example |
|---|---|
| WFS layers | `/wfs?SERVICE=WFS&REQUEST=GetCapabilities` |
| Feature schema | `/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=DescribeFeatureType&TYPENAMES=dbx:<layer>` |
| Features as GeoJSON | `/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:<layer>&OUTPUTFORMAT=application/json` |
| In an area | add `&BBOX=<minlat>,<minlon>,<maxlat>,<maxlon>,urn:ogc:def:crs:EPSG::4326` (or `<minlon>,<minlat>,<maxlon>,<maxlat>,EPSG:4326`) |
| Count only | add `&RESULTTYPE=hits` |
| Paging | `&COUNT=1000&STARTINDEX=2000` (layers with an `id_column`) |
| WMS layers | `/wms?SERVICE=WMS&REQUEST=GetCapabilities` |
| Map image | `/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=<layer>&STYLES=&CRS=EPSG:3857&BBOX=<minx>,<miny>,<maxx>,<maxy>&WIDTH=512&HEIGHT=512&FORMAT=image/png&TRANSPARENT=TRUE` |

WMS 1.3.0 with `CRS=EPSG:4326` uses latitude-first BBOX order (`minlat,minlon,maxlat,maxlon`); `CRS:84` uses longitude-first.
