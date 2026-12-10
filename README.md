# Databricks OGC Services (WMS + WFS on Databricks Apps)

Serve Unity Catalog data to any GIS tool as standard OGC services, straight from a Databricks App:

- **WMS 1.3.0** for rasters: Cloud Optimised GeoTIFFs in Unity Catalog Volumes, reprojected on the fly
- **WFS 2.0** for vector features: Unity Catalog tables, or SELECT queries, read through a SQL warehouse

Every request is read **as the signed-in user**, so their Unity Catalog grants, row filters and column masks apply. There's no proxy to run and no token to copy: GIS clients sign in to Databricks and send their own OAuth token.

```
┌────────────────────┐   HTTPS + Authorization: Bearer <OAuth token>   ┌──────────────────────┐   as the user   ┌──────────────────────┐
│ QGIS · ArcGIS Pro  │ ──────────────────────────────────────────────▶ │ Databricks App       │ ──────────────▶ │ UC Volumes (rasters) │
│ GDAL · Python · web│                                                 │ (WMS + WFS, FastAPI) │                 │ SQL warehouse (UC    │
└────────────────────┘                                                 └──────────────────────┘                 │ tables)              │
                                                                                                                 └──────────────────────┘
```

> **New here?** [Getting started](docs/getting-started.md) takes you from nothing to these layers on a QGIS map in about 20 minutes, step by step. The full user guide is also at **[danny-db.github.io/databricks-ogc-services](https://danny-db.github.io/databricks-ogc-services/)**.

[![Setup video: Databricks OGC Services, step by step (3 min 46 s)](docs/setup-video-thumbnail.jpg)](https://youtu.be/K_V765OfF88)

The same steps on video: deploy the app, publish a layer, and add it to QGIS with the [Databricks DBSQL Connector](https://github.com/danny-db/qgis-databricks-connector) plugin ([plugin walkthrough](https://youtu.be/nWkSOAIpE7o)).

## Connect a GIS tool

| Tool | How | Guide |
|---|---|---|
| **QGIS** (recommended) | Databricks DBSQL Connector plugin → **Add Databricks Map Service...**: pick the app, tick layers. Sign-in renews itself | [docs/connect-qgis.md](docs/connect-qgis.md) |
| QGIS without the plugin | Built-in OAuth2 sign-in (Authorization Code with PKCE, using an OAuth app an account admin registers once) + a WMS/WFS connection | [docs/connect-qgis.md](docs/connect-qgis.md#manual-setup-without-the-plugin) |
| **ArcGIS Pro** | OAuth 2.0 authentication connection + OGC WMS/WFS connection | [docs/connect-arcgis.md](docs/connect-arcgis.md) |
| ArcGIS Online / Portal | Not directly (they can't send OAuth tokens to OGC services). Options in the guide | [docs/connect-arcgis.md](docs/connect-arcgis.md#arcgis-online-and-arcgis-enterprise-portal) |
| **GDAL/OGR, Python, web maps** | Send `Authorization: Bearer <token>` | [docs/connect-other-tools.md](docs/connect-other-tools.md) |

Open the app in a browser to see its exact WMS/WFS URLs, the layers you can see, and who you're signed in as.

## Endpoints

| Endpoint | What |
|---|---|
| `/wms` (`/api/wms`) | WMS 1.3.0: GetCapabilities, GetMap (PNG, JPEG; EPSG:4326, EPSG:3857, CRS:84, native CRS) |
| `/wfs` (`/api/wfs`) | WFS 2.0: GetCapabilities, DescribeFeatureType, GetFeature (BBOX or FES BBOX filter, COUNT, STARTINDEX, RESULTTYPE=hits; GML 3.2 or GeoJSON). GetFeatureById (RESOURCEID) and stored queries are refused |
| `/` and `/connect` | Connection details and layer list |
| `/admin` | Manage the curated layer list (admins) |
| `/api/whoami`, `/api/layers` | Signed-in user and scopes; layer list as JSON |
| `/layer-extent/{name}` | A layer's extent in EPSG:4326 |

Without a token, `/api/...` paths return **401**; other paths redirect to the Databricks sign-in page (what browsers expect).

## Install in your workspace (Databricks Asset Bundle)

The short version is below. For every step with what you should see after it, follow [Getting started](docs/getting-started.md).

You need a recent [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install) (tested with v1.19), a SQL warehouse (serverless recommended), and an existing catalog and schema where you can create a Volume.

```bash
git clone https://github.com/danny-db/databricks-ogc-services.git
cd databricks-ogc-services
databricks auth login --host https://<workspace-host>

# 1. Deploy: creates the config Volume and the app, with everything wired up
databricks bundle deploy -t prod \
  --var warehouse_id=<warehouse-id> \
  --var catalog=<catalog> --var schema=<schema> \
  --var admin_emails=you@example.com

# 2. Start it
databricks bundle run ogc_services -t prod \
  --var warehouse_id=<warehouse-id> --var catalog=<catalog> --var schema=<schema> --var admin_emails=you@example.com
```

The second command prints the app's URL. Open it, sign in, and go to **Manage layers** to publish your first raster (a COG in a Volume) or feature layer (a table or SELECT query).

| Variable | What | Default |
|---|---|---|
| `warehouse_id` | SQL warehouse for WFS queries (*SQL Warehouses → your warehouse → Connection details*, the last part of the HTTP path) | required |
| `catalog`, `schema` | Where the bundle creates the `ogc_services_config` Volume (both must exist) | required |
| `app_name` | App name (lowercase, numbers, hyphens; max 30 characters) | `ogc-services` |
| `admin_emails` | Who can change layers (comma separated). Set at least one: with none, layers can't be changed in the app | empty |

**What the bundle sets up** (see `databricks.yml`):

- a Volume `<catalog>.<schema>.ogc_services_config` that holds the curated layer list, so changes survive restarts and redeploys
- the app, with **user authorisation** scopes `sql` and `files.files`: every request runs with the signed-in user's own permissions
- app resources: the SQL warehouse (*Can use*) and read/write on the config Volume for the app's service principal

Tip: put the variables in `databricks.yml` under `targets.prod.variables` (or a `.databricks/bundle/prod/variable-overrides.json`) so you don't have to repeat them. Use `-t dev` to try it out first; `databricks bundle destroy -t dev` removes it again.

### Give users access

- **Can use** on the app (*Compute → Apps → your app → Permissions*)
- **Can use** on the SQL warehouse
- The usual Unity Catalog grants on the tables they should see (`USE CATALOG`, `USE SCHEMA`, `SELECT`) and `READ VOLUME` on Volumes holding rasters

Users only ever see data they can already read.

### Updating

Pull the latest code and run `databricks bundle deploy` and `databricks bundle run ogc_services` again (with the same variables). If you change the app's user authorisation scopes, **stop and start the app** afterwards (`databricks apps stop <name>` then `databricks apps start <name>`): a scope change reaches users' tokens only after a restart.

### Let QGIS users sign in without the plugin (optional)

The QGIS plugin signs users in by itself. QGIS's own OAuth2 sign-in (for users without the plugin, see [docs/connect-qgis.md](docs/connect-qgis.md#manual-setup-without-the-plugin)) needs an OAuth app connection that an **account admin** registers once: account console → **Settings → App connections → Add connection**, redirect URL `http://localhost:8020/` (with the slash), scope **All APIs**, no client secret. Share its client ID with your users. ArcGIS Pro needs a similar app connection with its own redirect URL ([docs/connect-arcgis.md](docs/connect-arcgis.md)).

### Without a bundle (manual)

1. `databricks apps create <name>`, then in the app's settings: **User authorisation** scopes `sql` and `files.files`, a **SQL warehouse** resource with key `sql-warehouse` (*Can use*), and a **Volume** resource for the layer list (read and write).
2. Edit `app.yaml`: set `LAYERS_CONFIG_PATH` to a file in that Volume and `ADMIN_EMAILS`.
3. `databricks sync . /Workspace/Users/<you>/<name>` and `databricks apps deploy <name> --source-code-path /Workspace/Users/<you>/<name>`.
4. Stop and start the app so the scopes take effect.

## Layers

Layers are a curated list, managed at `/admin` and stored in the `LAYERS_CONFIG_PATH` file. A fresh install starts empty; `examples/layers.fevm-demo.json` shows a full example:

```json
{
  "rasters": [
    {"name": "landcover_2024", "title": "Land cover 2024", "path": "/Volumes/cat/sch/vol/landcover.tif"}
  ],
  "features": [
    {"name": "parcels", "title": "Parcels", "table": "cat.sch.parcels", "geometry_column": "geom", "id_column": "parcel_id"},
    {"name": "fatal_crashes", "title": "Fatal crashes", "geometry_column": "geom", "id_column": "ACCIDENT_NO",
     "sql": "SELECT ACCIDENT_NO, SEVERITY, ST_POINT(LONGITUDE, LATITUDE, 4326) AS geom FROM cat.sch.crashes WHERE FATALITY > 0"}
  ]
}
```

- **Rasters:** a COG with overviews (`gdaladdo` or `gdal_translate -of COG`) keeps zoomed-out maps fast. CRS and extent are read from the file.
- **Feature layers:** a table, or **one read-only SELECT** (anything else is refused, because it runs as every viewer). Geometry is a `GEOMETRY`/`GEOGRAPHY` column in EPSG:4326. `id_column` gives stable feature IDs and enables paging. `max_features` caps a request (default 10,000).

## Tests

```bash
pip install -r requirements.txt pytest
pytest tests/test_offline.py                        # parsing, GML, SQL guard (no network)
APP_URL=https://<app-url> pytest tests/test_live.py  # the deployed app, incl. GDAL clients
```

## Release notes

| Release | What |
|---|---|
| **2.0** | WFS 2.0 for Unity Catalog tables; no proxy: clients send their own Databricks OAuth token; layer list kept in a Volume; correct public URLs in capabilities; overview selection fixed for rasters in projected CRSs; JPEG with `TRANSPARENT=TRUE` fixed |
| 1.0 | WMS for COGs in Volumes, through a local proxy that injected a copied OAuth token |

## License

MIT License
