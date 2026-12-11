import csv
import io
import os
from datetime import datetime, timedelta
from typing import Optional
from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from backend.app.chatbot import handle_trilingual_chat
from backend.app.db import BASE_DIR, DB_PATH, db_session
from backend.app.engine import (
    DEFAULT_REFERENCE_TIME,
    MALAWI_DISTRICTS,
    compute_explainable_risk,
    dispatch_consent_aware_notification,
    evaluate_parcel_sla,
    lookup_applicable_tariff,
    trigger_automated_ai_trace_if_needed,
)
from backend.app.security import (
    append_audit_entry,
    mask_email,
    mask_phone,
    resolve_actor,
    validate_operator_api_key,
    verify_audit_chain,
)
from backend.seed import seed_database

app = FastAPI(
    title="MACRA DPCRIS Prototype API (MIND-ERA Innovations)",
    version="1.0.0",
    description="Five-Layer Digital Postal and Courier Regulatory Information System (Track 1 Prototype)",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def ensure_seeded():
    if not os.path.exists(DB_PATH):
        seed_database()


# ---------- Pydantic Schemas ----------
class ParcelCreateRequest(BaseModel):
    parcel_id: Optional[str] = None
    operator_id: str
    agent_user_id: str = "USR0001"
    branch_id: str = "BR0001"
    service_type: str = Field(..., pattern="^(Standard|Express)$")
    origin_district: str
    destination_district: str
    actual_weight_kg: float = Field(..., gt=0)
    pieces: int = Field(default=1, ge=1)
    charge_mwk: float = Field(..., ge=0)
    sender_name: str
    sender_phone: str
    sender_email: Optional[str] = None
    sender_channel: str = "WhatsApp"
    sender_consent: bool = True
    receiver_name: str
    receiver_phone: str
    receiver_email: Optional[str] = None
    receiver_channel: str = "SMS"
    receiver_consent: bool = True
    captured_offline: bool = False
    idempotency_key: Optional[str] = None
    # Value-add telemetry & tiered verification fields
    driver_gps_consented: bool = False
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    vehicle_ble_hash: Optional[str] = None
    device_tier: str = "KEYPAD_OTP"
    verification_method: str = "SMS_OTP"
    verification_ref: Optional[str] = None


class ParcelEventRequest(BaseModel):
    parcel_id: str
    operator_id: str
    status: str
    district: str
    user_id: str = "USR0001"
    collector_name: Optional[str] = None
    reason: Optional[str] = None
    idempotency_key: Optional[str] = None
    driver_gps_consented: bool = False
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    vehicle_ble_hash: Optional[str] = None
    peer_proximity_verified: bool = False
    device_tier: str = "KEYPAD_OTP"
    verification_method: str = "SMS_OTP"
    verification_ref: Optional[str] = None


class RuleUpdateRequest(BaseModel):
    value: float


class ChatRequest(BaseModel):
    message: str
    parcel_id: Optional[str] = None
    verification_token: Optional[str] = None
    language: Optional[str] = None


class ComplaintCreateRequest(BaseModel):
    operator_id: str
    parcel_id: Optional[str] = None
    contact_id: str = "CON0001"
    category: str
    description: str
    evidence_reference: Optional[str] = None


class SatisfactionRequest(BaseModel):
    operator_id: str
    parcel_id: Optional[str] = None
    complaint_id: Optional[str] = None
    contact_id: str = "CON0001"
    survey_type: str = Field(..., pattern="^(Delivery|Complaint resolution)$")
    rating_1_to_5: int = Field(..., ge=1, le=5)
    feedback: Optional[str] = None


class CorrectiveActionRequest(BaseModel):
    operator_id: str
    alert_id: Optional[str] = None
    required_action: str
    due_days: int = 7


# ---------- Frontend Entry ----------
@app.get("/", include_in_schema=False)
def serve_ui():
    index_path = os.path.join(BASE_DIR, "frontend", "index.html")
    return FileResponse(index_path)


@app.get("/api/v1/meta")
def get_metadata():
    with db_session() as conn:
        operators = [dict(r) for r in conn.execute("SELECT * FROM Operators").fetchall()]
        tariffs = [dict(r) for r in conn.execute("SELECT * FROM Tariffs").fetchall()]
        standards = [dict(r) for r in conn.execute("SELECT * FROM Service_Standards").fetchall()]
        rules = [dict(r) for r in conn.execute("SELECT * FROM Rules").fetchall()]
        scenarios = [dict(r) for r in conn.execute("SELECT * FROM Test_Scenarios").fetchall()]
    return {
        "districts": MALAWI_DISTRICTS,
        "operators": operators,
        "tariffs": tariffs,
        "service_standards": standards,
        "rules": rules,
        "test_scenarios": scenarios,
        "supported_languages": ["en", "ny", "tum"],
    }


# ---------- Layer 1 & Layer 2: Parcel Registration & Event Ingestion ----------
@app.post("/api/v1/parcels")
def register_parcel(req: ParcelCreateRequest, actor: dict = Depends(resolve_actor)):
    if actor["operator_id"] and actor["operator_id"] != req.operator_id:
        raise HTTPException(status_code=403, detail="Tenant isolation violation: cannot write to another operator.")

    if req.origin_district not in MALAWI_DISTRICTS or req.destination_district not in MALAWI_DISTRICTS:
        raise HTTPException(status_code=422, detail="Origin and destination must be valid Malawi districts.")

    with db_session() as conn:
        # Idempotency check
        if req.parcel_id:
            existing = conn.execute("SELECT * FROM Parcels WHERE parcel_id = ?", (req.parcel_id,)).fetchone()
            if existing:
                return {"status": "duplicate_ignored", "parcel": dict(existing)}

        p_count = conn.execute("SELECT COUNT(*) AS c FROM Parcels").fetchone()["c"] + 1
        parcel_id = req.parcel_id or f"P{p_count:04d}"
        now_dt = DEFAULT_REFERENCE_TIME
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        std = conn.execute(
            "SELECT * FROM Service_Standards WHERE service_type = ?", (req.service_type,)
        ).fetchone()
        target_hours = int(std["target_hours"]) if std else (10 if req.service_type == "Express" else 48)
        promised_str = (now_dt + timedelta(hours=target_hours)).strftime("%Y-%m-%d %H:%M:%S")

        tariff = lookup_applicable_tariff(conn, req.operator_id, req.service_type, req.actual_weight_kg, now_str)
        tariff_id = tariff["tariff_id"] if tariff else "TAR0001"
        approved_charge = float(tariff["approved_charge_mwk"]) if tariff else req.charge_mwk

        # Create sender & receiver synthetic contacts + consents
        c_count = conn.execute("SELECT COUNT(*) AS c FROM Contacts").fetchone()["c"]
        s_cid = f"CON{c_count + 1:04d}"
        r_cid = f"CON{c_count + 2:04d}"
        conn.execute(
            "INSERT INTO Contacts VALUES (?, ?, ?, ?, ?, ?, 'Sender')",
            (s_cid, req.sender_name, req.sender_phone, req.sender_email or f"{s_cid.lower()}@example.invalid", req.sender_phone, req.origin_district),
        )
        conn.execute(
            "INSERT INTO Contacts VALUES (?, ?, ?, ?, ?, ?, 'Receiver')",
            (r_cid, req.receiver_name, req.receiver_phone, req.receiver_email or f"{r_cid.lower()}@example.invalid", req.receiver_phone, req.destination_district),
        )

        cns_count = conn.execute("SELECT COUNT(*) AS c FROM Consents").fetchone()["c"]
        s_cns = f"CNS{cns_count + 1:04d}"
        r_cns = f"CNS{cns_count + 2:04d}"
        conn.execute(
            "INSERT INTO Consents VALUES (?, ?, ?, ?, 'Service updates', ?, ?, NULL)",
            (s_cns, s_cid, parcel_id, int(req.sender_consent), req.sender_channel, now_str),
        )
        conn.execute(
            "INSERT INTO Consents VALUES (?, ?, ?, ?, 'Service updates', ?, ?, NULL)",
            (r_cns, r_cid, parcel_id, int(req.receiver_consent), req.receiver_channel, now_str),
        )

        conn.execute(
            '''INSERT INTO Parcels
               (parcel_id, operator_id, agent_user_id, branch_id, service_type, origin_district, destination_district,
                registered_at, actual_weight_kg, chargeable_weight_kg, pieces, sender_contact_id, receiver_contact_id,
                tariff_id, charge_mwk, standard_id, promised_at, current_status, collected_at, collector_name,
                qr_value, proof_reference, captured_offline, synced_at, sync_status, test_case)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Registered', NULL, NULL, ?, ?, ?, ?, 'Synced', 'LIVE_CAPTURE')''',
            (
                parcel_id, req.operator_id, req.agent_user_id, req.branch_id, req.service_type,
                req.origin_district, req.destination_district, now_str, req.actual_weight_kg,
                req.actual_weight_kg, req.pieces, s_cid, r_cid, tariff_id, req.charge_mwk,
                std["standard_id"] if std else "STD001", promised_str, f"QR:{parcel_id}",
                req.verification_ref, int(req.captured_offline), now_str,
            ),
        )

        ev_count = conn.execute("SELECT COUNT(*) AS c FROM Parcel_Events").fetchone()["c"] + 1
        ev_id = f"EV{ev_count:04d}"
        idem_key = req.idempotency_key or f"{parcel_id}:Registered"
        conn.execute(
            '''INSERT INTO Parcel_Events
               (event_id, parcel_id, operator_id, status, occurred_at, user_id, district, collector_name, reason, source, received_at, idempotency_key)
               VALUES (?, ?, ?, 'Registered', ?, ?, ?, NULL, NULL, 'Layer 1 Field App', ?, ?)''',
            (ev_id, parcel_id, req.operator_id, now_str, req.agent_user_id, req.origin_district, now_str, idem_key),
        )

        # Record optional value-add telemetry & handover proof
        tel_count = conn.execute("SELECT COUNT(*) AS c FROM Custody_Telemetry").fetchone()["c"] + 1
        conn.execute(
            '''INSERT INTO Custody_Telemetry
               VALUES (?, ?, ?, 'Registered', ?, ?, ?, ?, 0, ?, ?, ?, ?)''',
            (
                f"TEL{tel_count:04d}", parcel_id, req.operator_id, int(req.driver_gps_consented),
                req.latitude if req.driver_gps_consented else None,
                req.longitude if req.driver_gps_consented else None,
                req.vehicle_ble_hash, req.device_tier, req.verification_method, req.verification_ref, now_str,
            ),
        )

        # Tariff compliance check (P2-05)
        tariff_exception = None
        variance = round(req.charge_mwk - approved_charge, 2)
        if abs(variance) > 0.01:
            ex_count = conn.execute("SELECT COUNT(*) AS c FROM Exceptions").fetchone()["c"] + 1
            ex_id = f"EX{ex_count:04d}"
            conn.execute(
                '''INSERT INTO Exceptions VALUES (?, ?, ?, 'Tariff mismatch', ?, 'MWK', 'Open', 'OFF001', ?, 'RULE_TARIFF')''',
                (ex_id, req.operator_id, parcel_id, variance, now_str),
            )
            tariff_exception = {"exception_id": ex_id, "variance_mwk": variance, "approved_charge_mwk": approved_charge}

        append_audit_entry(
            conn, actor["user_id"], actor["role"], req.operator_id, "Register parcel", "Parcel", parcel_id, "Success",
            f"Offline={req.captured_offline}, DeviceTier={req.device_tier}"
        )

        return {
            "status": "created",
            "parcel_id": parcel_id,
            "qr_value": f"QR:{parcel_id}",
            "promised_at": promised_str,
            "approved_charge_mwk": approved_charge,
            "tariff_exception": tariff_exception,
        }


@app.post("/api/v1/parcels/events")
def record_parcel_event(req: ParcelEventRequest, actor: dict = Depends(resolve_actor)):
    if actor["operator_id"] and actor["operator_id"] != req.operator_id:
        raise HTTPException(status_code=403, detail="Tenant isolation violation.")

    with db_session() as conn:
        parcel = conn.execute("SELECT * FROM Parcels WHERE parcel_id = ?", (req.parcel_id,)).fetchone()
        if not parcel:
            raise HTTPException(status_code=404, detail="Parcel not found.")
        if parcel["operator_id"] != req.operator_id:
            raise HTTPException(status_code=403, detail="Parcel belongs to a different operator.")

        idem_key = req.idempotency_key or f"{req.parcel_id}:{req.status}"
        dup = conn.execute("SELECT * FROM Parcel_Events WHERE idempotency_key = ?", (idem_key,)).fetchone()
        if dup:
            return {"status": "duplicate_ignored", "event": dict(dup)}

        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        ev_count = conn.execute("SELECT COUNT(*) AS c FROM Parcel_Events").fetchone()["c"] + 1
        ev_id = f"EV{ev_count:04d}"

        conn.execute(
            '''INSERT INTO Parcel_Events
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Layer 1/3 Event API', ?, ?)''',
            (ev_id, req.parcel_id, req.operator_id, req.status, now_str, req.user_id, req.district, req.collector_name, req.reason, now_str, idem_key),
        )

        collected_at = now_str if req.status == "Collected" else parcel["collected_at"]
        collector_name = req.collector_name if req.status == "Collected" else parcel["collector_name"]
        conn.execute(
            "UPDATE Parcels SET current_status = ?, collected_at = ?, collector_name = ?, proof_reference = COALESCE(?, proof_reference) WHERE parcel_id = ?",
            (req.status, collected_at, collector_name, req.verification_ref, req.parcel_id),
        )

        tel_count = conn.execute("SELECT COUNT(*) AS c FROM Custody_Telemetry").fetchone()["c"] + 1
        conn.execute(
            "INSERT INTO Custody_Telemetry VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"TEL{tel_count:04d}", req.parcel_id, req.operator_id, req.status,
                int(req.driver_gps_consented),
                req.latitude if req.driver_gps_consented else None,
                req.longitude if req.driver_gps_consented else None,
                req.vehicle_ble_hash, int(req.peer_proximity_verified),
                req.device_tier, req.verification_method, req.verification_ref, now_str,
            ),
        )

        notifications_sent = []
        if req.status in ("Arrived at collection point", "Collected"):
            consents = conn.execute("SELECT * FROM Consents WHERE parcel_id = ?", (req.parcel_id,)).fetchall()
            for cns in consents:
                active_consent = bool(cns["consented"]) and not cns["withdrawn_at"]
                n = dispatch_consent_aware_notification(
                    conn, req.operator_id, req.parcel_id, req.status,
                    cns["contact_id"], cns["preferred_channel"], active_consent, cns["consent_id"]
                )
                notifications_sent.append(n)

        append_audit_entry(
            conn, actor["user_id"], actor["role"], req.operator_id, f"Record event: {req.status}", "Parcel", req.parcel_id
        )

        return {"status": "recorded", "event_id": ev_id, "notifications": notifications_sent}


@app.get("/api/v1/parcels")
def list_parcels(
    operator_id: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(default=50, le=500),
    actor: dict = Depends(resolve_actor),
):
    effective_op = actor["operator_id"] or operator_id
    with db_session() as conn:
        query = "SELECT * FROM Parcels WHERE 1=1"
        params = []
        if effective_op:
            query += " AND operator_id = ?"
            params.append(effective_op)
        if search:
            query += " AND (parcel_id LIKE ? OR origin_district LIKE ? OR destination_district LIKE ?)"
            like = f"%{search}%"
            params.extend([like, like, like])
        query += " ORDER BY registered_at DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()
        out = []
        for r in rows:
            p = dict(r)
            p["sla"] = evaluate_parcel_sla(conn, p)
            out.append(p)
        return {"count": len(out), "parcels": out}


@app.get("/api/v1/parcels/{parcel_id}")
def get_parcel_detail(parcel_id: str, actor: dict = Depends(resolve_actor)):
    with db_session() as conn:
        parcel = conn.execute("SELECT * FROM Parcels WHERE parcel_id = ?", (parcel_id,)).fetchone()
        if not parcel:
            raise HTTPException(status_code=404, detail="Parcel not found.")
        if actor["operator_id"] and actor["operator_id"] != parcel["operator_id"]:
            raise HTTPException(status_code=403, detail="Access denied: parcel belongs to another operator.")

        p = dict(parcel)
        p["sla"] = evaluate_parcel_sla(conn, p)
        events = [dict(e) for e in conn.execute("SELECT * FROM Parcel_Events WHERE parcel_id = ? ORDER BY occurred_at ASC", (parcel_id,)).fetchall()]
        telemetry = [dict(t) for t in conn.execute("SELECT * FROM Custody_Telemetry WHERE parcel_id = ? ORDER BY recorded_at ASC", (parcel_id,)).fetchall()]
        notifications = [dict(n) for n in conn.execute("SELECT * FROM Notifications WHERE parcel_id = ?", (parcel_id,)).fetchall()]
        traces = [dict(tr) for tr in conn.execute("SELECT * FROM Traces WHERE parcel_id = ?", (parcel_id,)).fetchall()]

        sender = conn.execute("SELECT * FROM Contacts WHERE contact_id = ?", (p["sender_contact_id"],)).fetchone()
        receiver = conn.execute("SELECT * FROM Contacts WHERE contact_id = ?", (p["receiver_contact_id"],)).fetchone()

        # Apply PII masking for non-MACRA roles
        if actor["role"] == "Customer":
            p["sender_masked"] = {"name": sender["name"], "phone": mask_phone(sender["phone_token"]), "email": mask_email(sender["email"])} if sender else None
            p["receiver_masked"] = {"name": receiver["name"], "phone": mask_phone(receiver["phone_token"]), "email": mask_email(receiver["email"])} if receiver else None

        return {
            "parcel": p,
            "events": events,
            "telemetry": telemetry,
            "notifications": notifications,
            "traces": traces,
        }


# ---------- Layer 3: The Bridge (Format A/B API & CSV Ingestion + Licensing Connector) ----------
@app.post("/api/v1/bridge/ingest")
def ingest_operator_payload(
    format_type: str = Query(..., pattern="^(FORMAT_A|FORMAT_B)$"),
    records: list[dict] = ...,
    operator_id: str = Depends(validate_operator_api_key),
):
    accepted = 0
    rejected = []
    with db_session() as conn:
        for idx, row in enumerate(records):
            if format_type == "FORMAT_A":
                pid = row.get("consignment_no")
                weight_kg = row.get("weight_kg")
                service = row.get("service_name", "Standard")
                origin = row.get("origin")
                dest = row.get("destination")
                charge = row.get("charge_mwk", 0)
                status = row.get("delivery_status", "Registered")
            else:
                pid = row.get("waybill")
                grams = row.get("mass_grams")
                weight_kg = (float(grams) / 1000.0) if grams is not None else None
                prod = str(row.get("product_code", "STD")).upper()
                service = "Express" if prod == "EXP" else "Standard"
                origin = row.get("from_district")
                dest = row.get("to_district")
                charge = row.get("amount_paid", 0)
                status = row.get("state", "Registered")

            if not pid:
                rejected.append({"row": idx, "code": "REQUIRED_PARCEL_ID", "reason": "Missing consignment/waybill ID."})
                continue
            if weight_kg is None or float(weight_kg) <= 0:
                rejected.append({"row": idx, "parcel_id": pid, "code": "INVALID_WEIGHT", "reason": "Weight must be > 0 kg."})
                continue
            if origin not in MALAWI_DISTRICTS or dest not in MALAWI_DISTRICTS:
                rejected.append({"row": idx, "parcel_id": pid, "code": "INVALID_DISTRICT", "reason": f"Unknown district ({origin} -> {dest})."})
                continue

            dup = conn.execute("SELECT parcel_id FROM Parcels WHERE parcel_id = ?", (pid,)).fetchone()
            if dup:
                accepted += 1  # Idempotent acknowledgement
                continue

            now_str = DEFAULT_REFERENCE_TIME.strftime("%Y-%m-%d %H:%M:%S")
            std_id = "STD002" if service == "Express" else "STD001"
            hrs = 10 if service == "Express" else 48
            promised_str = (DEFAULT_REFERENCE_TIME + timedelta(hours=hrs)).strftime("%Y-%m-%d %H:%M:%S")

            conn.execute(
                '''INSERT INTO Parcels
                   (parcel_id, operator_id, agent_user_id, branch_id, service_type, origin_district, destination_district,
                    registered_at, actual_weight_kg, chargeable_weight_kg, pieces, sender_contact_id, receiver_contact_id,
                    tariff_id, charge_mwk, standard_id, promised_at, current_status, collected_at, collector_name,
                    qr_value, proof_reference, captured_offline, synced_at, sync_status, test_case)
                   VALUES (?, ?, 'USR0001', 'BR0001', ?, ?, ?, ?, ?, ?, 1, 'CON0001', 'CON0002', 'TAR0001', ?, ?, ?, ?, NULL, NULL, ?, NULL, 0, ?, 'Synced', ?)''',
                (pid, operator_id, service, origin, dest, now_str, float(weight_kg), float(weight_kg), float(charge), std_id, promised_str, status, f"QR:{pid}", now_str, format_type),
            )
            accepted += 1

        job_cnt = conn.execute("SELECT COUNT(*) AS c FROM Integration_Jobs").fetchone()["c"] + 1
        job_id = f"JOB{job_cnt:04d}"
        conn.execute(
            "INSERT INTO Integration_Jobs VALUES (?, ?, 'Operator feed', ?, 'v1', ?, ?, ?, ?, ?, NULL)",
            (job_id, operator_id, format_type, DEFAULT_REFERENCE_TIME.strftime("%Y-%m-%d %H:%M:%S"), len(records), accepted, len(rejected), "Succeeded" if not rejected else "Partial"),
        )
        append_audit_entry(conn, operator_id, "Operator integration", operator_id, f"Ingest {format_type}", "IntegrationJob", job_id)

    return {"job_id": job_id, "operator_id": operator_id, "submitted": len(records), "accepted": accepted, "rejected": rejected}


@app.post("/api/v1/bridge/upload-csv")
async def ingest_operator_csv(
    format_type: str = Query("FORMAT_B", pattern="^(FORMAT_A|FORMAT_B)$"),
    file: UploadFile = File(...),
    operator_id: str = Depends(validate_operator_api_key),
):
    content = (await file.read()).decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(content))
    rows = list(reader)
    return ingest_operator_payload(format_type=format_type, records=rows, operator_id=operator_id)


@app.post("/api/v1/bridge/licensing/sync")
def sync_licensing_connector(simulate_outage: bool = False, actor: dict = Depends(resolve_actor)):
    with db_session() as conn:
        if simulate_outage:
            conn.execute("UPDATE Licences SET data_freshness = 'Unverified (Sync timeout)'")
            append_audit_entry(conn, actor["user_id"], actor["role"], None, "Licensing sync failed", "Licence", "ALL", "Warning", "Mock licensing interface timeout; marked Unverified.")
            return {
                "status": "unverified_warning",
                "message": "MACRA licensing interface unreachable. Records marked 'Unverified' without falsely flagging operators as unlicensed.",
            }

        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE Licences SET data_freshness = 'Current', last_successful_sync = ?", (now_str,))
        licences = [dict(r) for r in conn.execute("SELECT * FROM Licences").fetchall()]
        append_audit_entry(conn, actor["user_id"], actor["role"], None, "Licensing sync succeeded", "Licence", "ALL")
        return {"status": "synced", "synced_at": now_str, "licences": licences}


# ---------- Layer 4: Consumer Tracking, Consent, Complaints, Satisfaction & Trilingual AI ----------
@app.post("/api/v1/connect/chat")
def consumer_ai_chat(req: ChatRequest):
    return handle_trilingual_chat(req.message, req.parcel_id, req.verification_token, req.language)


@app.post("/api/v1/connect/consent/{consent_id}/withdraw")
def withdraw_consent(consent_id: str):
    with db_session() as conn:
        row = conn.execute("SELECT * FROM Consents WHERE consent_id = ?", (consent_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Consent record not found.")
        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("UPDATE Consents SET consented = 0, withdrawn_at = ? WHERE consent_id = ?", (now_str, consent_id))
        append_audit_entry(conn, row["contact_id"], "Customer", None, "Withdraw notification consent", "Consent", consent_id)
        return {"consent_id": consent_id, "consented": False, "withdrawn_at": now_str}


@app.post("/api/v1/connect/complaints")
def submit_complaint(req: ComplaintCreateRequest):
    with db_session() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM Complaints").fetchone()["c"] + 1
        cmp_id = f"CMP{cnt:04d}"
        now_dt = datetime.utcnow()
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        due_str = (now_dt + timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            '''INSERT INTO Complaints
               VALUES (?, ?, ?, ?, ?, ?, ?, 'Open', 'OFF001', NULL, NULL, 'Operator', ?)''',
            (cmp_id, req.operator_id, req.parcel_id, req.contact_id, req.category, now_str, due_str, req.evidence_reference or f"EVID{cnt:04d}"),
        )
        return {"complaint_id": cmp_id, "status": "Open", "response_due_at": due_str}


@app.post("/api/v1/connect/satisfaction")
def submit_satisfaction(req: SatisfactionRequest):
    with db_session() as conn:
        dup = conn.execute(
            "SELECT * FROM Satisfaction WHERE contact_id = ? AND survey_type = ? AND COALESCE(parcel_id, '') = COALESCE(?, '') AND COALESCE(complaint_id, '') = COALESCE(?, '')",
            (req.contact_id, req.survey_type, req.parcel_id, req.complaint_id),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail="Duplicate satisfaction response blocked.")
        cnt = conn.execute("SELECT COUNT(*) AS c FROM Satisfaction").fetchone()["c"] + 1
        sur_id = f"SUR{cnt:04d}"
        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "INSERT INTO Satisfaction VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (sur_id, req.operator_id, req.parcel_id, req.complaint_id, req.contact_id, req.survey_type, now_str, req.rating_1_to_5, req.feedback),
        )
        return {"survey_id": sur_id, "recorded": True}


# ---------- Layer 5: Regulatory Command Centre, Rules, AI Traces, Overrides & Evidence ----------
@app.get("/api/v1/response/dashboard")
def command_centre_dashboard(
    operator_id: Optional[str] = None,
    district: Optional[str] = None,
    actor: dict = Depends(resolve_actor),
):
    effective_op = actor["operator_id"] or operator_id
    with db_session() as conn:
        q = "SELECT * FROM Parcels WHERE 1=1"
        params = []
        if effective_op:
            q += " AND operator_id = ?"
            params.append(effective_op)
        if district:
            q += " AND (origin_district = ? OR destination_district = ?)"
            params.extend([district, district])

        parcels = [dict(r) for r in conn.execute(q, params).fetchall()]
        total_parcels = len(parcels)
        collected = [p for p in parcels if p["current_status"] == "Collected"]
        minor_delays = []
        serious_delays = []
        at_risk = []
        auto_traces = []

        for p in parcels:
            sla = evaluate_parcel_sla(conn, p)
            if sla["sla_state"] == "Minor delay":
                minor_delays.append({**p, "sla": sla})
                tr = trigger_automated_ai_trace_if_needed(conn, p, sla)
                if tr:
                    auto_traces.append(tr)
            elif sla["sla_state"] == "Serious delay":
                serious_delays.append({**p, "sla": sla})
            elif sla["sla_state"] == "At risk":
                at_risk.append({**p, "sla": sla})

        alerts_q = "SELECT * FROM Alerts" + (" WHERE operator_id = ?" if effective_op else "")
        alerts = [dict(r) for r in conn.execute(alerts_q, ([effective_op] if effective_op else [])).fetchall()]

        exc_q = "SELECT * FROM Exceptions" + (" WHERE operator_id = ?" if effective_op else "")
        exceptions = [dict(r) for r in conn.execute(exc_q, ([effective_op] if effective_op else [])).fetchall()]

        ops = [dict(r) for r in conn.execute("SELECT * FROM Operators").fetchall()]
        if effective_op:
            ops = [o for o in ops if o["operator_id"] == effective_op]
        risk_scores = [compute_explainable_risk(conn, o["operator_id"]) for o in ops]

        licences = [dict(r) for r in conn.execute("SELECT * FROM Licences").fetchall()]
        rev_rec = [dict(r) for r in conn.execute("SELECT * FROM Revenue_Reconciliation").fetchall()]
        fee_rec = [dict(r) for r in conn.execute("SELECT * FROM Fee_Reconciliation").fetchall()]
        traces = [dict(r) for r in conn.execute("SELECT * FROM Traces ORDER BY opened_at DESC").fetchall()]
        corrective = [dict(r) for r in conn.execute("SELECT * FROM Corrective_Actions").fetchall()]
        audit_status = verify_audit_chain(conn)

        return {
            "as_of_utc": DEFAULT_REFERENCE_TIME.strftime("%Y-%m-%d %H:%M:%S"),
            "kpis": {
                "total_parcels": total_parcels,
                "collected_parcels": len(collected),
                "at_risk_count": len(at_risk),
                "minor_delay_count": len(minor_delays),
                "serious_delay_count": len(serious_delays),
                "open_alerts": sum(1 for a in alerts if a["status"] == "Open"),
                "tariff_exceptions": len(exceptions),
            },
            "minor_delays": minor_delays[:15],
            "serious_delays": serious_delays[:15],
            "alerts": alerts,
            "exceptions": exceptions[:20],
            "risk_scores": risk_scores,
            "licences": licences,
            "revenue_reconciliation": rev_rec,
            "fee_reconciliation": fee_rec,
            "traces": traces,
            "corrective_actions": corrective,
            "audit_integrity": audit_status,
        }


@app.patch("/api/v1/response/rules/{rule_id}")
def update_configurable_rule(rule_id: str, req: RuleUpdateRequest, actor: dict = Depends(resolve_actor)):
    if actor["role"] not in ("MACRA administrator", "MACRA officer"):
        raise HTTPException(status_code=403, detail="Only MACRA officers/admins can modify regulatory thresholds.")
    with db_session() as conn:
        row = conn.execute("SELECT * FROM Rules WHERE rule_id = ?", (rule_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Rule not found.")
        conn.execute("UPDATE Rules SET value = ? WHERE rule_id = ?", (req.value, rule_id))
        append_audit_entry(conn, actor["user_id"], actor["role"], None, f"Update rule {rule_id} -> {req.value}", "Rule", rule_id)
        return {"rule_id": rule_id, "new_value": req.value}


@app.post("/api/v1/response/alerts/{alert_id}/acknowledge")
def acknowledge_alert(alert_id: str, assign_to: Optional[str] = None, actor: dict = Depends(resolve_actor)):
    if actor["role"] not in ("MACRA administrator", "MACRA officer"):
        raise HTTPException(status_code=403, detail="Only MACRA personnel can acknowledge regulatory alerts.")
    with db_session() as conn:
        row = conn.execute("SELECT * FROM Alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Alert not found.")
        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        owner = assign_to or actor["user_id"]
        conn.execute(
            "UPDATE Alerts SET status = 'Acknowledged', acknowledged_at = ?, owner_user_id = ? WHERE alert_id = ?",
            (now_str, owner, alert_id),
        )
        append_audit_entry(conn, actor["user_id"], actor["role"], row["operator_id"], "Acknowledge & assign alert", "Alert", alert_id)
        return {"alert_id": alert_id, "status": "Acknowledged", "owner_user_id": owner, "acknowledged_at": now_str}


@app.post("/api/v1/response/traces/{trace_id}/override")
def override_ai_trace(trace_id: str, reason: str = Query(...), actor: dict = Depends(resolve_actor)):
    if actor["role"] not in ("MACRA administrator", "MACRA officer"):
        raise HTTPException(status_code=403, detail="Only MACRA officers can override AI traces.")
    with db_session() as conn:
        row = conn.execute("SELECT * FROM Traces WHERE trace_id = ?", (trace_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Trace not found.")
        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        conn.execute(
            "UPDATE Traces SET status = 'Overridden by Officer', human_override = 1, closed_at = ? WHERE trace_id = ?",
            (now_str, trace_id),
        )
        append_audit_entry(conn, actor["user_id"], actor["role"], row["operator_id"], "Human override of AI trace", "Trace", trace_id, "Success", reason)
        return {"trace_id": trace_id, "status": "Overridden by Officer", "human_override": True}


@app.post("/api/v1/response/corrective-actions")
def create_corrective_action(req: CorrectiveActionRequest, actor: dict = Depends(resolve_actor)):
    if actor["role"] not in ("MACRA administrator", "MACRA officer"):
        raise HTTPException(status_code=403, detail="Only MACRA officers can issue corrective actions.")
    with db_session() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM Corrective_Actions").fetchone()["c"] + 1
        act_id = f"CA{cnt:04d}"
        now_dt = datetime.utcnow()
        conn.execute(
            "INSERT INTO Corrective_Actions VALUES (?, ?, ?, ?, ?, ?, ?, 'Open', '2026-10', '2026-11', 0.85, 0.92)",
            (act_id, req.operator_id, req.alert_id or "AL0001", now_dt.strftime("%Y-%m-%d %H:%M:%S"), (now_dt + timedelta(days=req.due_days)).strftime("%Y-%m-%d"), actor["user_id"], req.required_action),
        )
        append_audit_entry(conn, actor["user_id"], actor["role"], req.operator_id, "Issue corrective action", "CorrectiveAction", act_id)
        return {"action_id": act_id, "status": "Open"}


@app.get("/api/v1/response/evidence/{parcel_id}")
def export_parcel_evidence(parcel_id: str, actor: dict = Depends(resolve_actor)):
    with db_session() as conn:
        parcel = conn.execute("SELECT * FROM Parcels WHERE parcel_id = ?", (parcel_id,)).fetchone()
        if not parcel:
            raise HTTPException(status_code=404, detail="Parcel not found.")
        if actor["operator_id"] and actor["operator_id"] != parcel["operator_id"]:
            raise HTTPException(status_code=403, detail="Tenant isolation violation.")

        events = [dict(r) for r in conn.execute("SELECT * FROM Parcel_Events WHERE parcel_id = ?", (parcel_id,)).fetchall()]
        notifs = [dict(r) for r in conn.execute("SELECT * FROM Notifications WHERE parcel_id = ?", (parcel_id,)).fetchall()]
        traces = [dict(r) for r in conn.execute("SELECT * FROM Traces WHERE parcel_id = ?", (parcel_id,)).fetchall()]
        telemetry = [dict(r) for r in conn.execute("SELECT * FROM Custody_Telemetry WHERE parcel_id = ?", (parcel_id,)).fetchall()]
        audit = [dict(r) for r in conn.execute("SELECT * FROM Tamper_Proof_Audit_Chain WHERE entity_id = ?", (parcel_id,)).fetchall()]

        append_audit_entry(conn, actor["user_id"], actor["role"], parcel["operator_id"], "Export parcel evidence bundle", "Parcel", parcel_id)

        return {
            "exported_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
            "exported_by": actor["user_id"],
            "parcel": dict(parcel),
            "sla_evaluation": evaluate_parcel_sla(conn, dict(parcel)),
            "custody_events": events,
            "proximity_and_handover_telemetry": telemetry,
            "notifications": notifs,
            "ai_and_officer_traces": traces,
            "audit_trail": audit,
        }


@app.get("/api/v1/response/audit-chain")
def get_audit_chain(actor: dict = Depends(resolve_actor)):
    if actor["role"] not in ("MACRA administrator", "MACRA officer"):
        raise HTTPException(status_code=403, detail="Only MACRA officers can inspect full sector audit trails.")
    with db_session() as conn:
        integrity = verify_audit_chain(conn)
        entries = [dict(r) for r in conn.execute("SELECT * FROM Tamper_Proof_Audit_Chain ORDER BY seq_id DESC LIMIT 50").fetchall()]
        return {"integrity": integrity, "entries": entries}
