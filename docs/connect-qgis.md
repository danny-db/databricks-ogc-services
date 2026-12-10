# Connect QGIS

Two ways in. The plugin is the easiest and needs no setup by an admin; the manual setup works on any QGIS 3.x or 4.x without plugins, once an account admin has registered an OAuth app for QGIS.

You need: **Can use** on the app, a Databricks sign-in with access to the data, and the app's URL (open the app in a browser; the home page shows it).

## With the Databricks DBSQL Connector plugin (recommended)

1. Install the **Databricks DBSQL Connector** plugin (Plugins → Manage and Install Plugins) and save a connection to your workspace with **Auth Method: OAuth (browser login / SSO)**. Click **Sign in** once.
2. **Plugins → Databricks DBSQL Connector → Add Databricks Map Service...**
3. Pick your connection and the map service app, then **Connect**. The first time, QGIS asks for its master password: it keeps the sign-in encrypted in the QGIS authentication database.
4. Tick the layers you want and click **Add to Map**.

The plugin also creates normal QGIS **WMS/WMTS** and **WFS / OGC API Features** connections with the app's name, so you can add more layers later from the **Browser** panel or the Data Source Manager. The sign-in renews itself while QGIS is open, and projects you save store only a reference to it, never the token.

> Databricks Apps accept OAuth sign-ins only, so use an OAuth connection (a personal access token connection gets a message saying so).

## Manual setup (without the plugin)

### 1. Register an OAuth app for QGIS in Databricks (account admin, once per account)

QGIS's built-in OAuth2 sign-in always sends its redirect address with a slash after the port (`http://localhost:8020/`; the `/` in front of the *Optional* path box is fixed). The built-in `databricks-cli` client is registered without that slash, so Databricks rejects it with *redirect_uri ... not registered*. QGIS therefore needs its own OAuth app, which a **Databricks account admin** creates once; every workspace and user in the account can then use it.

**In the account console** (`https://accounts.cloud.databricks.com`, or your cloud's equivalent):

1. Sign in as an account admin and click **Settings** in the sidebar.
2. Open the **App connections** tab and click **Add connection**.
3. Fill in the form:

   | Field | Value |
   |---|---|
   | Name | `QGIS` |
   | Redirect URLs | `http://localhost:8020/` (exactly, **with** the trailing slash) |
   | Access scopes | **All APIs** (`offline_access`, needed for refresh tokens, is always included) |
   | Access token time-to-live | the default (60 minutes) is fine: QGIS renews it |
   | Refresh token time-to-live | the default (10,080 minutes, 7 days) or what your security policy prefers: users sign in again after it expires |
   | Generate a client secret | **leave unticked** (QGIS is a desktop app and signs in with PKCE) |

4. Click **Add**. The *Connection created* dialog shows the **Client ID**: give it to your QGIS users (it isn't a secret).
5. Allow up to **30 minutes** before the first sign-in: new app connections take that long to process.

**Or with the Databricks CLI** (account-level profile, as an account admin):

```bash
databricks account custom-app-integration create -p <account-profile> --json '{
  "name": "QGIS",
  "confidential": false,
  "redirect_urls": ["http://localhost:8020/"],
  "scopes": ["all-apis", "offline_access"]
}'
# -> {"integration_id": "...", "client_id": "<client-id>"}
```

### 2. Create an OAuth2 sign-in in QGIS

**Settings → Options → Authentication → +** (or the **+** next to *Authentication* in a connection dialog):

| Field | Value |
|---|---|
| Name | `Databricks` |
| Type | **OAuth2 Authentication** |
| Grant flow | **Authorization Code PKCE** (not plain *Authorization Code*: with PKCE the *Client secret* field disappears) |
| Request URL | `https://<workspace-host>/oidc/v1/authorize` |
| Token URL | `https://<workspace-host>/oidc/v1/token` |
| Refresh token URL | `https://<workspace-host>/oidc/v1/token` |
| Redirect URL | host **`localhost`**, port `8020`, path empty (QGIS sends `http://localhost:8020/`, matching the app connection) |
| Client ID | the Client ID from step 1 |
| Scope | `all-apis offline_access` |
| Persist token | ticked |

`<workspace-host>` is your workspace, e.g. `my-workspace.cloud.databricks.com` (the app's home page shows it).

### 3. Add the services

**Layer → Add Layer → Add WMS/WMTS Layer → New**

- URL: `https://<app-url>/wms`
- Authentication: the `Databricks` configuration

**Layer → Add Layer → Add WFS / OGC API - Features Layer → New**

- URL: `https://<app-url>/wfs`
- Version: **2.0** (or *Maximum*)
- Authentication: the `Databricks` configuration

Click **Connect**. The first time, a browser window opens for the Databricks sign-in; after that QGIS renews the token itself.

## Tips

- Feature layers ask only for what's in view (QGIS sends a BBOX filter), so large tables stay responsive. Each request is capped at the layer's *max features*.
- WFS returns coordinates in the standard WFS 2.0 axis order; QGIS handles it automatically.
- **`redirect_uri ... not registered`** when signing in: the Client ID or redirect doesn't match the app connection from step 1 (QGIS must use `localhost`, port `8020`, and the app connection must list `http://localhost:8020/` with the slash). The built-in `databricks-cli` client can't be used here.
- **"Unauthorized" or a sign-in page in an error:** check the Authentication config is selected on the connection, and that you have *Can use* on the app.
- **A layer is in the wrong place, or *Zoom to Layer* goes nowhere** after the app was updated: QGIS caches service capabilities. Clear it (**Settings → Options → Network → Cache Settings → Content →** the red bin icon next to *Size*), then remove and re-add the layer.
- **A layer is missing:** the app shows only the curated layers an admin has added, and only the ones you can read.
