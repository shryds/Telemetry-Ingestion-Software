# S = 7402
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.main import app
from app.models import Cart

client = TestClient(app)
NOW = datetime.now(timezone.utc).replace(microsecond=0)
T0 = NOW - timedelta(hours=3)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def load(cart_id, temps, soc_start=90.0, soc_step=0.0, start=T0):
    """Ingest a cart's readings through the real API, one reading per 10 s from `start`."""
    stream = str(uuid4())
    events = [{"schema_version": 1, "seq": i + 1, "boot": 1,
               "ts": int((start + timedelta(seconds=10 * i)).timestamp() * 1000),
               "cabin_temp_c": t, "door_open": False, "compressor_on": i % 2 == 0,
               "soc_pct": round(soc_start - soc_step * i, 3)} for i, t in enumerate(temps)]
    for i in range(0, len(events), 500):
        r = client.post("/v1/telemetry", json={"cart_id": cart_id, "stream_id": stream, "events": events[i:i + 500]})
        assert r.status_code == 200 and all(x["status"] == "stored" for x in r.json()["results"])
    return stream


def set_last_contact(db, cart_id, seconds_ago):
    with db.begin() as conn:
        conn.execute(update(Cart).where(Cart.cart_id == cart_id)
                     .values(last_received_at=NOW - timedelta(seconds=seconds_ago)))


@pytest.fixture
def fleet(db):
    """A small fleet covering each state the API distinguishes."""
    load("cart-ok", [4.5 + (i % 2) * 0.1 for i in range(30)] + [5.0 + (i % 7) * 0.1 for i in range(400)], soc_step=0.002)   # healthy, > 1 h
    load("cart-warm", [6.0, 7.5, 8.4, 8.9, 9.1])                         # credible excursion now
    load("cart-spike", [3.64] + [38.51, 38.6, 38.7])                     # sensor step fault now
    load("cart-stuck", [4.2, 4.3] + [5.0] * 40)                          # stuck sensor
    load("cart-low", [4.0, 4.1], soc_start=15.0)                         # low battery
    load("cart-crit", [4.0, 4.1], soc_start=5.0)                         # critical battery
    set_last_contact(db, "cart-low", 600)                                # delayed
    set_last_contact(db, "cart-crit", 3600)                              # offline
    return db


def test_overview_counts(fleet):
    o = client.get("/v1/fleet/overview").json()
    assert o["total_carts"] == 6
    assert o["connectivity"] == {"online": 4, "delayed": 1, "offline": 1}
    assert o["temperature"] == {"in_range": 4, "unknown": 0, "out_of_range_credible": 1, "out_of_range_suspect": 1}
    assert o["battery"] == {"ok": 4, "low": 1, "critical": 1, "unknown": 0}
    assert o["sensor_stuck"] == 1
    assert o["events_received_last_5_min"] == 430 + 5 + 4 + 42 + 2 + 2


def test_list_pagination_total_and_order(fleet):
    page1 = client.get("/v1/carts", params={"limit": 4}).json()
    page2 = client.get("/v1/carts", params={"limit": 4, "offset": 4}).json()
    ids = [c["cart_id"] for c in page1["items"] + page2["items"]]
    assert page1["total"] == 6 and len(page1["items"]) == 4 and len(page2["items"]) == 2
    assert ids == sorted(ids) and len(set(ids)) == 6


@pytest.mark.parametrize("params,expected", [
    ({"q": "s"}, {"cart-spike", "cart-stuck"}),
    ({"q": "_"}, set()),  # underscore is matched literally, not as a wildcard
    ({"status": "offline"}, {"cart-crit"}),
    ({"status": "delayed"}, {"cart-low"}),
    ({"temp_status": "out_of_range"}, {"cart-warm", "cart-spike"}),
    ({"battery": "low"}, {"cart-low"}),
])
def test_list_filters(fleet, params, expected):
    r = client.get("/v1/carts", params=params).json()
    assert {c["cart_id"] for c in r["items"]} == expected and r["total"] == len(expected)


def test_list_sort_by_temperature_desc(fleet):
    items = client.get("/v1/carts", params={"sort": "cabin_temp_c", "order": "desc"}).json()["items"]
    assert items[0]["cart_id"] == "cart-spike"


def test_cart_detail(fleet):
    d = client.get("/v1/carts/cart-ok").json()
    assert d["connectivity"]["status"] == "online"
    assert d["connectivity"]["latest_event_at"] is not None
    assert d["connectivity"]["data_lag_s"] > 3600, "readings were taken hours before they were received"
    assert d["battery"]["drain_pct_per_h"] == pytest.approx(0.72, abs=0.01)
    assert d["sensor"] == {"stuck": False, "identical_recent_samples": 1}
    assert d["current_excursion"] is None


def test_cart_detail_classifies_current_excursion(fleet):
    warm = client.get("/v1/carts/cart-warm").json()["current_excursion"]
    spike = client.get("/v1/carts/cart-spike").json()["current_excursion"]
    assert (warm["classification"], warm["samples"]) == ("credible", 3)
    assert spike["classification"] == "suspect"


def test_cart_detail_reports_stuck_sensor(fleet):
    assert client.get("/v1/carts/cart-stuck").json()["sensor"] == {"stuck": True, "identical_recent_samples": 30}


@pytest.mark.parametrize("path", ["", "/latest", "/telemetry", "/telemetry/series", "/excursions"])
def test_unknown_cart_is_404(db, path):
    r = client.get(f"/v1/carts/nope{path}")
    assert r.status_code == 404 and "not found" in r.json()["detail"]


def test_latest_matches_last_reading(fleet):
    r = client.get("/v1/carts/cart-warm/latest").json()
    assert r["seq"] == 5 and r["cabin_temp_c"] == 9.1 and r["received_at"] and r["device_ts"]


def test_history_keyset_pagination_returns_every_row_once(fleet):
    seen, cursor, pages = [], None, 0
    params = {"from": iso(T0 - timedelta(minutes=1)), "to": iso(NOW), "limit": 100}
    while True:
        r = client.get("/v1/carts/cart-ok/telemetry", params=params | ({"cursor": cursor} if cursor else {})).json()
        seen += [p["seq"] for p in r["items"]]
        pages += 1
        cursor = r["next_cursor"]
        if not cursor:
            break
    assert seen == list(range(1, 431)) and pages == 5


def test_history_time_range_and_time_field(fleet):
    params = {"from": iso(T0), "to": iso(T0 + timedelta(seconds=50))}
    by_device = client.get("/v1/carts/cart-ok/telemetry", params=params).json()["items"]
    assert [p["seq"] for p in by_device] == [1, 2, 3, 4, 5]
    by_received = client.get("/v1/carts/cart-ok/telemetry", params=params | {"time_field": "received_at"}).json()
    assert by_received["items"] == [], "everything was received now, not 3 h ago"


def test_history_default_window_is_last_6h_of_device_time(fleet):
    assert len(client.get("/v1/carts/cart-ok/telemetry").json()["items"]) == 430


@pytest.mark.parametrize("params,fragment", [
    ({"from": "2026-12-02T00:00:00Z", "to": "2026-12-01T00:00:00Z"}, "before"),
    ({"from": "2026-11-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"}, "exceeds"),
    ({"from": "2026-12-01T00:00:00", "to": "2026-12-01T01:00:00"}, "timezone"),
    ({"cursor": "not-base64!"}, "cursor"),
])
def test_history_bad_requests(fleet, params, fragment):
    r = client.get("/v1/carts/cart-ok/telemetry", params=params)
    assert r.status_code == 400 and fragment in r.json()["detail"]


def test_history_validation_errors_are_422(fleet):
    assert client.get("/v1/carts/cart-ok/telemetry", params={"limit": 0}).status_code == 422
    assert client.get("/v1/carts/cart-ok/telemetry", params={"from": "yesterday"}).status_code == 422


def test_series_buckets(fleet):
    params = {"from": iso(T0), "to": iso(T0 + timedelta(minutes=10)), "bucket_s": 60}
    buckets = client.get("/v1/carts/cart-ok/telemetry/series", params=params).json()
    assert len(buckets) == 10 and all(b["samples"] == 6 for b in buckets)
    assert (buckets[0]["temp_min_c"], buckets[0]["temp_max_c"]) == (4.5, 4.6)
    assert buckets[0]["compressor_duty"] == 0.5


def test_excursions_endpoint_and_filter(fleet):
    eps = client.get("/v1/carts/cart-spike/excursions").json()
    assert [e["classification"] for e in eps] == ["suspect"]
    assert client.get("/v1/carts/cart-spike/excursions", params={"classification": "credible"}).json() == []


def test_connectivity_and_battery_lists(fleet):
    c = client.get("/v1/fleet/connectivity").json()
    assert c["counts"] == {"online": 4, "delayed": 1, "offline": 1}
    assert {x["cart_id"]: x["connectivity"]["status"] for x in c["carts"]} == {"cart-low": "delayed", "cart-crit": "offline"}
    b = client.get("/v1/fleet/battery").json()
    assert {x["cart_id"]: x["battery"]["level"] for x in b["carts"]} == {"cart-low": "low", "cart-crit": "critical"}


# --- deliveries -----------------------------------------------------------------------------

def make_delivery(cart_id, start, end=None, ref=None, synthetic=True):
    body = {"cart_id": cart_id, "reference": ref or f"DLV-{uuid4().hex[:8]}", "started_at": iso(start),
            "synthetic": synthetic}
    if end:
        body["ended_at"] = iso(end)
    return client.post("/v1/deliveries", json=body)


def test_delivery_create_validation(fleet):
    r = make_delivery("cart-ok", T0, T0 + timedelta(minutes=30), ref="DLV-1")
    assert r.status_code == 201 and r.json()["synthetic"] is True
    assert make_delivery("cart-ok", T0, ref="DLV-1").status_code == 409
    assert make_delivery("nope", T0).status_code == 404
    assert make_delivery("cart-ok", T0, T0 - timedelta(minutes=1)).status_code == 422


def test_delivery_close_once(fleet):
    d = make_delivery("cart-ok", T0).json()
    assert client.patch(f"/v1/deliveries/{d['id']}", json={"ended_at": iso(T0 + timedelta(hours=1))}).status_code == 200
    assert client.patch(f"/v1/deliveries/{d['id']}", json={"ended_at": iso(T0 + timedelta(hours=2))}).status_code == 409
    assert client.patch("/v1/deliveries/999999", json={"ended_at": iso(T0)}).status_code == 404


def test_delivery_listing_filters(fleet):
    make_delivery("cart-ok", T0, synthetic=True)
    make_delivery("cart-warm", T0, synthetic=False)
    assert client.get("/v1/deliveries").json()["total"] == 2
    assert [d["cart_id"] for d in client.get("/v1/deliveries", params={"synthetic": False}).json()["items"]] == ["cart-warm"]
    assert client.get("/v1/deliveries", params={"cart_id": "cart-ok"}).json()["total"] == 1


@pytest.mark.parametrize("cart_id,minutes,verdict", [
    ("cart-ok", 60, "readings_in_range"),
    ("cart-warm", None, "excursion"),
    ("cart-spike", None, "quality_suspect"),
    ("cart-stuck", None, "quality_suspect"),
])
def test_temperature_record_verdicts(fleet, cart_id, minutes, verdict):
    end = T0 + timedelta(minutes=minutes) if minutes else None
    d = make_delivery(cart_id, T0, end).json()
    rec = client.get(f"/v1/deliveries/{d['id']}/temperature-record").json()
    assert rec["verdict"] == verdict, rec["reasons"]
    assert rec["delivery"]["synthetic"] is True
    assert rec["open"] is (end is None)


def test_temperature_record_coverage_and_readings(fleet):
    d = make_delivery("cart-ok", T0, T0 + timedelta(minutes=10)).json()
    rec = client.get(f"/v1/deliveries/{d['id']}/temperature-record", params={"include_readings": True}).json()
    assert (rec["samples"], rec["expected_samples"], rec["coverage"]) == (60, 60, 1.0)
    assert len(rec["readings"]) == 60 and {"device_ts", "received_at"} <= set(rec["readings"][0])


def test_temperature_record_missing_delivery(db):
    assert client.get("/v1/deliveries/12345/temperature-record").status_code == 404


def test_record_for_delivery_inside_sensor_fault_is_quality_suspect(db):
    # A delivery window that starts after the fault's entry step and ends before its exit.
    load("cart-30", [3.6] * 10 + [38.5 + (i % 3) * 0.1 for i in range(200)] + [4.0] * 10)
    d = make_delivery("cart-30", T0 + timedelta(minutes=10), T0 + timedelta(minutes=30)).json()
    rec = client.get(f"/v1/deliveries/{d['id']}/temperature-record").json()
    assert rec["verdict"] == "quality_suspect"
    assert [e["classification"] for e in rec["excursions"]] == ["suspect"]
    params = {"from": iso(T0 + timedelta(minutes=10)), "to": iso(T0 + timedelta(minutes=30))}
    assert [e["classification"] for e in client.get("/v1/carts/cart-30/excursions", params=params).json()] == ["suspect"]
