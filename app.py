import base64
import io
import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
import rasterio
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from PIL import Image
from pydantic import BaseModel
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform_bounds
from xml.etree import ElementTree as ET

APP_TITLE = "Databricks WMS Server"
WMS_VERSION = "1.3.0"

# If WMS_PAT/WMS_PATS is set, validate tokens against this list
# If not set, accept any token (for OBO mode with User Authorization enabled)
VALIDATE_PATS = bool(os.environ.get("WMS_PAT") or os.environ.get("WMS_PATS"))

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


def get_layers_config_path() -> str:
    return os.path.join(os.path.dirname(__file__), "layers.json")


def load_layers_from_env_or_file() -> Dict[str, LayerConfig]:
    raw = os.environ.get("WMS_LAYERS_JSON")
    if raw:
        data = json.loads(raw)
    else:
        config_path = get_layers_config_path()
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            data = []
    layers = {}
    for item in data:
        layer = LayerConfig(**item)
        layers[layer.name] = layer
    return layers


def save_layers_to_file(layers: Dict[str, LayerConfig]) -> None:
    config_path = get_layers_config_path()
    data = []
    for layer in layers.values():
        layer_dict = asdict(layer)
        layer_dict = {k: v for k, v in layer_dict.items() if v is not None and v != []}
        data.append(layer_dict)
    with open(config_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)


class LayerInput(BaseModel):
    name: str
    title: str
    path: str
    crs: Optional[str] = None
    supported_crs: Optional[str] = None
    bands: Optional[str] = None


def get_user_token(request: Request) -> tuple[Optional[str], str]:
    """
    Extract user's token and return (token, source).
    Source is: 'query', 'bearer', 'basic', 'oauth', or 'none'
    """
    # Priority 1: Query param (explicit override - for testing/QGIS)
    query_token = request.query_params.get("token", "")
    if query_token:
        return query_token, "query"
    
    # Priority 2: Authorization header (Bearer or Basic - for QGIS/curl)
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip(), "bearer"
    elif auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            return decoded.split(":", 1)[0], "basic"
        except Exception:
            pass
    
    # Priority 3: OAuth token from Databricks Apps (browser access)
    oauth_token = request.headers.get("x-forwarded-access-token", "")
    if oauth_token:
        return oauth_token, "oauth"
    
    return "", "none"


def is_jwt_token(token: str) -> bool:
    """Check if token looks like a JWT (starts with eyJ which is base64 for '{"')."""
    return token.startswith("eyJ") and len(token) > 100


def ensure_auth(request: Request) -> str:
    """
    Extract and validate user's token.
    
    Accepts tokens from multiple sources (in order of priority):
    1. ?token= query parameter
    2. Authorization: Bearer header
    3. Authorization: Basic header (username = token, for QGIS)
    4. x-forwarded-access-token header (Databricks OAuth - browser access)
    
    Validation logic:
    - OAuth tokens (from gateway): Always accepted
    - JWT tokens (from any source): Always accepted (came from OAuth flow)
    - PAT tokens: Validated against WMS_PAT if set
    """
    token, source = get_user_token(request)
    
    if not token:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Use Basic auth (username=PAT), Bearer token, or ?token= parameter."
        )
    
    # OAuth tokens from Databricks gateway are pre-authenticated - always accept
    if source == "oauth":
        return token
    
    # JWT tokens (even from query param) are from OAuth flow - always accept
    # This handles the case where OAuth token is passed through form submissions
    if is_jwt_token(token):
        return token
    
    # For PAT tokens, validate against WMS_PAT if configured
    if VALIDATE_PATS:
        allowed_raw = os.environ.get("WMS_PATS") or os.environ.get("WMS_PAT") or ""
        allowed = {t.strip() for t in allowed_raw.split(",") if t.strip()}
        if token not in allowed:
            raise HTTPException(status_code=401, detail="Invalid token")
    
    return token


def get_workspace_url() -> str:
    """Get Databricks workspace URL from environment."""
    # Databricks Apps set DATABRICKS_HOST
    host = os.environ.get("DATABRICKS_HOST", "")
    if host:
        if not host.startswith("https://"):
            host = f"https://{host}"
        return host.rstrip("/")
    # Fallback for local dev
    return os.environ.get("WMS_WORKSPACE_URL", "").rstrip("/")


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
            pass  # Direct access failed, try HTTP API
    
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


def parse_bbox(raw: str, crs: str) -> Tuple[float, float, float, float]:
    """
    Parse BBOX parameter according to WMS 1.3.0 spec.
    
    For EPSG:4326 in WMS 1.3.0, the axis order is latitude,longitude (Y,X).
    However, many clients (including QGIS) send longitude,latitude (X,Y).
    
    This function detects the order by checking if the first value is a valid latitude.
    """
    parts = [float(p) for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError("BBOX must have 4 comma-separated values")
    
    # For EPSG:4326, detect if bbox is in lon,lat (X,Y) or lat,lon (Y,X) order
    if crs.upper() == "EPSG:4326":
        # If first value is outside valid latitude range (-90 to 90), assume lon,lat order
        if abs(parts[0]) > 90:
            # Client sent lon,lat order (common but non-standard for WMS 1.3.0)
            minx, miny, maxx, maxy = parts[0], parts[1], parts[2], parts[3]
        else:
            # Client sent lat,lon order (correct for WMS 1.3.0 EPSG:4326)
            # Swap to internal lon,lat representation
            minx, miny, maxx, maxy = parts[1], parts[0], parts[3], parts[2]
    else:
        # For other CRS, use standard X,Y order
        minx, miny, maxx, maxy = parts
    
    return minx, miny, maxx, maxy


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
        # Set defaults if can't read
        if not layer.crs:
            layer.crs = "EPSG:4326"
        if not layer.bbox:
            layer.bbox = [-180, -90, 180, 90]
    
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
    ET.register_namespace("", ns_wms)
    ET.register_namespace("xlink", ns_xlink)

    root = ET.Element(
        "WMS_Capabilities",
        attrib={"version": WMS_VERSION},
    )
    service = ET.SubElement(root, "Service")
    ET.SubElement(service, "Name").text = "WMS"
    ET.SubElement(service, "Title").text = APP_TITLE
    ET.SubElement(service, "Abstract").text = "Databricks-hosted WMS middleware for UC Volumes"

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
        attrib={f"{{{ns_xlink}}}href": str(request.base_url) + "wms"},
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
        attrib={f"{{{ns_xlink}}}href": str(request.base_url) + "wms"},
    )
    online_resource_caps.set("type", "simple")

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
            if layer.crs:
                ET.SubElement(
                    layer_el,
                    "BoundingBox",
                    attrib={
                        "CRS": layer.crs,
                        "minx": str(bbox[0]),
                        "miny": str(bbox[1]),
                        "maxx": str(bbox[2]),
                        "maxy": str(bbox[3]),
                    },
                )
            if layer.crs and layer.crs.upper() != "EPSG:4326":
                try:
                    geo_bounds = transform_bounds(
                        layer.crs,
                        "EPSG:4326",
                        bbox[0],
                        bbox[1],
                        bbox[2],
                        bbox[3],
                        densify_pts=21,
                    )
                    geo = ET.SubElement(layer_el, "EX_GeographicBoundingBox")
                    ET.SubElement(geo, "westBoundLongitude").text = str(geo_bounds[0])
                    ET.SubElement(geo, "southBoundLatitude").text = str(geo_bounds[1])
                    ET.SubElement(geo, "eastBoundLongitude").text = str(geo_bounds[2])
                    ET.SubElement(geo, "northBoundLatitude").text = str(geo_bounds[3])
                except Exception:
                    pass

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


layers_registry: Dict[str, LayerConfig] = {}


def create_app() -> FastAPI:
    global layers_registry
    layers_registry = load_layers_from_env_or_file()
    return FastAPI(title=APP_TITLE)


app = create_app()


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.get("/test-file-access")
def test_file_access(request: Request, path: str = "/Volumes/danny_catalog/wms_dev/cogs/ga_ls_landcover_class_cyear_3_mosaic_2024--P1Y_level3.tif"):
    """Test different file access methods and show raster properties."""
    token, source = get_user_token(request)
    results = {
        "path": path,
        "token_source": source,
        "token_length": str(len(token)) if token else "0",
    }
    
    # Test 1: Direct file access
    try:
        with rasterio.open(path) as src:
            results["direct_access"] = f"SUCCESS - {src.count} bands, {src.width}x{src.height}"
    except Exception as e:
        results["direct_access"] = f"FAILED - {type(e).__name__}: {str(e)[:100]}"
    
    # Test 2: HTTP API access with detailed info
    url = volume_path_to_url(path)
    results["http_url"] = url
    
    if url.startswith("https://") and token:
        try:
            gdal_env = get_gdal_env_for_token(token)
            with rasterio.Env(**gdal_env):
                with rasterio.open(f"/vsicurl/{url}") as src:
                    results["http_access"] = "SUCCESS"
                    results["bands"] = src.count
                    results["size"] = f"{src.width}x{src.height}"
                    results["dtype"] = str(src.dtypes[0])
                    results["crs"] = str(src.crs)
                    results["nodata"] = str(src.nodata)
                    
                    # Read a small sample to check value range
                    window = rasterio.windows.Window(0, 0, min(100, src.width), min(100, src.height))
                    sample = src.read(1, window=window)
                    valid_data = sample[sample != src.nodata] if src.nodata is not None else sample
                    
                    if len(valid_data) > 0:
                        results["sample_min"] = float(np.nanmin(valid_data))
                        results["sample_max"] = float(np.nanmax(valid_data))
                        results["sample_mean"] = float(np.nanmean(valid_data))
                        results["sample_unique_count"] = len(np.unique(valid_data))
                    else:
                        results["sample_info"] = "All NoData in sample"
                    
                    # Check for colormap
                    try:
                        cmap = src.colormap(1)
                        results["has_colormap"] = "yes" if cmap else "no"
                    except:
                        results["has_colormap"] = "no"
                        
        except Exception as e:
            results["http_access"] = f"FAILED - {type(e).__name__}: {str(e)[:100]}"
    else:
        results["http_access"] = "SKIPPED - no URL or token"
    
    return results


@app.get("/debug")
def debug_info(request: Request):
    """Debug endpoint (no auth required) to check server configuration."""
    # Check PAT configuration
    pat_env = os.environ.get("WMS_PAT", "")
    pats_env = os.environ.get("WMS_PATS", "")
    
    # Get token and source
    token_from_request, token_source = get_user_token(request)
    
    # Check workspace URL configuration
    workspace_url = get_workspace_url()
    
    # Example volume path conversion
    example_path = "/Volumes/test/schema/vol/file.tif"
    example_url = volume_path_to_url(example_path)
    
    # Check if provided token would match (only relevant for non-oauth)
    allowed_raw = pats_env or pat_env or ""
    allowed = {t.strip() for t in allowed_raw.split(",") if t.strip()}
    would_be_validated = token_source not in ("oauth", "none")
    would_pass = token_from_request in allowed if (would_be_validated and allowed) else True
    
    return {
        "status": "running",
        "databricks_host": os.environ.get("DATABRICKS_HOST", "(not set)"),
        "workspace_url": workspace_url or "(empty)",
        "example_volume_url": example_url,
        "wms_pat_set": "yes" if pat_env else "no",
        "token_provided": "yes" if token_from_request else "no",
        "token_source": token_source,
        "token_length": str(len(token_from_request)) if token_from_request else "0",
        "token_first10": token_from_request[:10] if token_from_request else "(empty)",
        "is_jwt": "yes" if is_jwt_token(token_from_request) else "no",
    }


ADMIN_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>WMS Admin - Layer Management</title>
    <style>
        :root {{
            --bg: #0f1419;
            --surface: #1a1f26;
            --border: #2d3640;
            --text: #e6edf3;
            --text-muted: #8b949e;
            --accent: #58a6ff;
            --accent-hover: #79b8ff;
            --danger: #f85149;
            --success: #3fb950;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            font-family: 'SF Mono', 'Cascadia Code', 'Fira Code', monospace;
            background: var(--bg);
            color: var(--text);
            min-height: 100vh;
            padding: 2rem;
        }}
        .container {{ max-width: 900px; margin: 0 auto; }}
        h1 {{
            font-size: 1.5rem;
            font-weight: 600;
            margin-bottom: 0.5rem;
            color: var(--accent);
        }}
        .subtitle {{
            color: var(--text-muted);
            font-size: 0.875rem;
            margin-bottom: 2rem;
        }}
        .card {{
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 1.5rem;
            margin-bottom: 1.5rem;
        }}
        .card h2 {{
            font-size: 1rem;
            font-weight: 500;
            margin-bottom: 1rem;
            color: var(--text);
        }}
        .form-row {{
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 1rem;
            margin-bottom: 1rem;
        }}
        .form-row.full {{ grid-template-columns: 1fr; }}
        .form-group {{ display: flex; flex-direction: column; gap: 0.375rem; }}
        label {{
            font-size: 0.75rem;
            color: var(--text-muted);
            text-transform: uppercase;
            letter-spacing: 0.05em;
        }}
        input[type="text"] {{
            background: var(--bg);
            border: 1px solid var(--border);
            border-radius: 4px;
            padding: 0.625rem 0.75rem;
            color: var(--text);
            font-family: inherit;
            font-size: 0.875rem;
            transition: border-color 0.15s;
        }}
        input[type="text"]:focus {{
            outline: none;
            border-color: var(--accent);
        }}
        input[type="text"]::placeholder {{ color: var(--text-muted); }}
        .btn {{
            display: inline-flex;
            align-items: center;
            gap: 0.5rem;
            padding: 0.625rem 1rem;
            border: none;
            border-radius: 4px;
            font-family: inherit;
            font-size: 0.875rem;
            font-weight: 500;
            cursor: pointer;
            transition: all 0.15s;
        }}
        .btn-primary {{
            background: var(--accent);
            color: var(--bg);
        }}
        .btn-primary:hover {{ background: var(--accent-hover); }}
        .btn-danger {{
            background: transparent;
            color: var(--danger);
            border: 1px solid var(--danger);
            padding: 0.375rem 0.75rem;
            font-size: 0.75rem;
        }}
        .btn-danger:hover {{ background: var(--danger); color: white; }}
        .layers-list {{ display: flex; flex-direction: column; gap: 0.75rem; }}
        .layer-item {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 1rem;
            background: var(--bg);
            border: 1px solid var(--border);
            border-radius: 6px;
        }}
        .layer-info {{ flex: 1; }}
        .layer-name {{
            font-weight: 600;
            color: var(--text);
            margin-bottom: 0.25rem;
        }}
        .layer-path {{
            font-size: 0.75rem;
            color: var(--text-muted);
            word-break: break-all;
        }}
        .layer-meta {{
            font-size: 0.75rem;
            color: var(--accent);
            margin-top: 0.25rem;
        }}
        .empty-state {{
            text-align: center;
            padding: 2rem;
            color: var(--text-muted);
        }}
        .message {{
            padding: 0.75rem 1rem;
            border-radius: 4px;
            margin-bottom: 1rem;
            font-size: 0.875rem;
        }}
        .message.success {{ background: rgba(63, 185, 80, 0.15); color: var(--success); }}
        .message.error {{ background: rgba(248, 81, 73, 0.15); color: var(--danger); }}
        .hint {{
            font-size: 0.75rem;
            color: var(--text-muted);
            margin-top: 0.25rem;
        }}
        .wms-url {{
            background: var(--bg);
            padding: 0.75rem 1rem;
            border-radius: 4px;
            font-size: 0.875rem;
            word-break: break-all;
            border: 1px solid var(--border);
        }}
        .wms-url code {{ color: var(--accent); }}
        .token-section {{
            background: var(--bg);
            border: 1px solid var(--border);
            border-radius: 4px;
            padding: 0.75rem 1rem;
        }}
        .token-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 0.5rem;
        }}
        .token-header span {{
            font-size: 0.75rem;
            color: var(--text-muted);
            text-transform: uppercase;
            letter-spacing: 0.05em;
        }}
        .token-display {{
            display: flex;
            gap: 0.5rem;
            align-items: center;
        }}
        .token-value {{
            flex: 1;
            font-family: monospace;
            font-size: 0.75rem;
            color: var(--text-muted);
            background: var(--surface);
            padding: 0.5rem;
            border-radius: 4px;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }}
        .token-value.revealed {{
            white-space: normal;
            word-break: break-all;
        }}
        .btn-small {{
            padding: 0.375rem 0.625rem;
            font-size: 0.75rem;
            background: var(--surface);
            color: var(--text);
            border: 1px solid var(--border);
            border-radius: 4px;
            cursor: pointer;
            transition: all 0.15s;
        }}
        .btn-small:hover {{
            background: var(--border);
        }}
        .btn-small.copied {{
            background: var(--success);
            color: white;
            border-color: var(--success);
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>&#x1F5FA; WMS Layer Manager</h1>
        <p class="subtitle">Manage your Cloud Optimized GeoTIFF layers</p>
        
        {message}
        
        <div class="card">
            <h2>WMS Endpoint</h2>
            <div class="wms-url">
                <code>http://localhost:8080/wms</code>
            </div>
            <p class="hint" style="margin-top: 0.5rem;">Connect QGIS to the local proxy URL above (requires local_proxy.py running)</p>
        </div>
        
        <div class="card">
            <h2>Your Access Token (for QGIS/curl)</h2>
            <p class="hint" style="margin-bottom: 0.75rem;">Use this token for Basic auth (username) or Bearer header when connecting from QGIS or curl.</p>
            <div class="token-section">
                <div class="token-display">
                    <div class="token-value" id="tokenDisplay">{token_masked}</div>
                    <button type="button" class="btn-small" id="revealBtn" onclick="toggleReveal()">Show</button>
                    <button type="button" class="btn-small" id="copyBtn" onclick="copyToken()">Copy</button>
                </div>
            </div>
            <input type="hidden" id="tokenFull" value="{token}">
        </div>
        
        <div class="card">
            <h2>Add New Layer</h2>
            <form method="POST" action="/admin/layers?token={token}">
                <input type="hidden" name="token" value="{token}">
                <div class="form-row">
                    <div class="form-group">
                        <label for="name">Layer Name</label>
                        <input type="text" id="name" name="name" placeholder="my_layer" required>
                        <span class="hint">Unique identifier (no spaces)</span>
                    </div>
                    <div class="form-group">
                        <label for="title">Display Title</label>
                        <input type="text" id="title" name="title" placeholder="My GeoTIFF Layer" required>
                    </div>
                </div>
                <div class="form-row full">
                    <div class="form-group">
                        <label for="path">UC Volume Path</label>
                        <input type="text" id="path" name="path" placeholder="/Volumes/catalog/schema/volume/file.tif" required>
                        <span class="hint">Full path to COG in Unity Catalog Volume</span>
                    </div>
                </div>
                <div class="form-row">
                    <div class="form-group">
                        <label for="crs">CRS (optional)</label>
                        <input type="text" id="crs" name="crs" placeholder="EPSG:4326">
                        <span class="hint">Leave empty to auto-detect</span>
                    </div>
                    <div class="form-group">
                        <label for="bands">Bands (optional)</label>
                        <input type="text" id="bands" name="bands" placeholder="1,2,3">
                        <span class="hint">Comma-separated band indices</span>
                    </div>
                </div>
                <div class="form-row full">
                    <div class="form-group">
                        <label for="supported_crs">Supported CRS (optional)</label>
                        <input type="text" id="supported_crs" name="supported_crs" placeholder="EPSG:4326,EPSG:3857">
                        <span class="hint">Comma-separated list of supported projections</span>
                    </div>
                </div>
                <button type="submit" class="btn btn-primary">+ Add Layer</button>
            </form>
        </div>
        
        <div class="card">
            <h2>Current Layers ({layer_count})</h2>
            <div class="layers-list">
                {layers_html}
            </div>
        </div>
    </div>
    <script>
        const tokenFull = document.getElementById('tokenFull').value;
        const tokenMasked = tokenFull ? tokenFull.substring(0, 10) + '...' + tokenFull.substring(tokenFull.length - 4) : '(no token)';
        let revealed = false;
        
        function toggleReveal() {{
            const display = document.getElementById('tokenDisplay');
            const btn = document.getElementById('revealBtn');
            revealed = !revealed;
            if (revealed) {{
                display.textContent = tokenFull;
                display.classList.add('revealed');
                btn.textContent = 'Hide';
            }} else {{
                display.textContent = tokenMasked;
                display.classList.remove('revealed');
                btn.textContent = 'Show';
            }}
        }}
        
        function copyToken() {{
            const btn = document.getElementById('copyBtn');
            navigator.clipboard.writeText(tokenFull).then(() => {{
                btn.textContent = 'Copied!';
                btn.classList.add('copied');
                setTimeout(() => {{
                    btn.textContent = 'Copy';
                    btn.classList.remove('copied');
                }}, 2000);
            }}).catch(() => {{
                // Fallback for older browsers
                const textarea = document.createElement('textarea');
                textarea.value = tokenFull;
                document.body.appendChild(textarea);
                textarea.select();
                document.execCommand('copy');
                document.body.removeChild(textarea);
                btn.textContent = 'Copied!';
                btn.classList.add('copied');
                setTimeout(() => {{
                    btn.textContent = 'Copy';
                    btn.classList.remove('copied');
                }}, 2000);
            }});
        }}
    </script>
</body>
</html>
"""


def render_admin_html(request: Request, message: str = "", token: str = "") -> str:
    global layers_registry
    base_url = str(request.base_url)
    
    if layers_registry:
        layers_html_parts = []
        for layer in layers_registry.values():
            crs_info = layer.crs or "auto-detect"
            bands_info = ",".join(map(str, layer.bands)) if layer.bands else "auto"
            layers_html_parts.append(f"""
                <div class="layer-item">
                    <div class="layer-info">
                        <div class="layer-name">{layer.name}</div>
                        <div class="layer-path">{layer.path}</div>
                        <div class="layer-meta">CRS: {crs_info} | Bands: {bands_info}</div>
                    </div>
                    <form method="POST" action="/admin/layers/{layer.name}/delete?token={token}" style="margin:0;">
                        <input type="hidden" name="token" value="{token}">
                        <button type="submit" class="btn btn-danger">Delete</button>
                    </form>
                </div>
            """)
        layers_html = "".join(layers_html_parts)
    else:
        layers_html = '<div class="empty-state">No layers configured. Add one above!</div>'
    
    message_html = ""
    if message:
        msg_class = "success" if "success" in message.lower() or "added" in message.lower() or "deleted" in message.lower() else "error"
        message_html = f'<div class="message {msg_class}">{message}</div>'
    
    # Create masked token for display
    if token and len(token) > 14:
        token_masked = token[:10] + "..." + token[-4:]
    elif token:
        token_masked = token[:4] + "..."
    else:
        token_masked = "(no token available)"
    
    return ADMIN_HTML.format(
        base_url=base_url,
        message=message_html,
        layers_html=layers_html,
        layer_count=len(layers_registry),
        token=token,
        token_masked=token_masked,
    )


@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, token_from_auth: str = Depends(ensure_auth), msg: str = "", token: str = "") -> HTMLResponse:
    # Use token from query param if provided, otherwise from auth
    effective_token = token or request.query_params.get("token", "") or token_from_auth
    return HTMLResponse(content=render_admin_html(request, msg, effective_token))


@app.post("/admin/layers")
def add_layer(
    request: Request,
    _: str = Depends(ensure_auth),
    name: str = Form(...),
    title: str = Form(...),
    path: str = Form(...),
    crs: str = Form(""),
    supported_crs: str = Form(""),
    bands: str = Form(""),
    token: str = Form(""),
) -> RedirectResponse:
    global layers_registry
    
    name = name.strip().replace(" ", "_")
    if name in layers_registry:
        return RedirectResponse(url=f"/admin?msg=Layer '{name}' already exists&token={token}", status_code=303)
    
    layer = LayerConfig(
        name=name,
        title=title.strip(),
        path=path.strip(),
        crs=crs.strip() if crs.strip() else None,
        supported_crs=[c.strip() for c in supported_crs.split(",") if c.strip()] if supported_crs.strip() else None,
        bands=[int(b.strip()) for b in bands.split(",") if b.strip()] if bands.strip() else None,
    )
    
    layers_registry[name] = layer
    save_layers_to_file(layers_registry)
    
    return RedirectResponse(url=f"/admin?msg=Layer '{name}' added successfully!&token={token}", status_code=303)


@app.post("/admin/layers/{layer_name}/delete")
def delete_layer(
    request: Request,
    layer_name: str,
    _: str = Depends(ensure_auth),
    token: str = Form(""),
) -> RedirectResponse:
    global layers_registry
    
    if layer_name not in layers_registry:
        return RedirectResponse(url=f"/admin?msg=Layer '{layer_name}' not found&token={token}", status_code=303)
    
    del layers_registry[layer_name]
    save_layers_to_file(layers_registry)
    
    return RedirectResponse(url=f"/admin?msg=Layer '{layer_name}' deleted&token={token}", status_code=303)


@app.get("/admin/layers", response_class=Response)
def list_layers_api(_: str = Depends(ensure_auth)) -> Response:
    global layers_registry
    data = [asdict(layer) for layer in layers_registry.values()]
    return Response(content=json.dumps(data, indent=2), media_type="application/json")


@app.get("/layer-extent/{layer_name}")
def get_layer_extent(layer_name: str, token: str = Depends(ensure_auth)) -> Response:
    """Get the geographic extent of a layer in EPSG:4326"""
    if layer_name not in layers_registry:
        raise HTTPException(status_code=404, detail=f"Layer {layer_name} not found")
    
    layer = layers_registry[layer_name]
    file_path, gdal_env = get_raster_path_and_env(layer.path, token)
    
    try:
        with rasterio.Env(**(gdal_env or {})):
            with rasterio.open(file_path) as src:
                bounds = src.bounds
                src_crs = src.crs
                
                # Transform to EPSG:4326 if needed
                if src_crs and src_crs.to_string() != "EPSG:4326":
                    bounds_4326 = transform_bounds(src_crs, "EPSG:4326", *bounds)
                else:
                    bounds_4326 = bounds
                
                result = {
                    "layer": layer_name,
                    "source_crs": src_crs.to_string() if src_crs else "unknown",
                    "source_bounds": {
                        "minx": bounds.left,
                        "miny": bounds.bottom,
                        "maxx": bounds.right,
                        "maxy": bounds.top,
                    },
                    "epsg4326_bounds": {
                        "minx": bounds_4326[0],
                        "miny": bounds_4326[1],
                        "maxx": bounds_4326[2],
                        "maxy": bounds_4326[3],
                    },
                    "wms_bbox_string": f"{bounds_4326[0]},{bounds_4326[1]},{bounds_4326[2]},{bounds_4326[3]}",
                }
                return Response(content=json.dumps(result, indent=2), media_type="application/json")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read layer extent: {exc}")


@app.get("/wms")
def wms_endpoint(request: Request, token: str = Depends(ensure_auth)) -> Response:
    params = {k.lower(): v for k, v in request.query_params.items()}
    service = params.get("service", "wms").upper()
    request_type = params.get("request", "").lower()

    if service != "WMS":
        return wms_error("InvalidParameterValue", "SERVICE must be WMS")

    if request_type == "getcapabilities":
        xml_body = build_capabilities_xml(request, layers_registry, token)
        return Response(content=xml_body, media_type="text/xml")

    if request_type != "getmap":
        return wms_error("OperationNotSupported", "Only GetCapabilities and GetMap are supported")

    layers_param = params.get("layers")
    if not layers_param:
        return wms_error("MissingParameterValue", "LAYERS is required")
    layer_name = layers_param.split(",")[0]
    if layer_name not in layers_registry:
        return wms_error("LayerNotDefined", f"Layer {layer_name} not found")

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
        minx, miny, maxx, maxy = parse_bbox(bbox_raw, crs)
    except Exception as exc:
        return wms_error("InvalidParameterValue", str(exc))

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
                    # Calculate request resolution
                    request_res_x = (maxx - minx) / width
                    request_res_y = (maxy - miny) / height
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


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("DATABRICKS_APP_PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)

