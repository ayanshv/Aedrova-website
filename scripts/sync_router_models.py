"""Refresh only reviewed IDs. Write atomically, never authorize a model from network data."""

import json
from pathlib import Path

import httpx

from aedrova_site.router_inventory import sync

path = Path(__file__).resolve().parents[1] / "aedrova_site/router_models.json"


if __name__ == "__main__":
    data = (
        httpx.get("https://openrouter.ai/api/v1/models", timeout=30)
        .raise_for_status()
        .json()["data"]
    )
    rows = sync(json.loads(path.read_text()), data)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n")
    temp.replace(path)
    print(sum(row["available"] for row in rows.values()), "listed models")
