# Databricks OGC Services

Serve Unity Catalog data to GIS tools as standard OGC services, straight from a Databricks App:

- **WMS 1.3.0** for rasters: Cloud Optimised GeoTIFFs in Unity Catalog Volumes, reprojected on the fly
- **WFS 2.0** for vector features: Unity Catalog tables, or read-only `SELECT` queries, read through a SQL warehouse

Every request is read **as the signed-in user**, so their Unity Catalog grants, row filters and column masks apply. There's no proxy to run and no token to copy: GIS clients sign in to Databricks and send their own OAuth token.

![How it fits together: GIS tools send their own Databricks token to a Databricks App, which reads Unity Catalog as the signed-in user](images/architecture.png)

## Start here

| I want to... | Guide |
|---|---|
| Set it up in my workspace, step by step (about 20 minutes) | [Getting started](getting-started.md) |
| Connect QGIS (with the plugin, or without it) | [Connect QGIS](connect-qgis.md) |
| Connect ArcGIS Pro, ArcGIS Online or Portal | [Connect ArcGIS](connect-arcgis.md) |
| Use GDAL/OGR, Python or a web map | [Connect other tools](connect-other-tools.md) |

## Watch the setup

[![Setup video: Databricks OGC Services, step by step (3 min 46 s)](setup-video-thumbnail.jpg)](https://youtu.be/K_V765OfF88)

Deploy the app, publish a layer, and add it to QGIS with the [Databricks DBSQL Connector](https://danny-db.github.io/qgis-databricks-connector/) plugin.

Code, release notes and tests: [github.com/danny-db/databricks-ogc-services](https://github.com/danny-db/databricks-ogc-services).
