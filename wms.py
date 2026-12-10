"""WMS 1.3.0 for raster layers (Cloud Optimised GeoTIFFs in Unity Catalog Volumes).

Rasters are read through the Files API with the signed-in user's own token, so
Volume permissions apply. Reprojection, overview selection and contrast
stretching are unchanged from v1.
"""

import io
import os
import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET  # nosec B405 - only builds XML responses, never parses client XML

import numpy as np
import rasterio
from fastapi import Request
from fastapi.responses import Response
from PIL import Image
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds

from ows_common import public_base_url, workspace_host

APP_TITLE = "Databricks WMS"
WMS_VERSION = "1.3.0"
MAX_SIZE = int(os.environ.get("WMS_MAX_SIZE", "4096"))   # largest WIDTH/HEIGHT a GetMap may ask for
DEFAULT_ALLOWED_FORMATS = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/jpg": "JPEG",
}


@dataclass
class LayerConfig:
    name: str
    title: str
    path: str
    crs: Optional[str] = None
    bbox: Optional[List[float]] = None
    styles: List[str] = field(default_factory=list)
    supported_crs: Optional[List[str]] = None
    bands: Optional[List[int]] = None


def get_workspace_url() -> str:
    """Get Databricks workspace URL from environment."""
    host = workspace_host()
    return f"https://{host}" if host else ""


def volume_path_to_url(path: str) -> str:
    """Convert /Volumes/catalog/schema/volume/file.tif to Databricks Files API URL."""
    # Match /Volumes/catalog/schema/volume/path/to/file
    match = re.match(r"^/Volumes/(.+)$", path)
    if match:
        workspace_url = get_workspace_url()
        if workspace_url:
            return f"{workspace_url}/api/2.0/fs/files/Volumes/{match.group(1)}"
    return path


def get_gdal_env_for_token(token: str) -> dict:
    """Get GDAL environment variables for HTTP access with token."""
    return {
        "GDAL_HTTP_HEADERS": f"Authorization: Bearer {token}",
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff,.TIF,.TIFF",
        "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
        "GDAL_HTTP_MULTIPLEX": "YES",
        "GDAL_HTTP_VERSION": "2",
        # Enable overview usage
        "GDAL_FORCE_CACHING": "YES",
        "VSI_CACHE": "TRUE",
        "VSI_CACHE_SIZE": "100000000",  # 100MB cache
    }


def get_raster_path_and_env(path: str, token: Optional[str] = None) -> tuple[str, Optional[dict]]:
    """
    Get the path to open and optional GDAL env config.
    
    Returns: (path_to_open, gdal_env_dict or None)
    - For direct access: (original_path, None)
    - For HTTP access: (/vsicurl/url, gdal_env_dict)
    """
    # Method 1: Try direct file access first (works in Databricks runtime)
    if path.startswith("/Volumes/"):
        try:
            # Test if direct access works
            with rasterio.open(path) as test:
                pass
            return path, None
        except Exception:
            pass  # nosec B110 - direct /Volumes access isn't available on Apps: fall back to the Files API
    
    # Method 2: Use HTTP API with token
    url = volume_path_to_url(path)
    
    if url.startswith("https://") and token:
        gdal_env = get_gdal_env_for_token(token)
        return f"/vsicurl/{url}", gdal_env
    else:
        return path, None


def wms_error(code: str, message: str, http_status: int = 400) -> Response:
    root = ET.Element("ServiceExceptionReport", version=WMS_VERSION)
    exc = ET.SubElement(root, "ServiceException", code=code)
    exc.text = message
    xml_body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return Response(content=xml_body, media_type="application/xml", status_code=http_status)


def parse_bbox(raw: str, crs: str, lat_first: bool = False) -> Tuple[float, float, float, float]:
    """
    Parse BBOX into lon/lat (X,Y) order.

    WMS 1.3.0 with EPSG:4326 sends latitude first (lat_first=True); WMS 1.1.1 (SRS) sends
    longitude first. A value outside +-90 can't be a latitude, so a 1.3.0 client that sends
    lon,lat anyway is still read correctly.
    """
    parts = [float(p) for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError("BBOX must have 4 comma-separated values")
    if crs.upper() == "EPSG:4326" and lat_first and abs(parts[0]) <= 90 and abs(parts[2]) <= 90:
        return parts[1], parts[0], parts[3], parts[2]
    return parts[0], parts[1], parts[2], parts[3]


def get_layer_metadata(layer: LayerConfig, token: Optional[str] = None) -> LayerConfig:
    if layer.crs and layer.bbox:
        return layer
    
    file_path, gdal_env = get_raster_path_and_env(layer.path, token)
    
    try:
        if gdal_env:
            with rasterio.Env(**gdal_env):
                with rasterio.open(file_path) as src:
                    if not layer.crs and src.crs:
                        layer.crs = src.crs.to_string()
                    if not layer.bbox:
                        bounds = src.bounds
                        layer.bbox = [bounds.left, bounds.bottom, bounds.right, bounds.top]
        else:
            with rasterio.open(file_path) as src:
                if not layer.crs and src.crs:
                    layer.crs = src.crs.to_string()
                if not layer.bbox:
                    bounds = src.bounds
                    layer.bbox = [bounds.left, bounds.bottom, bounds.right, bounds.top]
    except Exception as e:
        print(f"[WARNING] Failed to read metadata for {layer.path}: {e}")
        # This caller can't read the file: defaults for their response only. The shared
        # layer (and what an admin save writes back) keeps its real metadata.
        return replace(layer, crs=layer.crs or "EPSG:4326", bbox=layer.bbox or [-180, -90, 180, 90])

    return layer


def get_supported_crs(layer: LayerConfig, token: Optional[str] = None) -> List[str]:
    if layer.supported_crs:
        return layer.supported_crs
    layer = get_layer_metadata(layer, token)
    # Return native CRS plus common web CRS for reprojection support
    crs_list = []
    if layer.crs:
        crs_list.append(layer.crs)
    # Add common CRS that WarpedVRT can reproject to
    for common_crs in ["EPSG:4326", "EPSG:3857", "CRS:84"]:
        if common_crs not in crs_list:
            crs_list.append(common_crs)
    return crs_list


def render_image(
    data: np.ndarray,
    mask: Optional[np.ndarray],
    output_format: str,
    transparent: bool,
) -> bytes:
    if output_format == "JPEG":
        transparent = False          # JPEG has no alpha channel: WMS says ignore TRANSPARENT
    if data.ndim == 2:
        data = data[np.newaxis, :, :]

    bands = data.shape[0]
    if bands not in (1, 3, 4):
        raise ValueError("Only 1, 3, or 4 bands are supported")

    # Apply contrast stretching for better visualization
    data = data.astype(np.float32)
    
    # Use 2nd and 98th percentile for robust contrast stretching
    vmin = np.nanpercentile(data, 2)
    vmax = np.nanpercentile(data, 98)
    
    if vmax == vmin:
        vmax = vmin + 1.0
    
    # Scale to 0-255 range
    scaled = (data - vmin) / (vmax - vmin)
    scaled = np.clip(scaled * 255.0, 0, 255).astype(np.uint8)

    if bands == 1:
        img_array = scaled[0]
        mode = "L"
    else:
        img_array = np.transpose(scaled[:3], (1, 2, 0))
        mode = "RGB"

    if transparent:
        if mask is None:
            alpha = np.full(img_array.shape[:2], 255, dtype=np.uint8)
        else:
            alpha = np.where(mask, 0, 255).astype(np.uint8)
        if mode == "L":
            img_array = np.stack([img_array, alpha], axis=-1)
            mode = "LA"
        else:
            img_array = np.dstack([img_array, alpha])
            mode = "RGBA"

    image = Image.fromarray(img_array, mode=mode)
    output = io.BytesIO()
    image.save(output, format=output_format)
    return output.getvalue()


def build_capabilities_xml(request: Request, layers: Dict[str, LayerConfig], token: Optional[str] = None) -> bytes:
    ns_wms = "http://www.opengis.net/wms"
    ns_xlink = "http://www.w3.org/1999/xlink"
    ET.register_namespace("xlink", ns_xlink)

    # Unqualified elements in the default WMS namespace, as WMS 1.3.0 clients (OWSLib) expect
    root = ET.Element(
        "WMS_Capabilities",
        attrib={"version": WMS_VERSION, "xmlns": ns_wms},
    )
    service = ET.SubElement(root, "Service")
    ET.SubElement(service, "Name").text = "WMS"
    ET.SubElement(service, "Title").text = APP_TITLE
    ET.SubElement(service, "Abstract").text = "Rasters in Unity Catalog Volumes, read as the signed-in user"
    ET.SubElement(service, "LayerLimit").text = "1"
    ET.SubElement(service, "MaxWidth").text = str(MAX_SIZE)
    ET.SubElement(service, "MaxHeight").text = str(MAX_SIZE)

    capability = ET.SubElement(root, "Capability")
    request_el = ET.SubElement(capability, "Request")

    get_map = ET.SubElement(request_el, "GetMap")
    for fmt in DEFAULT_ALLOWED_FORMATS.keys():
        ET.SubElement(get_map, "Format").text = fmt
    dcp = ET.SubElement(get_map, "DCPType")
    http = ET.SubElement(dcp, "HTTP")
    get_el = ET.SubElement(http, "Get")
    online_resource = ET.SubElement(
        get_el,
        "OnlineResource",
        attrib={f"{{{ns_xlink}}}href": public_base_url(request) + "/wms?"},
    )
    online_resource.set("type", "simple")

    get_caps = ET.SubElement(request_el, "GetCapabilities")
    ET.SubElement(get_caps, "Format").text = "text/xml"
    dcp_caps = ET.SubElement(get_caps, "DCPType")
    http_caps = ET.SubElement(dcp_caps, "HTTP")
    get_caps_el = ET.SubElement(http_caps, "Get")
    online_resource_caps = ET.SubElement(
        get_caps_el,
        "OnlineResource",
        attrib={f"{{{ns_xlink}}}href": public_base_url(request) + "/wms?"},
    )
    online_resource_caps.set("type", "simple")

    exception = ET.SubElement(capability, "Exception")
    ET.SubElement(exception, "Format").text = "XML"

    root_layer = ET.SubElement(capability, "Layer")
    ET.SubElement(root_layer, "Title").text = APP_TITLE

    for layer in layers.values():
        layer = get_layer_metadata(layer, token)
        layer_el = ET.SubElement(root_layer, "Layer")
        ET.SubElement(layer_el, "Name").text = layer.name
        ET.SubElement(layer_el, "Title").text = layer.title

        for crs in get_supported_crs(layer, token):
            ET.SubElement(layer_el, "CRS").text = crs

        if layer.bbox:
            bbox = layer.bbox
            native = (layer.crs or "EPSG:4326").upper()
            # Geographic extent (lon/lat). WMS 1.3.0 requires it on every layer, before BoundingBox
            if native in ("EPSG:4326", "CRS:84"):
                geo_bounds = tuple(bbox)
            else:
                try:
                    geo_bounds = transform_bounds(layer.crs, "EPSG:4326", *bbox, densify_pts=21)
                except Exception:
                    geo_bounds = None
            if geo_bounds:
                geo = ET.SubElement(layer_el, "EX_GeographicBoundingBox")
                ET.SubElement(geo, "westBoundLongitude").text = str(geo_bounds[0])
                ET.SubElement(geo, "eastBoundLongitude").text = str(geo_bounds[2])
                ET.SubElement(geo, "southBoundLatitude").text = str(geo_bounds[1])
                ET.SubElement(geo, "northBoundLatitude").text = str(geo_bounds[3])
                # CRS:84 is longitude-first
                ET.SubElement(layer_el, "BoundingBox", attrib={
                    "CRS": "CRS:84", "minx": str(geo_bounds[0]), "miny": str(geo_bounds[1]),
                    "maxx": str(geo_bounds[2]), "maxy": str(geo_bounds[3])})
                # EPSG:4326 in WMS 1.3.0 is latitude-first
                ET.SubElement(layer_el, "BoundingBox", attrib={
                    "CRS": "EPSG:4326", "minx": str(geo_bounds[1]), "miny": str(geo_bounds[0]),
                    "maxx": str(geo_bounds[3]), "maxy": str(geo_bounds[2])})
            if native not in ("EPSG:4326", "CRS:84"):
                ET.SubElement(layer_el, "BoundingBox", attrib={
                    "CRS": layer.crs, "minx": str(bbox[0]), "miny": str(bbox[1]),
                    "maxx": str(bbox[2]), "maxy": str(bbox[3])})

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def get_map(params: dict, layers_registry: Dict[str, LayerConfig], token: str) -> Response:
    layers_param = params.get("layers")
    if not layers_param:
        return wms_error("MissingParameterValue", "LAYERS is required")
    names = [n.strip() for n in layers_param.split(",")]
    missing = [n for n in names if n not in layers_registry]
    if missing:
        return wms_error("LayerNotDefined", f"Layer {missing[0]} not found")
    if len(names) > 1:
        return wms_error("OperationNotSupported", "One layer per GetMap (LayerLimit is 1)")
    layer_name = names[0]
    styles = [st.strip().lower() for st in (params.get("styles") or "").split(",")]
    if any(st not in ("", "default") for st in styles):
        return wms_error("StyleNotDefined", f"Style {params.get('styles')} is not defined for {layer_name}")

    layer = get_layer_metadata(layers_registry[layer_name], token)
    bbox_raw = params.get("bbox")
    crs = params.get("crs") or params.get("srs") or layer.crs
    width = params.get("width")
    height = params.get("height")
    fmt = params.get("format", "image/png").lower()
    transparent = params.get("transparent", "false").lower() in ("true", "1", "yes")

    if not bbox_raw or not width or not height or not crs:
        return wms_error("MissingParameterValue", "BBOX, CRS/SRS, WIDTH, HEIGHT are required")

    if fmt not in DEFAULT_ALLOWED_FORMATS:
        return wms_error("InvalidFormat", f"FORMAT {fmt} is not supported")

    if crs not in get_supported_crs(layer, token):
        return wms_error("InvalidCRS", f"CRS {crs} is not supported for this layer")

    try:
        width = int(width)
        height = int(height)
        version = params.get("version") or ("1.1.1" if params.get("srs") and not params.get("crs") else "1.3.0")
        minx, miny, maxx, maxy = parse_bbox(bbox_raw, crs, lat_first=not version.startswith("1.1"))
    except Exception as exc:
        return wms_error("InvalidParameterValue", str(exc))
    if not (0 < width <= MAX_SIZE and 0 < height <= MAX_SIZE):
        return wms_error("InvalidParameterValue", f"WIDTH and HEIGHT must be between 1 and {MAX_SIZE}")

    bands = layer.bands or []
    file_path, gdal_env = get_raster_path_and_env(layer.path, token)
    
    # CRS:84 is equivalent to EPSG:4326 but with lon,lat axis order
    target_crs = "EPSG:4326" if crs == "CRS:84" else crs
    
    try:
        with rasterio.Env(**(gdal_env or {})):
            with rasterio.open(file_path) as src:
                if not bands:
                    if src.count >= 3:
                        bands = [1, 2, 3]
                    else:
                        bands = [1]
                
                # Calculate best overview level for the requested resolution
                overview_level = None
                if src.overviews(bands[0]):
                    # Request resolution in the raster's own CRS (degrees vs metres must not be compared)
                    sminx, sminy, smaxx, smaxy = minx, miny, maxx, maxy
                    if src.crs and src.crs.to_string().upper() != str(target_crs).upper():
                        try:
                            sminx, sminy, smaxx, smaxy = transform_bounds(target_crs, src.crs, minx, miny, maxx, maxy,
                                                                          densify_pts=21)
                        except Exception:
                            pass  # nosec B110 - keep the request's own bounds if the transform fails
                    request_res_x = (smaxx - sminx) / width
                    request_res_y = (smaxy - sminy) / height
                    request_res = max(request_res_x, request_res_y)
                    
                    # Get native resolution
                    native_res = max(abs(src.transform.a), abs(src.transform.e))
                    
                    if native_res > 0:
                        # Find best overview (each level is typically 2x)
                        overviews = src.overviews(bands[0])
                        for i, ovr in enumerate(overviews):
                            ovr_res = native_res * ovr
                            if ovr_res <= request_res * 1.5:  # Allow some margin
                                overview_level = i
                
                resampling = Resampling.bilinear
                transform = from_bounds(minx, miny, maxx, maxy, width, height)
                
                # Open with overview level if beneficial
                if overview_level is not None:
                    with rasterio.open(file_path, overview_level=overview_level) as ovr_src:
                        with WarpedVRT(
                            ovr_src,
                            crs=target_crs,
                            transform=transform,
                            width=width,
                            height=height,
                            resampling=resampling,
                        ) as vrt:
                            data = vrt.read(indexes=bands, out_shape=(len(bands), height, width))
                            raw_mask = vrt.dataset_mask(out_shape=(height, width))
                else:
                    with WarpedVRT(
                        src,
                        crs=target_crs,
                        transform=transform,
                        width=width,
                        height=height,
                        resampling=resampling,
                    ) as vrt:
                        data = vrt.read(indexes=bands, out_shape=(len(bands), height, width))
                        raw_mask = vrt.dataset_mask(out_shape=(height, width))
                
                # Only apply mask if it has meaningful data
                if raw_mask is not None and np.any(raw_mask == 0):
                    mask = raw_mask == 0
                else:
                    mask = None
    except Exception as exc:
        return wms_error("InternalError", f"Failed to read raster: {exc}", http_status=500)

    try:
        image_bytes = render_image(data, mask, DEFAULT_ALLOWED_FORMATS[fmt], transparent)
    except Exception as exc:
        return wms_error("InternalError", str(exc), http_status=500)

    return Response(content=image_bytes, media_type=fmt)


def handle(request: Request, layers_registry: Dict[str, LayerConfig], token: str) -> Response:
    params = {k.lower(): v for k, v in request.query_params.items()}
    service = params.get("service", "wms").upper()
    request_type = params.get("request", "").lower()
    if service != "WMS":
        return wms_error("InvalidParameterValue", "SERVICE must be WMS")
    if request_type == "getcapabilities":
        return Response(content=build_capabilities_xml(request, layers_registry, token), media_type="text/xml")
    if request_type != "getmap":
        return wms_error("OperationNotSupported", "Only GetCapabilities and GetMap are supported")
    return get_map(params, layers_registry, token)
