#!/usr/bin/env python3
"""Interactive helper to obtain a CDSE openEO OIDC refresh token for headless runs.

Run this once on your laptop, follow the device-code browser link, then copy the
refresh token from the openEO client token file into your GitHub Secret
OPENEO_REFRESH_TOKEN (if you are not using OAuth2 client credentials).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import openeo


def main() -> None:
    conn = openeo.connect("https://openeo.dataspace.copernicus.eu")
    conn.authenticate_oidc()
    print("Authenticated successfully.")

    # Locate refresh-tokens.json where openeo-python-client stores it
    candidates = [
        Path(os.getenv("OPENEO_CONFIG_HOME", "")) / "refresh-tokens.json" if os.getenv("OPENEO_CONFIG_HOME") else None,
        Path.home() / ".local" / "share" / "openeo-python-client" / "refresh-tokens.json",
        Path.home() / "Library" / "Application Support" / "openeo-python-client" / "refresh-tokens.json",
    ]
    for path in candidates:
        if path and path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            print(f"Refresh token file located at: {path}")
            print("Inspect that file locally to copy the refresh_token value into GitHub Secrets.")
            print("(Not printing the token to stdout for terminal-log safety.)")
            print("Keys present:", list(data.keys()))
            return
    print("Run `openeo-auth` or check your OS user data directory for refresh-tokens.json.")


if __name__ == "__main__":
    main()
