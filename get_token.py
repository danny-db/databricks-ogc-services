#!/usr/bin/env python3
"""
Get OAuth token for Databricks App access using Service Principal credentials.

Usage:
    python get_token.py

Environment variables required:
    DATABRICKS_HOST: Your workspace URL (e.g., https://xxx.cloud.databricks.com)
    SP_CLIENT_ID: Service Principal OAuth client ID
    SP_CLIENT_SECRET: Service Principal OAuth client secret

Or create a .env file with these values.
"""

import os
import requests
import json

def get_oauth_token(workspace_url: str, client_id: str, client_secret: str) -> dict:
    """Get OAuth token using client credentials flow."""
    token_url = f"{workspace_url.rstrip('/')}/oidc/v1/token"
    
    response = requests.post(
        token_url,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
            "scope": "all-apis",
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    
    if response.status_code != 200:
        raise Exception(f"Failed to get token: {response.status_code} - {response.text}")
    
    return response.json()


def main():
    # Load from environment or prompt
    workspace_url = os.environ.get("DATABRICKS_HOST") or input("Workspace URL: ")
    client_id = os.environ.get("SP_CLIENT_ID") or input("SP Client ID: ")
    client_secret = os.environ.get("SP_CLIENT_SECRET") or input("SP Client Secret: ")
    
    print(f"\nGetting token from {workspace_url}...")
    
    token_data = get_oauth_token(workspace_url, client_id, client_secret)
    
    print("\n✅ Token obtained successfully!")
    print(f"\nAccess Token (first 50 chars): {token_data['access_token'][:50]}...")
    print(f"Expires in: {token_data.get('expires_in', 'unknown')} seconds")
    print(f"Token type: {token_data.get('token_type', 'Bearer')}")
    
    # Save full token to file for easy copy
    with open("token.txt", "w") as f:
        f.write(token_data['access_token'])
    print("\n📄 Full token saved to: token.txt")
    
    # Print curl example
    app_url = "https://wms-server-3176131046215612.aws.databricksapps.com"
    print(f"\n📋 Example curl command:")
    print(f'curl -H "Authorization: Bearer $(cat token.txt)" \\')
    print(f'  "{app_url}/wms?service=WMS&request=GetCapabilities"')


if __name__ == "__main__":
    main()

