"""WFS 2.0 for Unity Catalog tables, read through a SQL warehouse as the signed-in user.

Feature layers are a curated list (``layers.json`` → ``features``): a table, or a
SQL query, plus its geometry column. Every request runs with the caller's own
Databricks token, so Unity Catalog grants, row filters and column masks apply.

Supported: GetCapabilities, DescribeFeatureType, GetFeature (BBOX or a FES
``BBOX`` filter, COUNT, STARTINDEX when the layer has an ``id_column``,
RESULTTYPE=hits), output as GML 3.2 (default) or GeoJSON.
"""

import hashlib
import json
import re
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET  # nosec B405 - used to BUILD responses; client XML is parsed with defusedxml

from defusedxml.ElementTree import fromstring as safe_fromstring

from fastapi import Request
from fastapi.responses import Response

from ows_common import public_base_url, warehouse_http_path, workspace_host

NS = {
    "wfs": "http://www.opengis.net/wfs/2.0",
    "ows": "http://www.opengis.net/ows/1.1",
    "fes": "http://www.opengis.net/fes/2.0",
    "gml": "http://www.opengis.net/gml/3.2",
    "xlink": "http://www.w3.org/1999/xlink",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "xsd": "http://www.w3.org/2001/XMLSchema",
    "dbx": "https://databricks.com/ows",
}
PREFIX = "dbx"
WFS_VERSION = "2.0.0"
CRS_URN = "urn:ogc:def:crs:EPSG::4326"      # WFS 2.0 default: latitude, longitude axis order
GML_FORMAT = "application/gml+xml; version=3.2"
JSON_FORMATS = ("application/json", "application/geo+json", "geojson", "json")
DEFAULT_COUNT = 10000

for _p, _u in NS.items():
    ET.register_namespace(_p, _u)


def q(tag: str) -> str:
    prefix, local = tag.split(":")
    return f"{{{NS[prefix]}}}{local}"


@dataclass
class FeatureLayer:
    name: str
    title: str
    geometry_column: str
    table: Optional[str] = None          # catalog.schema.table
    sql: Optional[str] = None            # or a SELECT (admin-defined)
    id_column: Optional[str] = None      # enables stable ids and paging
    bbox: Optional[List[float]] = None   # [minlon, minlat, maxlon, maxlat]; computed if absent
    max_features: int = DEFAULT_COUNT
    abstract: str = ""


class WfsError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, locator: str = ""):
        super().__init__(message)
        self.code, self.message, self.status, self.locator = code, message, status, locator


def exception_report(err: WfsError) -> Response:
    root = ET.Element(q("ows:ExceptionReport"), {"version": WFS_VERSION})
    attrs = {"exceptionCode": err.code}
    if err.locator:
        attrs["locator"] = err.locator
    exc = ET.SubElement(root, q("ows:Exception"), attrs)
    ET.SubElement(exc, q("ows:ExceptionText")).text = err.message
    return Response(ET.tostring(root, encoding="utf-8", xml_declaration=True),
                    media_type="application/xml", status_code=err.status)


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

def quote_identifier(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def source_sql(layer: FeatureLayer) -> str:
    if layer.sql:
        body = layer.sql.strip().rstrip(";")
        return f"(\n{body}\n) AS __src"           # own lines: a trailing -- comment can't swallow the ")"
    if layer.table:
        return ".".join(quote_identifier(p) for p in layer.table.split("."))
    raise WfsError("NoApplicableCode", f"Layer {layer.name} has no table or sql", 500)


def _connect(token: str):
    from databricks import sql  # imported lazily so WMS works without it

    http_path = warehouse_http_path()
    if not http_path:
        raise WfsError("NoApplicableCode", "No SQL warehouse is attached to the app (resource 'sql-warehouse')", 500)
    return sql.connect(server_hostname=workspace_host(), http_path=http_path, access_token=token)


def run_query(token: str, statement: str, params: Optional[dict] = None):
    conn = _connect(token)
    try:
        with conn.cursor() as cur:
            cur.execute(statement, params) if params else cur.execute(statement)
            cols = [d[0] for d in cur.description] if cur.description else []
            types = [str(d[1]).lower() for d in cur.description] if cur.description else []
            return cols, types, cur.fetchall()
    finally:
        conn.close()


# Keyed by layer AND caller: a result read with one user's grants (and row filters) is
# never served to another user. Tokens rotate hourly, so this re-reads at most hourly.
_schema_cache: Dict[Tuple[str, str], Tuple[List[str], List[str], str]] = {}
_bbox_cache: Dict[Tuple[str, str], List[float]] = {}
_cache_lock = threading.Lock()
_CACHE_MAX = 2000
_generation: Dict[str, int] = {}     # bumped by forget_layer: a read that started earlier isn't cached


def _cache_key(layer: FeatureLayer, token: str) -> Tuple[str, str]:
    return layer.name, hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:24]


def _cache_put(cache: dict, key, value, generation: int) -> None:
    with _cache_lock:
        if _generation.get(key[0], 0) != generation:
            return
        if len(cache) >= _CACHE_MAX:
            cache.clear()
        cache[key] = value


def forget_layer(name: str) -> None:
    """Drop every cached schema and extent of a layer (after an admin changes it)."""
    with _cache_lock:
        _generation[name] = _generation.get(name, 0) + 1
        for cache in (_schema_cache, _bbox_cache):
            for key in [k for k in cache if k[0] == name]:
                del cache[key]


def layer_schema(layer: FeatureLayer, token: str) -> Tuple[List[str], List[str], str]:
    """(property names, property types, geometry type) for a layer, read as the caller."""
    key = _cache_key(layer, token)
    with _cache_lock:
        if key in _schema_cache:
            return _schema_cache[key]
        generation = _generation.get(layer.name, 0)
    cols, types, _ = run_query(token, f"SELECT * FROM {source_sql(layer)} LIMIT 0")  # nosec B608 - curated layer source
    if layer.geometry_column not in cols:
        raise WfsError("NoApplicableCode", f"Geometry column {layer.geometry_column} not found in {layer.name}", 500)
    # The classic SQL protocol reports GEOMETRY/GEOGRAPHY as 'string': ask the warehouse
    _, _, trows = run_query(token, f"SELECT typeof({quote_identifier(layer.geometry_column)}) "
                                   f"FROM {source_sql(layer)} LIMIT 1")  # nosec B608 - curated layer source
    gtype = str(trows[0][0]).lower() if trows else types[cols.index(layer.geometry_column)]
    props = [(c, t) for c, t in zip(cols, types) if c != layer.geometry_column]
    result = ([c for c, _ in props], [t for _, t in props], gtype)
    _cache_put(_schema_cache, key, result, generation)
    return result


def _geom_ctor(gtype: str) -> str:
    return "ST_GEOGFROMWKT" if "geography" in gtype else "ST_GEOMFROMWKT"


def layer_bbox(layer: FeatureLayer, token: str) -> List[float]:
    if layer.bbox:
        return layer.bbox
    key = _cache_key(layer, token)
    with _cache_lock:
        if key in _bbox_cache:
            return _bbox_cache[key]
        generation = _generation.get(layer.name, 0)
    g = quote_identifier(layer.geometry_column)
    _, _, rows = run_query(token, f"SELECT MIN(ST_XMIN({g})), MIN(ST_YMIN({g})), MAX(ST_XMAX({g})), MAX(ST_YMAX({g})) "
                                  f"FROM {source_sql(layer)}")  # nosec B608 - curated layer source
    r = rows[0] if rows else None
    bbox = [float(v) for v in r] if r and all(v is not None for v in r) else [-180.0, -90.0, 180.0, 90.0]
    _cache_put(_bbox_cache, key, bbox, generation)
    return bbox


# ---------------------------------------------------------------------------
# Request parsing
# ---------------------------------------------------------------------------

def _lat_lon_crs(crs: str) -> bool:
    """True when the CRS string implies latitude-first axis order for EPSG:4326."""
    c = (crs or "").strip().lower().rstrip("/")
    return bool(re.fullmatch(r"urn:ogc:def:crs:epsg:[0-9.]*:4326|https?://www\.opengis\.net/def/crs/epsg/0/4326", c))


def parse_bbox_param(raw: str) -> Tuple[float, float, float, float]:
    """WFS 2.0 BBOX=a,b,c,d[,crs] → (minlon, minlat, maxlon, maxlat)."""
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) not in (4, 5):
        raise WfsError("InvalidParameterValue", "BBOX needs 4 numbers and an optional CRS", locator="BBOX")
    try:
        a, b, c, d = (float(v) for v in parts[:4])
    except ValueError:
        raise WfsError("InvalidParameterValue", "BBOX values must be numbers", locator="BBOX")
    crs = parts[4] if len(parts) == 5 else CRS_URN
    if crs.upper() not in ("EPSG:4326", "CRS:84", "URN:OGC:DEF:CRS:OGC:1.3:CRS84") and not _lat_lon_crs(crs):
        raise WfsError("InvalidParameterValue", f"BBOX CRS {crs} is not supported (use EPSG:4326)", locator="BBOX")
    return (b, a, d, c) if _lat_lon_crs(crs) else (a, b, c, d)


def parse_filter_bbox(xml_text: str) -> Optional[Tuple[float, float, float, float]]:
    """Extract the envelope from a FES 2.0 filter's BBOX (what QGIS sends for 'current view')."""
    try:
        root = safe_fromstring(xml_text)        # client-supplied FILTER: no entities, no XML bombs
    except Exception:
        raise WfsError("InvalidParameterValue", "FILTER is not valid XML", locator="FILTER")
    # Only a single BBOX is supported (as the capabilities say): anything else is refused, never
    # answered with a superset of what the client asked for
    tags = [e.tag.split("}")[-1] for e in root.iter()]
    unsupported = [t for t in tags if t not in ("Filter", "BBOX", "ValueReference", "PropertyName",
                                                 "Envelope", "lowerCorner", "upperCorner")]
    if unsupported:
        raise WfsError("OperationProcessingFailed", f"Only BBOX filters are supported (got {unsupported[0]})", locator="FILTER")
    if tags.count("BBOX") > 1:
        raise WfsError("OperationProcessingFailed", "Only one BBOX filter is supported", locator="FILTER")
    for env in root.iter():
        if env.tag.endswith("Envelope"):
            crs = env.get("srsName", CRS_URN)
            corners = {}
            for child in env:
                name = child.tag.split("}")[-1]
                if name in ("lowerCorner", "upperCorner"):
                    try:
                        corners[name] = [float(v) for v in (child.text or "").split()]
                    except ValueError:
                        raise WfsError("InvalidParameterValue", f"{name} must be numbers", locator="FILTER")
            lower, upper = corners.get("lowerCorner"), corners.get("upperCorner")
            if not lower or not upper or len(lower) != 2 or len(upper) != 2:
                raise WfsError("InvalidParameterValue", "The BBOX Envelope needs two numbers in each corner", locator="FILTER")
            return parse_bbox_param(",".join(str(v) for v in lower + upper) + f",{crs}")
    return None


def resolve_layer(layers: Dict[str, FeatureLayer], typename: str) -> FeatureLayer:
    name = (typename or "").split(",")[0].strip()
    name = name.split(":", 1)[1] if ":" in name else name
    if name not in layers:
        raise WfsError("InvalidParameterValue", f"Unknown feature type {typename}", locator="TYPENAMES")
    return layers[name]


def _int(params: dict, key: str, default: Optional[int]) -> Optional[int]:
    if key not in params or params[key] == "":
        return default
    try:
        value = int(params[key])
    except ValueError:
        raise WfsError("InvalidParameterValue", f"{key.upper()} must be an integer", locator=key.upper())
    if value < 0:
        raise WfsError("InvalidParameterValue", f"{key.upper()} must not be negative", locator=key.upper())
    return value


# ---------------------------------------------------------------------------
# Geometry encoding (GeoJSON from Databricks → GML 3.2)
# ---------------------------------------------------------------------------

def _poslist(coords, swap: bool) -> str:
    return " ".join(f"{c[1]} {c[0]}" if swap else f"{c[0]} {c[1]}" for c in coords)


def _gml_geometry(parent, geom: dict, swap: bool, gid: str):
    t = geom.get("type")
    c = geom.get("coordinates")
    attrs = {q("gml:id"): gid, "srsName": CRS_URN if swap else "EPSG:4326"}
    if t == "Point":
        el = ET.SubElement(parent, q("gml:Point"), attrs)
        ET.SubElement(el, q("gml:pos")).text = _poslist([c], swap)
    elif t == "LineString":
        el = ET.SubElement(parent, q("gml:LineString"), attrs)
        ET.SubElement(el, q("gml:posList")).text = _poslist(c, swap)
    elif t == "Polygon":
        el = ET.SubElement(parent, q("gml:Polygon"), attrs)
        _rings(el, c, swap)
    elif t == "MultiPoint":
        el = ET.SubElement(parent, q("gml:MultiPoint"), attrs)
        for i, p in enumerate(c):
            pt = ET.SubElement(ET.SubElement(el, q("gml:pointMember")), q("gml:Point"), {q("gml:id"): f"{gid}.{i}"})
            ET.SubElement(pt, q("gml:pos")).text = _poslist([p], swap)
    elif t == "MultiLineString":
        el = ET.SubElement(parent, q("gml:MultiCurve"), attrs)
        for i, line in enumerate(c):
            ls = ET.SubElement(ET.SubElement(el, q("gml:curveMember")), q("gml:LineString"), {q("gml:id"): f"{gid}.{i}"})
            ET.SubElement(ls, q("gml:posList")).text = _poslist(line, swap)
    elif t == "MultiPolygon":
        el = ET.SubElement(parent, q("gml:MultiSurface"), attrs)
        for i, poly in enumerate(c):
            pg = ET.SubElement(ET.SubElement(el, q("gml:surfaceMember")), q("gml:Polygon"), {q("gml:id"): f"{gid}.{i}"})
            _rings(pg, poly, swap)
    else:
        raise WfsError("OperationProcessingFailed", f"Geometry type {t} is not supported in GML output")


def _rings(polygon_el, rings, swap: bool):
    for i, ring in enumerate(rings):
        holder = ET.SubElement(polygon_el, q("gml:exterior") if i == 0 else q("gml:interior"))
        lr = ET.SubElement(holder, q("gml:LinearRing"))
        ET.SubElement(lr, q("gml:posList")).text = _poslist(ring, swap)


def _gml_value(value):
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _json_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    try:
        return float(value)            # Decimal
    except (TypeError, ValueError):
        return str(value)


XSD_TYPES = [
    (("tinyint", "smallint", "int", "bigint", "long"), "xsd:long"),
    (("float", "double", "decimal"), "xsd:double"),
    (("boolean",), "xsd:boolean"),
    (("timestamp",), "xsd:dateTime"),
    (("date",), "xsd:date"),
]


def xsd_type(dbx_type: str) -> str:
    t = dbx_type.lower()
    for keys, xsd in XSD_TYPES:
        if any(t.startswith(k) for k in keys):
            return xsd
    return "xsd:string"


GML_GEOM_TYPES = {"point": "gml:PointPropertyType", "linestring": "gml:CurvePropertyType",
                  "polygon": "gml:SurfacePropertyType", "multipoint": "gml:MultiPointPropertyType",
                  "multilinestring": "gml:MultiCurvePropertyType", "multipolygon": "gml:MultiSurfacePropertyType"}


def gml_geometry_type(dbx_type: str) -> str:
    """GEOMETRY(POINT, 4326) → gml:PointPropertyType; plain GEOMETRY → gml:GeometryPropertyType."""
    m = re.search(r"\(\s*([a-z]+)", dbx_type.lower())
    return GML_GEOM_TYPES.get(m.group(1), "gml:GeometryPropertyType") if m else "gml:GeometryPropertyType"


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def get_capabilities(request: Request, layers: Dict[str, FeatureLayer], token: str) -> Response:
    base = public_base_url(request) + "/wfs"
    root = ET.Element(q("wfs:WFS_Capabilities"), {"version": WFS_VERSION})
    si = ET.SubElement(root, q("ows:ServiceIdentification"))
    ET.SubElement(si, q("ows:Title")).text = "Databricks WFS"
    ET.SubElement(si, q("ows:Abstract")).text = "Unity Catalog tables as OGC features, read as the signed-in user"
    ET.SubElement(si, q("ows:ServiceType")).text = "WFS"
    ET.SubElement(si, q("ows:ServiceTypeVersion")).text = WFS_VERSION

    om = ET.SubElement(root, q("ows:OperationsMetadata"))
    for op in ("GetCapabilities", "DescribeFeatureType", "GetFeature"):
        o = ET.SubElement(om, q("ows:Operation"), {"name": op})
        http = ET.SubElement(ET.SubElement(o, q("ows:DCP")), q("ows:HTTP"))
        ET.SubElement(http, q("ows:Get"), {q("xlink:href"): base + "?"})
        if op == "GetFeature":
            p = ET.SubElement(o, q("ows:Parameter"), {"name": "outputFormat"})
            vals = ET.SubElement(p, q("ows:AllowedValues"))
            for f in (GML_FORMAT, "application/json"):
                ET.SubElement(vals, q("ows:Value")).text = f
    for name, value in (("ImplementsBasicWFS", "TRUE"), ("ImplementsResultPaging",
                        "TRUE" if all(l.id_column for l in layers.values()) and layers else "FALSE"),
                        ("CountDefault", str(DEFAULT_COUNT))):
        c = ET.SubElement(om, q("ows:Constraint"), {"name": name})
        ET.SubElement(c, q("ows:NoValues"))
        ET.SubElement(c, q("ows:DefaultValue")).text = value

    ftl = ET.SubElement(root, q("wfs:FeatureTypeList"))
    for layer in layers.values():
        ft = ET.SubElement(ftl, q("wfs:FeatureType"))
        ET.SubElement(ft, q("wfs:Name")).text = f"{PREFIX}:{layer.name}"
        ET.SubElement(ft, q("wfs:Title")).text = layer.title
        if layer.abstract:
            ET.SubElement(ft, q("wfs:Abstract")).text = layer.abstract
        ET.SubElement(ft, q("wfs:DefaultCRS")).text = CRS_URN
        fmts = ET.SubElement(ft, q("wfs:OutputFormats"))
        for f in (GML_FORMAT, "application/json"):
            ET.SubElement(fmts, q("wfs:Format")).text = f
        try:
            minx, miny, maxx, maxy = layer_bbox(layer, token)
        except Exception:
            minx, miny, maxx, maxy = -180.0, -90.0, 180.0, 90.0
        bb = ET.SubElement(ft, q("ows:WGS84BoundingBox"))
        ET.SubElement(bb, q("ows:LowerCorner")).text = f"{minx} {miny}"
        ET.SubElement(bb, q("ows:UpperCorner")).text = f"{maxx} {maxy}"

    fc = ET.SubElement(root, q("fes:Filter_Capabilities"))
    conf = ET.SubElement(fc, q("fes:Conformance"))
    for name, val in (("ImplementsQuery", "TRUE"), ("ImplementsAdHocQuery", "TRUE"),
                      ("ImplementsMinSpatialFilter", "TRUE"), ("ImplementsSpatialFilter", "TRUE")):
        c = ET.SubElement(conf, q("fes:Constraint"), {"name": name})
        ET.SubElement(c, q("ows:NoValues"))
        ET.SubElement(c, q("ows:DefaultValue")).text = val
    sc = ET.SubElement(fc, q("fes:Spatial_Capabilities"))
    go = ET.SubElement(sc, q("fes:GeometryOperands"))
    ET.SubElement(go, q("fes:GeometryOperand"), {"name": "gml:Envelope"})
    so = ET.SubElement(sc, q("fes:SpatialOperators"))
    ET.SubElement(so, q("fes:SpatialOperator"), {"name": "BBOX"})
    return Response(ET.tostring(root, encoding="utf-8", xml_declaration=True), media_type="text/xml")


def describe_feature_type(layers: Dict[str, FeatureLayer], params: dict, token: str) -> Response:
    names = params.get("typenames") or params.get("typename")
    selected = [resolve_layer(layers, n) for n in names.split(",")] if names else list(layers.values())
    schema = ET.Element(q("xsd:schema"), {"targetNamespace": NS["dbx"], "elementFormDefault": "qualified"})
    ET.SubElement(schema, q("xsd:import"), {"namespace": NS["gml"],
                                            "schemaLocation": "http://schemas.opengis.net/gml/3.2.1/gml.xsd"})
    for layer in selected:
        props, types, gtype = layer_schema(layer, token)
        ct = ET.SubElement(schema, q("xsd:complexType"), {"name": f"{layer.name}Type"})
        ext = ET.SubElement(ET.SubElement(ct, q("xsd:complexContent")), q("xsd:extension"),
                            {"base": "gml:AbstractFeatureType"})
        seq = ET.SubElement(ext, q("xsd:sequence"))
        ET.SubElement(seq, q("xsd:element"), {"name": layer.geometry_column, "type": gml_geometry_type(gtype),
                                              "minOccurs": "0", "maxOccurs": "1"})
        for name, t in zip(props, types):
            ET.SubElement(seq, q("xsd:element"), {"name": name, "type": xsd_type(t), "minOccurs": "0",
                                                  "maxOccurs": "1", "nillable": "true"})
        ET.SubElement(schema, q("xsd:element"), {"name": layer.name, "type": f"{PREFIX}:{layer.name}Type",
                                                 "substitutionGroup": "gml:AbstractFeature"})
    return Response(ET.tostring(schema, encoding="utf-8", xml_declaration=True),
                    media_type="application/gml+xml; version=3.2; subtype=gml/3.2")


def get_feature(request: Request, layers: Dict[str, FeatureLayer], params: dict, token: str) -> Response:
    for key in ("resourceid", "storedquery_id"):        # refuse rather than return every feature
        if params.get(key):
            raise WfsError("OperationNotSupported", f"{key.upper()} is not supported", locator=key.upper())
    layer = resolve_layer(layers, params.get("typenames") or params.get("typename") or "")
    props, _types, gtype = layer_schema(layer, token)

    bbox = None
    if params.get("bbox"):
        bbox = parse_bbox_param(params["bbox"])
    elif params.get("filter"):
        bbox = parse_filter_bbox(params["filter"])
    srs = params.get("srsname", CRS_URN)
    if srs.upper() not in ("EPSG:4326", "CRS:84") and not _lat_lon_crs(srs):
        raise WfsError("InvalidParameterValue", f"SRSNAME {srs} is not supported (use EPSG:4326)", locator="SRSNAME")
    swap = _lat_lon_crs(srs)
    requested = _int(params, "count", None)
    if requested is None:
        requested = _int(params, "maxfeatures", None)
    count = layer.max_features if requested is None else min(requested, layer.max_features)
    start = _int(params, "startindex", 0)
    if start and not layer.id_column:
        raise WfsError("OperationNotSupported", "Paging needs an id_column on this layer", locator="STARTINDEX")
    hits = params.get("resulttype", "results").lower() == "hits"
    out_fmt = params.get("outputformat", GML_FORMAT).lower()
    as_json = any(f in out_fmt for f in JSON_FORMATS)

    g = quote_identifier(layer.geometry_column)
    where, qparams = "", {}
    if bbox:
        minx, miny, maxx, maxy = bbox
        qparams["bbox_wkt"] = f"POLYGON(({minx} {miny},{maxx} {miny},{maxx} {maxy},{minx} {maxy},{minx} {miny}))"
        where = f" WHERE ST_INTERSECTS({g}, {_geom_ctor(gtype)}(:bbox_wkt, 4326))"
    src = source_sql(layer)
    if hits:
        _, _, rows = run_query(token, f"SELECT COUNT(*) FROM {src}{where}", qparams)  # nosec B608 - curated source; bbox is a bound parameter
        n = int(rows[0][0])
        root = ET.Element(q("wfs:FeatureCollection"), {"numberMatched": str(n), "numberReturned": "0",
                                                       "timeStamp": _now()})
        return Response(ET.tostring(root, encoding="utf-8", xml_declaration=True), media_type="text/xml")

    cols = ", ".join(quote_identifier(p) for p in props)
    order = f" ORDER BY {quote_identifier(layer.id_column)}" if layer.id_column else ""
    stmt = (f"SELECT {cols + ', ' if cols else ''}ST_ASGEOJSON({g}) AS __geojson FROM {src}{where}{order} "  # nosec B608 - curated source; values bound
            f"LIMIT {int(count)}" + (f" OFFSET {int(start)}" if start else ""))
    _, _, rows = run_query(token, stmt, qparams)

    if as_json:
        feats = []
        for i, r in enumerate(rows):
            record = dict(zip(props, r[:-1]))
            fid = record.get(layer.id_column) if layer.id_column else start + i
            feats.append({"type": "Feature", "id": _json_value(fid),
                          "geometry": json.loads(r[-1]) if r[-1] else None,
                          "properties": {k: _json_value(v) for k, v in record.items()}})
        body = {"type": "FeatureCollection", "numberReturned": len(feats), "timeStamp": _now(), "features": feats}
        return Response(json.dumps(body), media_type="application/geo+json")

    root = ET.Element(q("wfs:FeatureCollection"), {"numberMatched": "unknown", "numberReturned": str(len(rows)),
                                                   "timeStamp": _now(),
                                                   q("xsi:schemaLocation"): f"{NS['wfs']} http://schemas.opengis.net/wfs/2.0/wfs.xsd "
                                                   f"{NS['dbx']} {public_base_url(request)}/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=DescribeFeatureType&TYPENAMES={PREFIX}:{layer.name}"})
    for i, r in enumerate(rows):
        record = dict(zip(props, r[:-1]))
        fid = f"{layer.name}.{record.get(layer.id_column) if layer.id_column else start + i}"
        member = ET.SubElement(root, q("wfs:member"))
        feat = ET.SubElement(member, f"{{{NS['dbx']}}}{layer.name}", {q("gml:id"): _safe_id(fid)})
        if r[-1]:
            geom_holder = ET.SubElement(feat, f"{{{NS['dbx']}}}{layer.geometry_column}")
            _gml_geometry(geom_holder, json.loads(r[-1]), swap, _safe_id(fid) + ".geom")
        for k, v in record.items():
            text = _gml_value(v)
            el = ET.SubElement(feat, f"{{{NS['dbx']}}}{k}")
            if text is None:
                el.set(q("xsi:nil"), "true")
            else:
                el.text = text
    return Response(ET.tostring(root, encoding="utf-8", xml_declaration=True),
                    media_type="application/gml+xml; version=3.2")


def _safe_id(value: str) -> str:
    """gml:id must be an XML NCName."""
    s = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(value))
    return s if re.match(r"[A-Za-z_]", s) else "f" + s


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def handle(request: Request, layers: Dict[str, FeatureLayer], token: str) -> Response:
    params = {k.lower(): v for k, v in request.query_params.items()}
    try:
        if params.get("service", "WFS").upper() != "WFS":
            raise WfsError("InvalidParameterValue", "SERVICE must be WFS", locator="SERVICE")
        req = params.get("request", "GetCapabilities").lower()
        if req == "getcapabilities":
            return get_capabilities(request, layers, token)
        if req == "describefeaturetype":
            return describe_feature_type(layers, params, token)
        if req == "getfeature":
            return get_feature(request, layers, params, token)
        raise WfsError("OperationNotSupported", f"{params.get('request')} is not supported", locator="REQUEST")
    except WfsError as err:
        return exception_report(err)
    except Exception as exc:  # surface warehouse/permission errors as OGC exceptions
        msg = " | ".join(filter(None, [str(exc), str(getattr(exc, "context", "") or ""), str(exc.__cause__ or "")]))
        status = 403 if "PERMISSION" in msg.upper() or "403" in msg else 500
        return exception_report(WfsError("OperationProcessingFailed", msg[:500], status))
