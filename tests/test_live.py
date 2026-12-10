"""Live tests against the deployed app, as a real GIS client would call it.

Needs: APP_URL (default: the fevm ogc-services app), a Databricks OAuth token from
``databricks auth token --profile $DATABRICKS_PROFILE`` (default fevm), and GDAL's
ogrinfo / gdal_translate on PATH or in $GDAL_BIN for the third-party client tests.
"""
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse

import pytest
import requests

APP_URL = os.environ.get("APP_URL", "https://ogc-services-3176131046215612.aws.databricksapps.com").rstrip("/")
PROFILE = os.environ.get("DATABRICKS_PROFILE", "fevm")
GDAL_BIN = os.environ.get("GDAL_BIN", "")
pytestmark = pytest.mark.live


@pytest.fixture(scope="session")
def token():
    tok = os.environ.get("APP_TOKEN")
    if tok:
        return tok
    return json.loads(subprocess.check_output(["databricks", "auth", "token", "--profile", PROFILE]))["access_token"]


@pytest.fixture(scope="session")
def s(token):
    sess = requests.Session()
    sess.headers["Authorization"] = f"Bearer {token}"
    return sess


def get(s, path, **kw):
    return s.get(APP_URL + path, timeout=180, allow_redirects=False, **kw)


# ------------------------------------------------------------------ auth

def test_api_paths_need_a_token():
    assert requests.get(APP_URL + "/api/wfs?REQUEST=GetCapabilities", timeout=30, allow_redirects=False).status_code == 401
    assert requests.get(APP_URL + "/api/wms?REQUEST=GetCapabilities", timeout=30, allow_redirects=False).status_code == 401


def test_bad_token_is_rejected():
    r = requests.get(APP_URL + "/api/wfs", headers={"Authorization": "Bearer not-a-token"}, timeout=30, allow_redirects=False)
    assert r.status_code in (401, 302)


def test_runs_as_the_user_with_the_right_scopes(s):
    me = get(s, "/api/whoami").json()
    assert me["user"] and "@" in me["user"]
    assert "sql" in me["token_scopes"].split() and "files.files" in me["token_scopes"].split(), me


def test_layers_persisted_in_volume(s):
    d = get(s, "/api/layers").json()
    assert {r["name"] for r in d["rasters"]} >= {"landcover_2024", "wildfires"}
    assert {f["name"] for f in d["features"]} >= {"groundwater_prohibition_areas", "fatal_crashes", "crash_hotspots_h3"}


# ------------------------------------------------------------------ WFS

def test_wfs_capabilities(s):
    r = get(s, "/wfs?SERVICE=WFS&REQUEST=GetCapabilities")
    assert r.status_code == 200 and "WFS_Capabilities" in r.text
    assert f'{APP_URL}/wfs?' in r.text and "localhost" not in r.text      # public URL, not the internal one
    assert "dbx:groundwater_prohibition_areas" in r.text and "application/json" in r.text


def test_wfs_describe(s):
    r = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=DescribeFeatureType&TYPENAMES=dbx:fatal_crashes")
    assert r.status_code == 200 and 'name="ACCIDENT_NO"' in r.text and "gml:" in r.text


def test_wfs_geojson_all(s):
    d = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:groundwater_prohibition_areas&OUTPUTFORMAT=application/json").json()
    assert d["numberReturned"] == 19 and d["features"][0]["geometry"]["type"] in ("Polygon", "MultiPolygon")
    lon, lat = d["features"][0]["geometry"]["coordinates"][0][0][:2] if d["features"][0]["geometry"]["type"] == "Polygon" \
        else d["features"][0]["geometry"]["coordinates"][0][0][0][:2]
    assert 130 < lon < 145 and -40 < lat < -30          # GeoJSON is always lon, lat


def test_wfs_gml_bbox_lat_lon_order(s):
    r = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:fatal_crashes&COUNT=20"
               "&BBOX=-37.9,144.9,-37.7,145.1,urn:ogc:def:crs:EPSG::4326")
    assert r.status_code == 200
    pos = [list(map(float, p.split())) for p in re.findall(r"<gml:pos>([^<]+)", r.text)]
    assert 0 < len(pos) <= 20 and all(-37.9 <= a <= -37.7 and 144.9 <= b <= 145.1 for a, b in pos), pos[:3]


def test_wfs_fes_filter_like_qgis(s):
    fes = ('<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0" xmlns:gml="http://www.opengis.net/gml/3.2"><fes:BBOX>'
           '<gml:Envelope srsName="urn:ogc:def:crs:EPSG::4326"><gml:lowerCorner>-35.1 138.4</gml:lowerCorner>'
           '<gml:upperCorner>-34.6 138.8</gml:upperCorner></gml:Envelope></fes:BBOX></fes:Filter>')
    d = get(s, "/wfs", params={"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature",
                               "TYPENAMES": "dbx:groundwater_prohibition_areas", "FILTER": fes,
                               "OUTPUTFORMAT": "application/json"}).json()
    assert d["numberReturned"] == 18


def test_wfs_hits_and_paging(s):
    r = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:fatal_crashes&RESULTTYPE=hits")
    assert 'numberMatched="3133"' in r.text
    p1 = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:crash_hotspots_h3&COUNT=5&OUTPUTFORMAT=application/json").json()
    p2 = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:crash_hotspots_h3&COUNT=5&STARTINDEX=5&OUTPUTFORMAT=application/json").json()
    assert len(p1["features"]) == len(p2["features"]) == 5
    assert not {f["id"] for f in p1["features"]} & {f["id"] for f in p2["features"]}


def test_wfs_errors(s):
    for q, code in (("REQUEST=GetFeature&TYPENAMES=dbx:nope", "InvalidParameterValue"),
                    ("REQUEST=GetFeature&TYPENAMES=dbx:fatal_crashes&BBOX=1,2,3", "InvalidParameterValue"),
                    ("REQUEST=GetFeature&TYPENAMES=dbx:fatal_crashes&COUNT=-1", "InvalidParameterValue"),
                    ("REQUEST=Transaction", "OperationNotSupported")):
        r = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&" + q)
        assert r.status_code == 400 and f'exceptionCode="{code}"' in r.text, (q, r.text[:200])


# ------------------------------------------------------------------ WMS

def _merc(lon, lat):
    import math
    r = 6378137.0
    return r * math.radians(lon), r * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def test_wms_capabilities(s):
    r = get(s, "/wms?SERVICE=WMS&REQUEST=GetCapabilities")
    assert r.status_code == 200 and "<Name>landcover_2024</Name>" in r.text
    assert f"{APP_URL}/wms?" in r.text and "localhost" not in r.text


@pytest.mark.parametrize("crs,bbox,fmt", [
    ("EPSG:4326", "-44,112,-10,154", "image/png"),            # full Australia: must use overviews (fast)
    ("CRS:84", "112,-44,154,-10", "image/jpeg"),
    ("EPSG:3857", ",".join(str(round(v)) for v in (*_merc(144.9, -37.9), *_merc(145.1, -37.7))), "image/png"),  # Melbourne
])
def test_wms_getmap(s, crs, bbox, fmt):
    t = time.time()
    r = get(s, f"/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=landcover_2024&STYLES=&CRS={crs}&BBOX={bbox}"
               f"&WIDTH=256&HEIGHT=256&FORMAT={fmt}&TRANSPARENT=TRUE")
    assert r.status_code == 200 and r.headers["content-type"] == fmt, r.text[:200]
    assert r.content[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xdb", b"\xff\xd8\xff\xe1")
    assert time.time() - t < 60


def test_wms_layer_extents(s):
    """Every layer has a geographic extent, and EPSG:4326 boxes are latitude-first (WMS 1.3.0)."""
    r = get(s, "/wms?SERVICE=WMS&REQUEST=GetCapabilities")
    for name, body in re.findall(r"<Layer><Name>([^<]+)</Name>(.*?)</Layer>", r.text, re.S):
        assert "EX_GeographicBoundingBox" in body, name
        w = float(re.search(r"<westBoundLongitude>([^<]+)", body).group(1))
        b84 = re.search(r'<BoundingBox CRS="CRS:84" minx="([^"]+)" miny="([^"]+)"', body)
        b4326 = re.search(r'<BoundingBox CRS="EPSG:4326" minx="([^"]+)" miny="([^"]+)"', body)
        assert float(b84.group(1)) == w and float(b4326.group(2)) == w, name   # 4326: miny holds longitude
        assert -90 <= float(b4326.group(1)) <= 90, name                        # 4326: minx holds latitude


def test_wms_errors(s):
    r = get(s, "/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=nope&CRS=EPSG:4326&BBOX=0,0,1,1&WIDTH=8&HEIGHT=8&FORMAT=image/png")
    assert "LayerNotDefined" in r.text
    r = get(s, "/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=wildfires&CRS=EPSG:4326&BBOX=0,0,1,1&WIDTH=8&HEIGHT=8&FORMAT=image/gif")
    assert "InvalidFormat" in r.text


# ------------------------------------------------------------------ admin

def test_admin_add_and_delete_feature_layer(s):
    form = {"name": "loop_test_layer", "title": "Loop test", "geometry_column": "geom",
            "sql": "SELECT 1 AS id, ST_POINT(145.0, -37.8, 4326) AS geom", "id_column": "id", "max_features": "10"}
    r = s.post(APP_URL + "/admin/features", data=form, timeout=60, allow_redirects=False)
    assert r.status_code == 303, r.text[:200]
    try:
        d = get(s, "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:loop_test_layer&OUTPUTFORMAT=application/json").json()
        assert d["numberReturned"] == 1 and d["features"][0]["geometry"]["coordinates"] == [145.0, -37.8]
    finally:
        r = s.post(APP_URL + "/admin/features/loop_test_layer/delete", timeout=60, allow_redirects=False)
        assert r.status_code == 303
    assert "loop_test_layer" not in get(s, "/api/layers").text


def test_admin_rejects_write_sql(s):
    form = {"name": "evil", "title": "x", "geometry_column": "g", "sql": "SELECT 1; DROP TABLE danny_catalog.wms_dev.x"}
    r = s.post(APP_URL + "/admin/features", data=form, timeout=60, allow_redirects=False)
    assert r.status_code == 400 and "read-only SELECT" in r.text
    assert "evil" not in get(s, "/api/layers").text


# ------------------------------------------------------------------ other GIS clients (GDAL)

def _gdal(tool):
    path = os.path.join(GDAL_BIN, tool) if GDAL_BIN else shutil.which(tool)
    if not path or not os.path.exists(path):
        pytest.skip(f"{tool} not available")
    return path


def test_gdal_ogr_reads_wfs(token):
    env = dict(os.environ, GDAL_HTTP_HEADERS=f"Authorization: Bearer {token}")
    out = subprocess.run([_gdal("ogrinfo"), "-ro", "-so", f"WFS:{APP_URL}/wfs", "dbx:groundwater_prohibition_areas"],
                         env=env, capture_output=True, text=True, timeout=180)
    assert out.returncode == 0 and "Feature Count: 19" in out.stdout, out.stdout[-800:] + out.stderr[-800:]


def test_gdal_reads_wms(token, tmp_path):
    env = dict(os.environ, GDAL_HTTP_HEADERS=f"Authorization: Bearer {token}")
    src = (f"WMS:{APP_URL}/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=landcover_2024&CRS=EPSG:4326"
           f"&BBOX=-44,112,-10,154&FORMAT=image/png")
    dst = tmp_path / "landcover.tif"
    out = subprocess.run([_gdal("gdal_translate"), "-outsize", "300", "0", src, str(dst)], env=env,
                         capture_output=True, text=True, timeout=300)
    assert out.returncode == 0 and dst.exists() and dst.stat().st_size > 1000, out.stderr[-800:]


# ------------------------------------------------------------------ review fixes (Dec 2026)

def test_wfs_refuses_filters_it_cannot_apply(s):
    """Only one BBOX is supported: a Not/And filter is refused, never answered with every feature."""
    env = ('<fes:Envelope srsName="urn:ogc:def:crs:EPSG::4326"><fes:lowerCorner>-90 -180</fes:lowerCorner>'
           '<fes:upperCorner>90 180</fes:upperCorner></fes:Envelope>')
    ns = 'xmlns:fes="http://www.opengis.net/fes/2.0"'
    base = "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:groundwater_prohibition_areas&RESULTTYPE=hits&FILTER="
    r = get(s, base + urllib.parse.quote(f"<fes:Filter {ns}><fes:Not><fes:BBOX><fes:ValueReference>geom</fes:ValueReference>{env}</fes:BBOX></fes:Not></fes:Filter>"))
    assert "OperationProcessingFailed" in r.text, r.text[:300]
    r = get(s, base + urllib.parse.quote(f"<fes:Filter {ns}><fes:BBOX><fes:ValueReference>geom</fes:ValueReference>{env}</fes:BBOX></fes:Filter>"))
    assert 'numberMatched="19"' in r.text, r.text[:300]


def test_wfs_count_zero_and_strict_crs(s):
    base = "/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=dbx:groundwater_prohibition_areas"
    assert get(s, base + "&COUNT=0&OUTPUTFORMAT=application/json").json()["features"] == []
    r = s.get(APP_URL + base + "&COUNT=1&SRSNAME=urn:ogc:def:crs:EPSG::14326", timeout=60)
    assert r.status_code == 400, r.status_code


def test_wms_limits_and_namespace(s):
    caps = get(s, "/wms?SERVICE=WMS&REQUEST=GetCapabilities").text
    assert 'xmlns="http://www.opengis.net/wms"' in caps and "<Exception>" in caps and "<MaxWidth>" in caps
    m = "/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&CRS=EPSG:4326&BBOX=-44,112,-10,154&FORMAT=image/png"
    assert "InvalidParameterValue" in get(s, m + "&LAYERS=landcover_2024&STYLES=&WIDTH=8000&HEIGHT=8000").text
    assert "LayerNotDefined" in get(s, m + "&LAYERS=landcover_2024,nope&STYLES=&WIDTH=64&HEIGHT=64").text
    assert "StyleNotDefined" in get(s, m + "&LAYERS=landcover_2024&STYLES=bogus&WIDTH=64&HEIGHT=64").text
