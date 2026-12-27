"""Configure the disposable local DataHub demo without rewriting a CLI profile."""

import os
import time
from pathlib import Path

import httpx
from dotenv import dotenv_values, set_key

from ..config import REPO_ROOT

_LOCAL = {"http://localhost:8080", "http://127.0.0.1:8080"}


def _wait(url: str, attempts: int) -> None:
    for _ in range(attempts):
        try:
            response = httpx.get(url, timeout=5, trust_env=False)
            if 200 <= response.status_code < 400:
                return
        except httpx.HTTPError:
            pass
        time.sleep(5)
    raise RuntimeError(f"Local DataHub did not become ready at {url}")


def configure(path: Path) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Quickstart requires a regular local .env file")
    file_env = dotenv_values(path)
    endpoints = {
        value for env in (file_env, os.environ) for key, value in env.items()
        if key.upper() == "DATAHUB_GMS_URL" and value
    }
    if len(endpoints) > 1 or not endpoints.issubset(_LOCAL):
        raise ValueError("Use a dedicated local Quickstart checkout on port 8080")
    if any(key.upper() == "DATAHUB_GMS_TOKEN" for key in os.environ):
        raise ValueError("Unset the exported DataHub token before configuring the demo")
    gms = next(iter(endpoints), "http://localhost:8080")
    frontend = gms.removesuffix(":8080") + ":9002"
    if os.environ.get("DATAHUB_FRONTEND_URL", frontend) != frontend:
        raise ValueError("Quickstart requires the matching local frontend on port 9002")

    from datahub.cli.cli_utils import generate_access_token

    _wait(gms + "/health", 120)
    _wait(frontend, 60)
    # Same SDK call as 'datahub init', without reading or writing ~/.datahubenv
    # or putting the returned credential on a subprocess command line.
    _, token = generate_access_token(
        username="datahub", password="datahub", gms_url=gms, validity="ONE_MONTH"
    )
    if not token or any(char.isspace() for char in token):
        raise ValueError("Local DataHub returned an invalid token")
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    set_key(path, "DATAHUB_GMS_URL", gms, quote_mode="never")
    set_key(path, "DATAHUB_GMS_TOKEN", token)


if __name__ == "__main__":
    configure(REPO_ROOT / ".env")
    print("Updated the local demo's DataHub settings.")
