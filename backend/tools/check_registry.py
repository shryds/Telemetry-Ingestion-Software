# S = 7402
"""Check event_registry against telemetry. Run from backend/: python -m tools.check_registry

Every telemetry row must have a registry row with the same payload hash. Registry rows without
telemetry are expected: their telemetry was archived out of hot storage.
"""
import json
import sys

from sqlalchemy import text

from app.db import engine

QUERY = text("""
    SELECT (SELECT count(*) FROM telemetry) AS telemetry_rows,
           (SELECT count(*) FROM event_registry) AS registry_rows,
           (SELECT count(*) FROM telemetry t LEFT JOIN event_registry r USING (cart_id, stream_id, seq)
             WHERE r.seq IS NULL) AS telemetry_without_registry,
           (SELECT count(*) FROM telemetry t JOIN event_registry r USING (cart_id, stream_id, seq)
             WHERE r.payload_hash <> decode(t.payload_hash, 'hex')) AS hash_mismatches,
           (SELECT count(*) FROM event_registry r LEFT JOIN telemetry t USING (cart_id, stream_id, seq)
             WHERE t.seq IS NULL) AS registry_only_archived
""")


def check(conn) -> dict:
    result = dict(conn.execute(QUERY).mappings().one())
    result["consistent"] = result["telemetry_without_registry"] == 0 and result["hash_mismatches"] == 0
    return result


if __name__ == "__main__":
    with engine.connect() as conn:
        result = check(conn)
    print(json.dumps(result, indent=1))
    sys.exit(0 if result["consistent"] else 1)
