"""Offline unit tests: request parsing, GML encoding and the SQL guard (no network)."""
import os
import sys
from xml.etree import ElementTree as ET

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATABRICKS_HOST", "example.cloud.databricks.com")

import wfs  # noqa: E402


def test_bbox_axis_order():
    # WFS 2.0 urn CRS is latitude-first; EPSG:4326 / CRS84 shorthand is longitude-first
    assert wfs.parse_bbox_param("-37.9,144.9,-37.7,145.1,urn:ogc:def:crs:EPSG::4326") == (144.9, -37.9, 145.1, -37.7)
    assert wfs.parse_bbox_param("144.9,-37.9,145.1,-37.7,EPSG:4326") == (144.9, -37.9, 145.1, -37.7)
    assert wfs.parse_bbox_param("-37.9,144.9,-37.7,145.1") == (144.9, -37.9, 145.1, -37.7)   # default = urn
    with pytest.raises(wfs.WfsError):
        wfs.parse_bbox_param("1,2,3")
    with pytest.raises(wfs.WfsError):
        wfs.parse_bbox_param("1,2,3,4,EPSG:3857")


def test_filter_bbox_from_qgis():
    fes = ('<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0" xmlns:gml="http://www.opengis.net/gml/3.2">'
           '<fes:BBOX><fes:ValueReference>geom</fes:ValueReference><gml:Envelope srsName="urn:ogc:def:crs:EPSG::4326">'
           '<gml:lowerCorner>-35.1 138.4</gml:lowerCorner><gml:upperCorner>-34.6 138.8</gml:upperCorner>'
           '</gml:Envelope></fes:BBOX></fes:Filter>')
    assert wfs.parse_filter_bbox(fes) == (138.4, -35.1, 138.8, -34.6)
    with pytest.raises(wfs.WfsError):
        wfs.parse_filter_bbox('<fes:Filter xmlns:fes="http://www.opengis.net/fes/2.0"><fes:PropertyIsEqualTo/></fes:Filter>')


def test_gml_geometry_swaps_for_urn():
    root = ET.Element("x")
    wfs._gml_geometry(root, {"type": "Point", "coordinates": [145.0, -37.8]}, True, "g1")
    assert root.find(".//{http://www.opengis.net/gml/3.2}pos").text == "-37.8 145.0"
    root = ET.Element("x")
    wfs._gml_geometry(root, {"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]]]}, False, "g2")
    assert root.find(".//{http://www.opengis.net/gml/3.2}MultiSurface") is not None


def test_types_and_ids():
    assert wfs.xsd_type("bigint") == "xsd:long" and wfs.xsd_type("decimal(10,2)") == "xsd:double"
    assert wfs.xsd_type("timestamp") == "xsd:dateTime" and wfs.xsd_type("string") == "xsd:string"
    assert wfs.gml_geometry_type("geometry(point,4326)") == "gml:PointPropertyType"
    assert wfs.gml_geometry_type("geometry(4326)") == "gml:GeometryPropertyType"
    assert wfs._safe_id("crashes.T2012 001") == "crashes.T2012_001" and wfs._safe_id("123")[0] == "f"
    assert wfs.quote_identifier("a`b") == "`a``b`"


def test_select_guard():
    os.environ.setdefault("LAYERS_CONFIG_PATH", "")
    import app
    assert app.validate_select("SELECT 1 AS a") == "SELECT 1 AS a"
    # Saved exactly as entered (one trailing semicolon dropped), never rewritten
    for good in ("-- note\nWITH x AS (SELECT 1) SELECT * FROM x",
                 "SELECT CONCAT(road, '--', suburb) AS label, geom FROM t",
                 "SELECT * FROM t /* a /* nested */ comment */",
                 "SELECT * FROM t WHERE kind = 'call'", "SELECT * FROM t WHERE note <> ';'",
                 "SELECT * FROM t WHERE n = 'it''s'", r"SELECT * FROM t WHERE n = 'a\'b'",
                 "SELECT * FROM `weird;name`"):
        assert app.validate_select(good) == good
        assert app.validate_select(good + ";") == good
    for bad in ("DROP TABLE t", "SELECT 1; DROP TABLE t", "DELETE FROM t", "SELECT * FROM t WHERE 1=1; UPDATE t SET a=1",
                "INSERT INTO t SELECT 1", "", "CREATE TABLE x AS SELECT 1",
                "WITH a AS (SELECT 1) INSERT INTO t SELECT * FROM a", "SELECT 'unterminated FROM t",
                "SELECT * FROM t /* open comment", "SELECT http_request(conn=>'c', method=>'POST', path=>'/x') AS r"):
        with pytest.raises(Exception):
            app.validate_select(bad)


def test_select_guard_comments_and_raw_strings():
    import app
    # A trailing comment is kept, and the wrapper puts it on its own line so ") AS __src" survives
    sql = "SELECT 1 AS id, geom FROM t -- demo layer"
    assert app.validate_select(sql) == sql
    assert app.validate_select("SELECT 1 AS id; -- done") == "SELECT 1 AS id -- done"
    layer = wfs.FeatureLayer(name="x", title="x", sql=sql, geometry_column="geom")
    assert wfs.source_sql(layer).splitlines()[-1] == ") AS __src"
    # Raw strings have no backslash escapes: r'\' ends the literal
    assert app.validate_select(r"SELECT r'C:\' AS p FROM t") == r"SELECT r'C:\' AS p FROM t"
    with pytest.raises(Exception):
        app.validate_select("SELECT r'\\' AS z, http_request(conn => t.c, method => t.m, path => t.p) FROM t --'\nWHERE 1=1")


def test_wms_bbox_follows_version():
    import wms
    assert wms.parse_bbox("-38,144,-37,145", "EPSG:4326", lat_first=True) == (144, -38, 145, -37)
    assert wms.parse_bbox("10,40,20,50", "EPSG:4326", lat_first=False) == (10, 40, 20, 50)
    assert wms.parse_bbox("144,-38,145,-37", "EPSG:4326", lat_first=True) == (144, -38, 145, -37)  # lon first anyway
    assert wms.parse_bbox("0,0,10,10", "EPSG:3857", lat_first=True) == (0, 0, 10, 10)


def test_get_feature_by_id_refused():
    for key in ("resourceid", "storedquery_id"):
        with pytest.raises(wfs.WfsError) as err:
            wfs.get_feature(None, {}, {key: "x.1", "typenames": "dbx:x"}, "token")
        assert err.value.code == "OperationNotSupported"
