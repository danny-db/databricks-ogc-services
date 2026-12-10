# Connect Esri ArcGIS

Databricks Apps accept requests that carry a Databricks **OAuth** token (`Authorization: Bearer <token>`). What that means for each ArcGIS product:

| Product | Works directly? | How |
|---|---|---|
| **ArcGIS Pro** (3.x) | Yes, with an OAuth 2.0 authentication connection | [Below](#arcgis-pro) |
| **ArcGIS Online / ArcGIS Enterprise (Portal)** | No | They support only web-tier authentication (Basic, IWA, PKI) for OGC services, not OAuth tokens. See the [options](#arcgis-online-and-arcgis-enterprise-portal) |
| **ArcPy / ArcGIS API for Python** | Yes | Call the WFS with a token and load the GeoJSON ([Python](#python-in-arcgis-pro-notebooks)) |

> ArcGIS Pro runs on Windows only, and these steps weren't tested on a Mac. Treat them as a recipe to verify in your environment.

## ArcGIS Pro

ArcGIS Pro (3.x) can sign in to an OAuth 2.0 provider through an **authentication connection**, then use it for OGC service connections.

### 1. Register an OAuth app for ArcGIS Pro in Databricks (account admin, once)

ArcGIS Pro needs an OAuth client whose redirect URI it can use. In the **Databricks account console → Settings → App connections → Add connection**:

| Field | Value |
|---|---|
| Name | `ArcGIS Pro` |
| Redirect URLs | the redirect URL ArcGIS Pro shows for a *Custom* authentication connection (check the ArcGIS Pro dialog) |
| Access scopes | **All APIs** |
| Generate a client secret | **No** (ArcGIS Pro is a desktop app) |

Note the **client ID**.

### 2. Add the authentication connection

**Insert → Connections → Authentication → Add Authentication Connection**, type **Custom**:

| Field | Value |
|---|---|
| Authorization URL | `https://<workspace-host>/oidc/v1/authorize` |
| Token URL | `https://<workspace-host>/oidc/v1/token` |
| Client ID | the client ID from step 1 |
| Scopes | `all-apis offline_access` |

Sign in when prompted.

### 3. Add the WMS and WFS services

**Insert → Connections → Server → New WMS Server** (and **New WFS Server**):

- Server URL: `https://<app-url>/wms` (or `/wfs`)
- Authentication: the connection from step 2

The layers appear in the **Catalog** pane under *Servers*. Drag them onto a map.

**Tips**

- WFS returns at most the layer's *max features* per request (default 10,000); zoom in for dense layers.
- If ArcGIS Pro reports an authentication error, check you have **Can use** on the app, and that the authentication connection is signed in.

## ArcGIS Online and ArcGIS Enterprise (Portal)

ArcGIS Online and Portal can add WMS/WFS layers that are public or protected by web-tier authentication (Basic, IWA, PKI), but they **can't send an OAuth token** to an OGC service. A Databricks App always requires OAuth, so they can't use the app directly. Options:

1. **Publish from ArcGIS Pro:** load the WFS layers in ArcGIS Pro (above) and share them as hosted feature layers. Note this copies the data out of Unity Catalog, so Unity Catalog permissions no longer apply to the copy.
2. **ArcGIS Enterprise with your own gateway:** put a service you control in front of the app that signs in to Databricks itself (for example with a service principal) and exposes the services with an auth method Portal supports. Plan the security carefully: everyone using that gateway then reads data with the gateway's identity, not their own.

## Python in ArcGIS Pro notebooks

```python
import json, subprocess, requests, arcpy

app = "https://<app-url>"
token = json.loads(subprocess.check_output(["databricks", "auth", "token", "--profile", "<profile>"]))["access_token"]
r = requests.get(f"{app}/wfs", headers={"Authorization": f"Bearer {token}"}, params={
    "SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature",
    "TYPENAMES": "dbx:<layer>", "OUTPUTFORMAT": "application/json"})
r.raise_for_status()
with open(r"C:\temp\layer.geojson", "w") as f:
    f.write(r.text)
arcpy.conversion.JSONToFeatures(r"C:\temp\layer.geojson", r"memory\layer", "POLYGON")   # or POINT / POLYLINE
```

The token comes from the [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install) after `databricks auth login --host https://<workspace-host>`.
