# S = 7402
"""Write the OpenAPI specification to docs/openapi.json.  Run from backend/: python -m tools.export_openapi"""
import json
from pathlib import Path

from app.main import app

OUT = Path(__file__).resolve().parents[2] / "docs" / "openapi.json"

if __name__ == "__main__":
    OUT.write_text(json.dumps(app.openapi(), indent=2) + "\n")
    print(f"wrote {OUT} ({len(app.openapi()['paths'])} paths)")
