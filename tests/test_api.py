"""HTTP-level tests using FastAPI TestClient (includes real loopback UDP)."""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import DrillApp, create_app  # noqa: E402


@pytest.fixture()
def client():
    state = DrillApp()
    app = create_app(state)
    with TestClient(app) as c:
        yield c


def setup(client, grace="30"):
    r = client.post(
        "/setup",
        json={
            "primary": {"name": "primary", "address": "10.0.0.1", "priority": 100, "primary": True, "grace_seconds": float(grace)},
            "secondary": {"name": "backup", "address": "10.0.0.2", "priority": 50, "grace_seconds": 10},
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def load(client):
    for name, prefix, hop in [
        ("primary", "10.10.0.0/16", "10.0.0.1"),
        ("primary", "10.10.4.0/24", "10.0.0.1"),
        ("backup", "10.20.0.0/16", "10.0.0.2"),
    ]:
        r = client.post(f"/neighbours/{name}/announce", json={"prefix": prefix, "next_hop": hop})
        assert r.status_code == 200, r.text


def test_docs_and_health(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    h = client.get("/health").json()
    assert h["status"] == "ok"
    assert h["udp"]["enabled"] is True


def test_setup_and_probe_basic(client):
    setup(client)
    load(client)
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["sent"] is True
    assert p["selected_neighbour"] == "primary"
    assert p["received_neighbour"] == "primary"
    assert p["used_stale_route"] is False
    assert p["received"] is True
    # UDP endpoint actually saw the datagram
    r = client.get("/receipts").json()
    assert r["receipts"][-1]["probe_id"] == p["probe_id"]
    assert r["receipts"][-1]["received_by"] == "primary"


def test_probe_no_route_is_not_sent(client):
    setup(client)
    p = client.post("/probe", json={"destination": "192.168.1.1"}).json()
    assert p["sent"] is False
    assert p["reason"] == "no route"
    assert p["used_stale_route"] is False
    assert p["received_neighbour"] is None


def test_probe_uses_retained_route_during_restart(client):
    setup(client)
    load(client)
    r = client.post("/neighbours/primary/restart", params={"grace_seconds": 30})
    assert r.status_code == 200, r.text
    assert r.json()["neighbour"]["restarting"] is True
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["sent"] is True and p["used_stale_route"] is True
    assert p["received_neighbour"] == "primary"
    # A route that only exists on the backup is unaffected.
    p2 = client.post("/probe", json={"destination": "10.20.1.1"}).json()
    assert p2["received_neighbour"] == "backup"
    assert p2["used_stale_route"] is False


def test_reannounce_immediate_and_old_session_ignored(client):
    setup(client)
    load(client)
    client.post("/neighbours/primary/restart", params={"grace_seconds": 30})
    r = client.post("/neighbours/primary/announce", json={"prefix": "10.10.4.0/24", "next_hop": "10.0.0.1"})
    assert r.json()["action"] == "refreshed stale route"
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["used_stale_route"] is False
    # old session number is now 1; current session is 2.  Ignored, not an error.
    r = client.post("/neighbours/primary/announce",
                    json={"prefix": "10.10.9.0/24", "session": 1})
    assert r.status_code == 200
    assert r.json()["applied"] is False
    assert r.json()["action"] == "ignored old-session update"
    r = client.post("/neighbours/primary/withdraw",
                    json={"prefix": "10.10.4.0/24", "session": 1})
    assert r.status_code == 200
    assert r.json()["applied"] is False
    r = client.post("/neighbours/primary/end-of-rib", json={"session": 1})
    assert r.status_code == 200
    assert r.json()["applied"] is False
    assert r.json()["grace_active"] is True
    # Route still there after ignored old-session withdraw.
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["sent"] is True and p["selected_neighbour"] == "primary"


def test_withdraw_falls_back_to_backup_same_prefix(client):
    setup(client)
    load(client)
    client.post("/neighbours/backup/announce", json={"prefix": "10.10.4.0/24", "next_hop": "10.0.0.2"})
    client.post("/neighbours/primary/restart", params={"grace_seconds": 30})
    client.post("/neighbours/primary/withdraw", json={"prefix": "10.10.4.0/24"})
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["selected_neighbour"] == "backup"
    assert p["used_stale_route"] is False
    assert p["received_neighbour"] == "backup"


def test_end_of_rib_drops_only_unrefreshed(client):
    setup(client)
    load(client)
    client.post("/neighbours/primary/restart", params={"grace_seconds": 30})
    client.post("/neighbours/primary/announce", json={"prefix": "10.10.4.0/24", "next_hop": "10.0.0.1"})
    r = client.post("/neighbours/primary/end-of-rib", json={}).json()
    assert r["withdrawn"] == ["10.10.0.0/16"]
    assert r["grace_active"] is False
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["sent"] is True and p["used_stale_route"] is False
    p = client.post("/probe", json={"destination": "10.10.1.1"}).json()
    assert p["sent"] is False and p["reason"] == "no route"


def test_clock_expiry_expires_unrefreshed(client):
    setup(client, grace="30")
    load(client)
    client.post("/neighbours/primary/restart")
    client.post("/clock/advance", json={"seconds": 10})
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["used_stale_route"] is True
    r = client.post("/clock/advance", json={"seconds": 25}).json()
    assert r["expired"][0]["neighbour"] == "primary"
    assert r["expired"][0]["withdrawn"] == ["10.10.0.0/16", "10.10.4.0/24"]
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["sent"] is False and p["reason"] == "no route"


def test_lookup_matches_probe(client):
    setup(client)
    load(client)
    lk = client.get("/lookup", params={"destination": "10.10.4.5"}).json()
    assert lk["matched"]["prefix"] == "10.10.4.0/24"
    assert lk["matched"]["priority"] == 100


def test_invalid_destination_400(client):
    setup(client)
    r = client.post("/probe", json={"destination": "not-an-ip"})
    assert r.status_code == 400


def test_probe_follows_neighbour_after_address_change(client):
    """A neighbour whose address changes must not be probed at its old address."""
    client.post("/reset")
    client.post("/setup", json={
        "primary": {"name": "primary", "address": "127.0.0.1", "priority": 100, "primary": True},
        "secondary": {"name": "backup", "address": "127.0.0.2", "priority": 50},
    })
    client.post("/neighbours/primary/announce", json={"prefix": "10.55.0.0/24", "next_hop": "127.0.0.1"})
    r = client.post("/probe", json={"destination": "10.55.0.5"}).json()
    assert r["received_neighbour"] == "primary"
    client.post("/neighbours", json={"name": "primary", "address": "127.0.0.3"})
    r = client.post("/probe", json={"destination": "10.55.0.5"}).json()
    assert r["received_neighbour"] == "primary"
    assert "127.0.0.3" in r["udp_target"]
    assert r["udp"]["next_hop_matches_receiver"] is False  # route still says .1
    eps = client.get("/health").json()["udp"]["endpoints"]
    assert {e["neighbour_address"] for e in eps} == {"127.0.0.2", "127.0.0.3"}


def test_state_exposes_events_and_stats(client):
    setup(client)
    load(client)
    client.post("/neighbours/primary/restart")
    client.post("/neighbours/primary/announce", json={"prefix": "10.10.4.0/24", "session": 1})
    state = client.get("/state").json()
    primary = next(n for n in state["neighbours"] if n["name"] == "primary")
    assert primary["restarting"] is True
    assert primary["stats"]["old_session_messages_ignored"] == 1
    kinds = {e["kind"] for e in state["events"]}
    assert {"config", "announce", "restart", "ignored"} <= kinds


# ---------------------------------------------------------------------------
# Batch announcements over HTTP
# ---------------------------------------------------------------------------


def restart_primary(client, grace="30"):
    r = client.post("/neighbours/primary/restart", params={"grace_seconds": grace})
    assert r.status_code == 200, r.text
    return r.json()["neighbour"]["session"]


def test_docs_lists_batch_endpoint(client):
    doc = client.get("/openapi.json").json()
    assert "/neighbours/{name}/announce-batch" in doc["paths"]
    schema = doc["components"]["schemas"]["BatchAnnounceIn"]
    assert "session" in schema["properties"]
    assert "entries" in schema["properties"]


def test_batch_announce_applies_whole_batch(client):
    setup(client)
    session = restart_primary(client)
    entries = [
        {"prefix": "10.10.4.0/24", "next_hop": "10.0.0.1"},  # refresh stale
        {"prefix": "10.11.0.0/16", "next_hop": "10.0.0.1"},  # new
        {"prefix": "10.12.0.0/16", "next_hop": "10.0.0.1"},
    ]
    r = client.post("/neighbours/primary/announce-batch", json={"session": session, "entries": entries})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["processed"] == 3
    assert body["action"] == "batch applied"
    assert body["current_session"] == session
    # Nothing is stale any more and lookups/single announces still work.
    p = client.post("/probe", json={"destination": "10.10.4.5"}).json()
    assert p["sent"] is True and p["used_stale_route"] is False
    assert p["received_neighbour"] == "primary"
    single = client.post("/neighbours/primary/announce", json={"prefix": "10.13.0.0/16"})
    assert single.status_code == 200 and single.json()["applied"] is True
    state = client.get("/state").json()
    primary = next(n for n in state["neighbours"] if n["name"] == "primary")
    assert primary["stats"]["batch_announces"] == 1
    assert primary["stats"]["batch_announce_entries"] == 3


def test_batch_invalid_entry_reports_line_numbers(client):
    setup(client)
    session = restart_primary(client)
    before = client.get("/state").json()
    entries = [
        {"prefix": "10.40.0.0/16", "next_hop": "10.0.0.1"},
        {"prefix": "not-an-ip", "next_hop": "10.0.0.1"},      # line 2
        {"prefix": "10.40.1.0/24", "next_hop": "bogus"},      # line 3
    ]
    r = client.post("/neighbours/primary/announce-batch", json={"session": session, "entries": entries})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert [e["line"] for e in detail["errors"]] == [2, 3]
    assert detail["line"] == 2
    after = client.get("/state").json()
    assert after["neighbours"] == before["neighbours"]  # nothing changed


def test_batch_rejected_after_grace_ends(client):
    setup(client, grace="5")
    session = restart_primary(client, grace="5")
    assert client.post("/clock/advance", json={"seconds": 6}).status_code == 200
    r = client.post(
        "/neighbours/primary/announce-batch",
        json={"session": session, "entries": [{"prefix": "10.50.0.0/16", "next_hop": "10.0.0.1"}]},
    )
    assert r.status_code == 409
    assert "grace" in r.json()["detail"]["error"]
    assert client.post("/probe", json={"destination": "10.50.1.1"}).json()["sent"] is False
    # Lookups and single announces still work after the rejection.
    assert client.get("/lookup", params={"destination": "10.25.0.1"}).status_code == 200
    assert client.post("/neighbours/primary/announce", json={"prefix": "10.51.0.0/16"}).status_code == 200


def test_batch_rejected_when_session_changed(client):
    setup(client)
    session = restart_primary(client)
    r = client.post(
        "/neighbours/primary/announce-batch",
        json={"session": session - 1, "entries": [{"prefix": "10.60.0.0/16", "next_hop": "10.0.0.1"}]},
    )
    assert r.status_code == 409
    assert r.json()["detail"]["errors"][0]["error"] == "stale session"
    # Grace period still active: the rejected batch did not end it.
    r = client.post("/neighbours/primary/announce-batch",
                    json={"session": session, "entries": [{"prefix": "10.60.0.0/16", "next_hop": "10.0.0.1"}]})
    assert r.status_code == 200
    assert r.json()["processed"] == 1


def test_batch_only_updates_primary(client):
    setup(client)
    session = restart_primary(client)
    r = client.post("/neighbours/backup/announce-batch",
                    json={"session": 1, "entries": [{"prefix": "10.70.0.0/16", "next_hop": "10.0.0.2"}]})
    assert r.status_code == 409
    assert client.post("/probe", json={"destination": "10.70.1.1"}).json()["sent"] is False


def test_batch_duplicate_prefix_last_wins_within_batch(client):
    setup(client)
    session = restart_primary(client)
    r = client.post("/neighbours/primary/announce-batch", json={
        "session": session,
        "entries": [
            {"prefix": "10.80.0.0/16", "next_hop": "10.0.0.9"},
            {"prefix": "10.80.0.0/16", "next_hop": "10.0.0.7"},
        ],
    })
    assert r.status_code == 200 and r.json()["processed"] == 2
    state = client.get("/state").json()
    primary = next(n for n in state["neighbours"] if n["name"] == "primary")
    route = next(x for x in primary["routes"] if x["prefix"] == "10.80.0.0/16")
    assert route["next_hop"] == "10.0.0.7"


def test_batch_schema_errors_carry_line_numbers(client):
    setup(client)
    session = restart_primary(client)
    r = client.post("/neighbours/primary/announce-batch", json={
        "session": session,
        "entries": ["not-an-object"],
    })
    assert r.status_code == 422
    assert r.json()["detail"]["errors"][0]["line"] == 1


def test_batch_over_2000_entries_is_rejected(client):
    setup(client)
    session = restart_primary(client)
    entries = [{"prefix": f"10.{i // 250}.{i % 250}.0/24", "next_hop": "10.0.0.1"} for i in range(2001)]
    r = client.post("/neighbours/primary/announce-batch", json={"session": session, "entries": entries})
    assert r.status_code == 400
    assert "2000" in r.json()["detail"]["error"]


def test_batch_leaves_unlisted_retained_routes_stale(client):
    setup(client)
    load(client)  # primary: 10.10.0.0/16, 10.10.4.0/24
    session = restart_primary(client)
    r = client.post("/neighbours/primary/announce-batch", json={
        "session": session,
        "entries": [{"prefix": "10.10.4.0/24", "next_hop": "10.0.0.1"}],
    })
    assert r.status_code == 200 and r.json()["processed"] == 1
    p = client.post("/probe", json={"destination": "10.10.1.1"}).json()
    assert p["used_stale_route"] is True  # unlisted route stayed stale
    eor = client.post("/neighbours/primary/end-of-rib", json={}).json()
    assert eor["withdrawn"] == ["10.10.0.0/16"]
    assert client.post("/probe", json={"destination": "10.10.4.5"}).json()["used_stale_route"] is False
