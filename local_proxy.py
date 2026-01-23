#!/usr/bin/env python3
"""
Local WMS Proxy for Databricks Apps

This proxy runs locally and forwards WMS requests to your Databricks App,
adding the OAuth token automatically.

Usage:
    1. Start the proxy: python local_proxy.py
    2. Get your OAuth token from browser (see instructions)
    3. Set the token: curl -X POST "http://localhost:8080/set-token" -d "token=YOUR_TOKEN"
    4. Connect QGIS to: http://localhost:8080/wms

The proxy will forward all /wms requests to Databricks with your token.
"""

import os
import json
import webbrowser
from datetime import datetime
from typing import Optional

import requests
from fastapi import FastAPI, Request, Response, Form
from fastapi.responses import HTMLResponse, RedirectResponse
import uvicorn

# Configuration
DATABRICKS_APP_URL = os.environ.get(
    "DATABRICKS_APP_URL", 
    "https://wms-server-3176131046215612.aws.databricksapps.com"
)
LOCAL_PORT = int(os.environ.get("LOCAL_PORT", "8080"))

app = FastAPI(title="WMS Local Proxy")

# Store token in memory (could also use a file for persistence)
token_store = {
    "token": None,
    "set_at": None,
}


def get_token() -> Optional[str]:
    return token_store.get("token")


@app.get("/", response_class=HTMLResponse)
def home():
    token = get_token()
    token_status = "✅ Token is set" if token else "❌ No token set"
    token_preview = f"{token[:20]}...{token[-10:]}" if token and len(token) > 30 else "(none)"
    set_at = token_store.get("set_at", "never")
    
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>WMS Local Proxy</title>
        <style>
            body {{ font-family: -apple-system, sans-serif; max-width: 800px; margin: 40px auto; padding: 20px; background: #1a1a2e; color: #eee; }}
            h1 {{ color: #58a6ff; }}
            .card {{ background: #16213e; padding: 20px; border-radius: 8px; margin: 20px 0; }}
            .status {{ font-size: 1.2em; margin: 10px 0; }}
            code {{ background: #0f0f23; padding: 2px 8px; border-radius: 4px; }}
            pre {{ background: #0f0f23; padding: 15px; border-radius: 8px; overflow-x: auto; }}
            input[type="text"] {{ width: 100%; padding: 10px; margin: 10px 0; border-radius: 4px; border: 1px solid #333; background: #0f0f23; color: #eee; font-family: monospace; }}
            button {{ background: #58a6ff; color: #000; padding: 10px 20px; border: none; border-radius: 4px; cursor: pointer; font-weight: bold; }}
            button:hover {{ background: #79b8ff; }}
            .step {{ margin: 15px 0; padding-left: 20px; border-left: 3px solid #58a6ff; }}
            a {{ color: #58a6ff; }}
        </style>
    </head>
    <body>
        <h1>🗺️ WMS Local Proxy</h1>
        
        <div class="card">
            <div class="status">{token_status}</div>
            <div>Token preview: <code>{token_preview}</code></div>
            <div>Set at: {set_at}</div>
        </div>
        
        <div class="card">
            <h2>Step 1: Get Your OAuth Token</h2>
            <div class="step">
                <p>1. <a href="{DATABRICKS_APP_URL}/admin" target="_blank">Open Databricks App in browser</a> (login if needed)</p>
                <p>2. Open DevTools: <code>F12</code> or <code>Cmd+Option+I</code></p>
                <p>3. Go to <strong>Network</strong> tab</p>
                <p>4. Refresh the page</p>
                <p>5. Click any request → <strong>Headers</strong> → find <code>x-forwarded-access-token</code></p>
                <p>6. Copy the entire token value</p>
            </div>
        </div>
        
        <div class="card">
            <h2>Step 2: Set Token</h2>
            <form method="POST" action="/set-token">
                <input type="text" name="token" placeholder="Paste your OAuth token here (eyJ...)" />
                <button type="submit">Set Token</button>
            </form>
        </div>
        
        <div class="card">
            <h2>Step 3: Connect QGIS</h2>
            <div class="step">
                <p>WMS URL for QGIS: <code>http://localhost:{LOCAL_PORT}/wms</code></p>
                <p>No authentication needed in QGIS - the proxy handles it!</p>
            </div>
            <h3>Test URLs:</h3>
            <pre>
# Health check
curl http://localhost:{LOCAL_PORT}/health

# GetCapabilities
curl "http://localhost:{LOCAL_PORT}/wms?service=WMS&request=GetCapabilities"

# GetMap (download tile)
curl "http://localhost:{LOCAL_PORT}/wms?service=WMS&request=GetMap&layers=LandUse&crs=EPSG:4326&bbox=110,-45,155,-10&width=512&height=256&format=image/png" -o test.png
            </pre>
        </div>
        
        <div class="card">
            <h2>Proxy Status</h2>
            <p>Target: <code>{DATABRICKS_APP_URL}</code></p>
            <p>Local port: <code>{LOCAL_PORT}</code></p>
        </div>
    </body>
    </html>
    """


@app.post("/set-token")
def set_token(token: str = Form(...)):
    token_store["token"] = token.strip()
    token_store["set_at"] = datetime.now().isoformat()
    print(f"✅ Token set (length: {len(token_store['token'])})")
    return RedirectResponse(url="/", status_code=303)


@app.get("/health")
def health():
    return {
        "status": "running",
        "token_set": bool(get_token()),
        "target": DATABRICKS_APP_URL,
    }


@app.api_route("/wms", methods=["GET", "POST"])
async def proxy_wms(request: Request):
    """Proxy WMS requests to Databricks App with OAuth token."""
    token = get_token()
    
    if not token:
        return Response(
            content="No token set. Visit http://localhost:8080/ to set your OAuth token.",
            status_code=401,
            media_type="text/plain",
        )
    
    # Build target URL with query params
    target_url = f"{DATABRICKS_APP_URL}/wms"
    if request.query_params:
        target_url += f"?{request.query_params}"
    
    # Forward request with OAuth token
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": request.headers.get("Accept", "*/*"),
    }
    
    print(f"[PROXY] Forwarding to: {target_url}")
    print(f"[PROXY] Token length: {len(token)}, starts with: {token[:20]}...")
    
    try:
        if request.method == "GET":
            response = requests.get(target_url, headers=headers, timeout=600)
        else:
            body = await request.body()
            response = requests.post(target_url, headers=headers, data=body, timeout=600)
        
        print(f"[PROXY] Response status: {response.status_code}")
        print(f"[PROXY] Response content-type: {response.headers.get('Content-Type')}")
        print(f"[PROXY] Response length: {len(response.content)} bytes")
        
        content = response.content
        content_type = response.headers.get("Content-Type", "application/octet-stream")
        
        # If we got HTML back, it's likely an OAuth redirect - show helpful message
        if b"<!DOCTYPE html" in content or b"<html" in content:
            print(f"[PROXY] WARNING: Got HTML response (likely OAuth redirect)")
            print(f"[PROXY] First 500 chars: {content[:500]}")
            return Response(
                content="Databricks returned HTML (OAuth redirect). Your token may have expired. Please refresh the token.",
                status_code=401,
                media_type="text/plain",
            )
        
        # Rewrite URLs in GetCapabilities response to use local proxy
        if b"WMS_Capabilities" in content or b"GetCapabilities" in content:
            # Replace Databricks URL with local proxy URL
            local_url = f"http://localhost:{LOCAL_PORT}/wms"
            content = content.replace(
                DATABRICKS_APP_URL.encode() + b"/wms",
                local_url.encode()
            )
            # Also fix any localhost:8000 references
            content = content.replace(b"https://localhost:8000/wms", local_url.encode())
            content = content.replace(b"http://localhost:8000/wms", local_url.encode())
        
        return Response(
            content=content,
            status_code=response.status_code,
            media_type=content_type,
        )
    
    except requests.exceptions.RequestException as e:
        print(f"[PROXY] Request error: {e}")
        return Response(
            content=f"Proxy error: {str(e)}",
            status_code=502,
            media_type="text/plain",
        )
    except Exception as e:
        print(f"[PROXY] Unexpected error: {e}")
        import traceback
        traceback.print_exc()
        return Response(
            content=f"Proxy internal error: {str(e)}",
            status_code=500,
            media_type="text/plain",
        )


@app.api_route("/admin{path:path}", methods=["GET", "POST"])
async def proxy_admin(request: Request, path: str = ""):
    """Proxy admin requests to Databricks App."""
    token = get_token()
    
    if not token:
        return RedirectResponse(url="/")
    
    target_url = f"{DATABRICKS_APP_URL}/admin{path}"
    if request.query_params:
        target_url += f"?{request.query_params}"
    
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": request.headers.get("Accept", "*/*"),
        "Content-Type": request.headers.get("Content-Type", ""),
    }
    
    try:
        if request.method == "GET":
            response = requests.get(target_url, headers=headers, timeout=600)
        else:
            body = await request.body()
            response = requests.post(target_url, headers=headers, data=body, timeout=600)
        
        content = response.content
        content_type = response.headers.get("Content-Type", "text/html")
        
        # Rewrite URLs in admin HTML to use local proxy
        if "text/html" in content_type or b"<html" in content.lower():
            local_wms_url = f"http://localhost:{LOCAL_PORT}/wms"
            # Replace any internal URLs with proxy URL
            content = content.replace(b"https://localhost:8000/wms", local_wms_url.encode())
            content = content.replace(b"http://localhost:8000/wms", local_wms_url.encode())
            content = content.replace(b"https://localhost:8000wms", local_wms_url.encode())
            content = content.replace(
                DATABRICKS_APP_URL.encode() + b"/wms",
                local_wms_url.encode()
            )
            content = content.replace(
                DATABRICKS_APP_URL.encode() + b"wms",
                local_wms_url.encode()
            )
        
        return Response(
            content=content,
            status_code=response.status_code,
            media_type=content_type,
        )
    
    except requests.exceptions.RequestException as e:
        return Response(
            content=f"Proxy error: {str(e)}",
            status_code=502,
            media_type="text/plain",
        )


@app.api_route("/layer-extent/{layer_name}", methods=["GET"])
async def proxy_layer_extent(request: Request, layer_name: str):
    """Proxy layer extent requests to Databricks App."""
    token = get_token()
    
    if not token:
        return Response(
            content="No token set. Visit http://localhost:8080/ to set your OAuth token.",
            status_code=401,
            media_type="text/plain",
        )
    
    target_url = f"{DATABRICKS_APP_URL}/layer-extent/{layer_name}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    
    try:
        response = requests.get(target_url, headers=headers, timeout=30)
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type="application/json",
        )
    
    except requests.exceptions.RequestException as e:
        return Response(
            content=f"Proxy error: {str(e)}",
            status_code=502,
            media_type="text/plain",
        )


if __name__ == "__main__":
    print(f"""
╔══════════════════════════════════════════════════════════════╗
║                   WMS Local Proxy                            ║
╠══════════════════════════════════════════════════════════════╣
║  Local URL:    http://localhost:{LOCAL_PORT:<25}        ║
║  Target:       {DATABRICKS_APP_URL:<40} ║
╠══════════════════════════════════════════════════════════════╣
║  1. Open http://localhost:{LOCAL_PORT} in browser              ║
║  2. Follow instructions to set your OAuth token              ║
║  3. Connect QGIS to http://localhost:{LOCAL_PORT}/wms           ║
╚══════════════════════════════════════════════════════════════╝
    """)
    
    # Open browser automatically
    webbrowser.open(f"http://localhost:{LOCAL_PORT}")
    
    uvicorn.run(app, host="0.0.0.0", port=LOCAL_PORT)

