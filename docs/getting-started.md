# Getting started: from zero to Databricks layers in QGIS

This guide takes you from nothing to Unity Catalog data on a QGIS map, served as standard WMS and WFS by a Databricks App. Follow the steps in order. Each one ends with **You should see**, so you know it worked before you move on.

Prefer to watch first? Here's the [setup video](https://youtu.be/K_V765OfF88) (4 min).

**Time:** about 20 minutes. **You'll end up with:** an app in your workspace that serves your layers, and those layers on a map in QGIS, read with your own Databricks permissions.

```
QGIS / ArcGIS / GDAL  ──(your Databricks sign-in)──▶  Databricks App (WMS + WFS)  ──(as you)──▶  Unity Catalog tables and Volumes
```

---

## Before you start

| You need | Why | How to check |
|---|---|---|
| A Databricks workspace where you can create apps | The services run as a Databricks App | **Compute → Apps** opens and shows **Create app** |
| A **SQL warehouse** you can use (serverless recommended) | WFS reads tables through it | **SQL Warehouses** lists one you have **Can use** on |
| A **catalog and schema** where you can create a Volume | The app keeps its layer list in a Volume there | `CREATE VOLUME` works in that schema, or ask your admin |
| Data to publish | Something to put on the map | A table with a `GEOMETRY` column in EPSG:4326, or a Cloud Optimised GeoTIFF (COG) in a Volume |
| The **Databricks CLI**, v1.19 or newer | Deploys the app | `databricks --version` |
| **git** | Gets the code | `git --version` |
| **QGIS** 3.30 or newer (QGIS 4 works too) and the **Databricks DBSQL Connector** plugin **v1.9.0** or newer | To see the result | Help → About; **Plugins → Manage and Install Plugins → Installed** |

> No data yet? Any table with longitude and latitude columns works: you can turn them into points in step 6 with `ST_POINT(lon, lat, 4326)`.

---

## Step 1. Get the code

```bash
git clone https://github.com/danny-db/databricks-ogc-services.git
cd databricks-ogc-services
```

**You should see** `app.py`, `wms.py`, `wfs.py` and `databricks.yml` in the folder.

## Step 2. Sign the CLI in to your workspace

```bash
databricks auth login --host https://<your-workspace-host> --profile ogc
databricks current-user me --profile ogc
```

A browser window opens for the sign-in. Use the workspace address from your browser, for example `https://adb-1234567890123456.7.azuredatabricks.net` or `https://my-company.cloud.databricks.com`.

**You should see** your user details, with `"active": true`.

## Step 3. Collect three values

Write these down; the next steps use them.

| Value | Where to find it | Example |
|---|---|---|
| **Warehouse ID** | **SQL Warehouses** → your warehouse → **Connection details**: the last part of the HTTP path (`/sql/1.0/warehouses/<this part>`) | `4c97f6c0eff73127` |
| **Catalog** and **schema** for the app's settings | Any catalog and schema where you can create a Volume | `main` and `gis` |
| **Admin emails** | Who may add and remove layers (comma separated). Include yourself: with none, nobody can change layers in the app | `you@example.com` |

## Step 4. Deploy the app

```bash
databricks bundle deploy -t prod --profile ogc \
  --var warehouse_id=<warehouse-id> \
  --var catalog=<catalog> --var schema=<schema> \
  --var admin_emails=<you@example.com>
```

This creates two things: the app `ogc-services`, and a Volume `<catalog>.<schema>.ogc_services_config` that holds the list of layers you publish. It also gives the app what it needs: the SQL warehouse, read and write on that Volume, and the user scopes `sql` and `files.files`, so every request runs with the signed-in user's own permissions.

**You should see** `Created volumes.ogc_services_config`, `Created apps.ogc_services` and `Resources: 2 created` (on later deploys it says `changed` instead).

> Want a different app name, or two copies? Add `--var app_name=<name>` (lowercase letters, numbers and hyphens, at most 30 characters) to this step and step 5.

## Step 5. Start the app

Repeat the same variables:

```bash
databricks bundle run ogc_services -t prod --profile ogc \
  --var warehouse_id=<warehouse-id> \
  --var catalog=<catalog> --var schema=<schema> \
  --var admin_emails=<you@example.com>
```

The first start takes two to three minutes while the app installs its Python packages.

**You should see** `✓ App started successfully`, then `You can access the app at https://ogc-services-1234567890123456.aws.databricksapps.com`. Copy that URL.

## Step 6. Publish your first layers

1. Open the app's URL in your browser and sign in if asked.
   **You should see** the home page: *Signed in as* your email, the WMS and WFS addresses, and an empty layer list.
2. Click **Manage layers** (or add `/admin` to the URL).
3. **A feature layer (WFS)**, from a table or a query:

   | Field | What to enter | Example |
   |---|---|---|
   | Name | Short ID, used in URLs: letters, numbers, underscores (other characters become `_`) | `parcels` |
   | Title | What people see in QGIS | `Parcels` |
   | Table | `catalog.schema.table` | `main.gis.parcels` |
   | *or* SQL | One read-only `SELECT` (leave Table empty) | `SELECT id, name, ST_POINT(lon, lat, 4326) AS geom FROM main.gis.sites` |
   | Geometry column | The column with the geometry, in EPSG:4326 | `geom` |
   | ID column | A unique column. Optional, but it gives stable feature IDs and lets QGIS page through big layers | `id` |
   | Max features per request | Upper limit per request | `10000` |

   Click **Save feature layer**.
4. **A raster layer (WMS)**, from a COG in a Volume:

   | Field | What to enter | Example |
   |---|---|---|
   | Name, Title | As above | `landcover` / `Land cover 2024` |
   | Volume path | The file's full path | `/Volumes/main/gis/rasters/landcover.tif` |
   | CRS, Bands | Leave empty: they're read from the file | |

   Click **Save raster**. A COG with overviews keeps zoomed-out maps fast. To make one: `gdal_translate -of COG input.tif output.tif`.

**You should see** *Feature layer parcels saved to ...* (or *Raster ... saved*) at the top of the page, and each layer in the list here and on the home page. The list is saved in the Volume, so it survives restarts and redeploys.

> **Refused SQL?** The app accepts exactly one read-only `SELECT` (a `WITH ... SELECT` is fine), because it runs as every viewer. Anything else, such as two statements or a `DROP`, gets *must be one read-only SELECT*.

## Step 7. Let other people in

For each person or group, in the workspace:

1. **The app:** **Compute → Apps → ogc-services → Permissions** → add them with **Can use**.
2. **The SQL warehouse:** **SQL Warehouses → your warehouse → Permissions** → **Can use**.
3. **The data:** the usual Unity Catalog grants, `USE CATALOG` and `USE SCHEMA`, plus `SELECT` on the tables and `READ VOLUME` on Volumes that hold rasters.

People only ever see data they can already read: the app reads as them, so their row filters and column masks apply too.

**You should see** them open the app's URL and see *Signed in as* their own email.

## Step 8. Add the layers in QGIS (with the plugin)

1. In QGIS, **Plugins → Manage and Install Plugins**, search for **Databricks DBSQL Connector** and install it. You need **v1.9.0** or newer: until it's listed there, download the zip from the plugin's [GitHub releases](https://github.com/danny-db/qgis-databricks-connector/releases) and use **Install from ZIP**.
2. **Plugins → Databricks DBSQL Connector → Connect to Databricks SQL**. Fill in **Connection Name** (anything), **Server Hostname** (your workspace host, without `https://`) and **HTTP Path** (the warehouse's, from step 3), set **Auth Method** to **OAuth (browser login / SSO)**, click **Sign in**, then **Save Connection**.
3. **Plugins → Databricks DBSQL Connector → Add Databricks Map Service...**
4. **Connection:** pick the one you just saved. **Map service app:** pick `ogc-services`. Click **Connect**.
   The first time, QGIS asks you to set its **master password**. It keeps your sign-in encrypted in the QGIS authentication database.
5. Tick the layers you want and click **Add to Map**.

**You should see** your layers on the map. They're read live from Unity Catalog. Feature layers load what's in view as you pan and zoom.

The plugin also creates normal QGIS **WMS/WMTS** and **WFS / OGC API - Features** connections for the app, so you can add more layers later from the **Browser** panel. The sign-in renews itself while QGIS is open, and saved projects keep only a reference to it, never the token.

> **Personal access token connection?** Databricks Apps accept OAuth sign-ins only. Pick or create a connection that uses **OAuth (browser login / SSO)**.

**Other tools:**

| Tool | Guide |
|---|---|
| QGIS without the plugin (built-in OAuth2) | [connect-qgis.md](connect-qgis.md#manual-setup-without-the-plugin) (an account admin registers an OAuth app once) |
| ArcGIS Pro | [connect-arcgis.md](connect-arcgis.md) |
| GDAL/OGR, Python, web maps | [connect-other-tools.md](connect-other-tools.md) |

## Step 9. Check it from the command line (optional)

```bash
export GDAL_HTTP_HEADERS="Authorization: Bearer $(databricks auth token --profile ogc | jq -r .access_token)"
ogrinfo -ro -so "WFS:<app-url>/wfs" dbx:<your-feature-layer-name>
```

**You should see** `Feature Count:` followed by the number of rows you can read.

---

## If something doesn't work

| What you see | Why | What to do |
|---|---|---|
| *Databricks Apps need an OAuth sign-in* in QGIS | The connection uses a personal access token | Use an **OAuth (browser login / SSO)** connection and click **Sign in** |
| The app isn't in the **Map service app** list | It isn't running, or you don't have **Can use** on it | Run step 5 again, or ask for **Can use** (step 7) |
| **401** from `/api/wfs` or `/api/wms` (or a sign-in page from `/wfs` and `/wms`) | No sign-in was sent | Sign in again in the plugin's connection; with GDAL, refresh the token |
| *You can view layers; only admins can change them*, *Only the app's admins can change layers*, or *No admins are set* | Your email isn't in `admin_emails` | Redeploy with your email in `admin_emails` (steps 4 and 5) |
| A feature layer is empty | You can't read the table, or the geometry isn't EPSG:4326 | Check `SELECT` on the table and the geometry column's SRID |
| A layer shows up in the wrong place after an update | QGIS cached the old capabilities | **Settings → Options → Network → Cache Settings → Content** → clear, then add the layer again |
| Users get permission errors after you changed the app's scopes | Scope changes reach users' tokens only after a restart | `databricks apps stop ogc-services --profile ogc`, then `databricks apps start ogc-services --profile ogc` |
| QGIS's own OAuth2 sign-in says *redirect_uri ... not registered* | QGIS adds a `/` after the port | An account admin registers an OAuth app with redirect `http://localhost:8020/` ([connect-qgis.md](connect-qgis.md#manual-setup-without-the-plugin)) |

## Update or remove

- **Update:** `git pull`, then steps 4 and 5 again with the same variables. Your layers stay.
- **Remove:** `databricks bundle destroy -t prod --profile ogc --var warehouse_id=<warehouse-id> --var catalog=<catalog> --var schema=<schema>`. This deletes the app **and the Volume with your layer list**; your tables and rasters are not touched.
