import os
import sys
import tempfile
import pytest
from fastapi.testclient import TestClient

# Point tests to an isolated temporary SQLite database
tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
tmp_db.close()
os.environ["DPCRIS_DB_PATH"] = tmp_db.name

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from backend.seed import seed_database
from backend.app.main import app

seed_database(db_path=tmp_db.name)
client = TestClient(app)

MACRA_HEADERS = {"X-Role": "MACRA officer", "X-User-Id": "OFF001", "X-MFA-Verified": "true"}
OP1_HEADERS = {"X-Role": "Operator administrator", "X-User-Id": "USR0001", "X-Operator-Id": "OP0001"}


def test_multi_tenant_isolation():
    # Operator A cannot read Operator B's parcel P0002
    res = client.get("/api/v1/parcels/P0002", headers=OP1_HEADERS)
    assert res.status_code == 403


def test_delay_detection_and_ai_trace():
    # P0001 is seeded as Minor delay (2h late); dashboard triggers automated AI trace
    res = client.get("/api/v1/response/dashboard", headers=MACRA_HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["kpis"]["minor_delay_count"] >= 1
    assert body["kpis"]["serious_delay_count"] >= 1
    assert body["audit_integrity"]["valid"] is True


def test_bridge_format_a_and_b_normalization_and_validation():
    # Format A with one valid and one invalid record
    res_a = client.post(
        "/api/v1/bridge/ingest?format_type=FORMAT_A",
        headers={"X-Api-Key": "op1-live-key-2026"},
        json=[
            {"consignment_no": "P8001", "weight_kg": 2.0, "service_name": "Standard", "origin": "Lilongwe", "destination": "Mzuzu", "charge_mwk": 5500},
            {"consignment_no": "", "weight_kg": -1, "service_name": "Standard", "origin": "Lilongwe", "destination": "Mzuzu", "charge_mwk": 5500},
        ],
    )
    assert res_a.status_code == 200
    assert res_a.json()["accepted"] == 1
    assert len(res_a.json()["rejected"]) == 1

    # Format B converting grams to kg and EXP to Express
    res_b = client.post(
        "/api/v1/bridge/ingest?format_type=FORMAT_B",
        headers={"X-Api-Key": "op2-live-key-2026"},
        json=[
            {"waybill": "P8002", "mass_grams": 2500, "product_code": "EXP", "from_district": "Blantyre", "to_district": "Salima", "amount_paid": 8200}
        ],
    )
    assert res_b.status_code == 200
    assert res_b.json()["accepted"] == 1

    # Revoked API key refused
    res_rev = client.post(
        "/api/v1/bridge/ingest?format_type=FORMAT_A",
        headers={"X-Api-Key": "op-revoked-key-000"},
        json=[],
    )
    assert res_rev.status_code == 403


def test_trilingual_ai_chatbot_verification_and_guardrails():
    # Unverified request asks for OTP
    unver = client.post("/api/v1/connect/chat", json={"message": "Paselo yinu P0001 yili nkhu?", "language": "tum"})
    assert unver.status_code == 200
    assert unver.json()["verified"] is False

    # Wrong OTP refused
    bad = client.post("/api/v1/connect/chat", json={"message": "P0001", "parcel_id": "P0001", "verification_token": "0000", "language": "tum"})
    assert bad.json()["verified"] is False

    # Valid OTP verified in Tumbuka
    ok = client.post("/api/v1/connect/chat", json={"message": "P0001", "parcel_id": "P0001", "verification_token": "4182", "language": "tum"})
    assert ok.json()["verified"] is True
    assert "P0001" in ok.json()["reply"]
