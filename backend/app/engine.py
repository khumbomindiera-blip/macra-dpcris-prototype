from datetime import datetime, timedelta
from backend.app.security import append_audit_entry

# Snapshot reference time aligned with DPCRIS DUMMY DATA.xlsx (17 Nov 2026 10:00 CAT / 08:00 UTC)
DEFAULT_REFERENCE_TIME = datetime(2026, 11, 17, 8, 0, 0)

MALAWI_DISTRICTS = [
    "Balaka", "Blantyre", "Chikwawa", "Chiradzulu", "Chitipa", "Dedza", "Dowa",
    "Karonga", "Kasungu", "Likoma", "Lilongwe", "Machinga", "Mangochi", "Mchinji",
    "Mulanje", "Mwanza", "Mzimba", "Mzuzu", "Neno", "Nkhata Bay", "Nkhotakota",
    "Nsanje", "Ntcheu", "Ntchisi", "Phalombe", "Rumphi", "Salima", "Thyolo", "Zomba"
]


def get_rule_value(conn, rule_id: str, default_val: float) -> float:
    row = conn.execute("SELECT value FROM Rules WHERE rule_id = ?", (rule_id,)).fetchone()
    return float(row["value"]) if row else default_val


def lookup_applicable_tariff(conn, operator_id: str, service_type: str, weight_kg: float, reg_time: str) -> dict | None:
    rows = conn.execute(
        '''SELECT * FROM Tariffs
           WHERE operator_id = ? AND service_type = ?
             AND ? > weight_min_exclusive_kg AND ? <= weight_max_inclusive_kg
           ORDER BY effective_from DESC''',
        (operator_id, service_type, weight_kg, weight_kg),
    ).fetchall()
    for r in rows:
        if r["effective_from"] <= reg_time <= r["effective_to"]:
            return dict(r)
    return dict(rows[0]) if rows else None


def evaluate_parcel_sla(conn, parcel: dict, ref_time: datetime = DEFAULT_REFERENCE_TIME) -> dict:
    minor_limit_hrs = get_rule_value(conn, "RULE_DELAY", 4.0)
    near_risk_hrs = get_rule_value(conn, "RULE_NEAR", 2.0)

    status = parcel["current_status"]
    promised_str = parcel.get("promised_at")
    if not promised_str:
        return {"sla_state": "Unknown", "delay_hours": 0.0, "explain": "No promised delivery timestamp."}

    promised_dt = datetime.strptime(promised_str[:19], "%Y-%m-%d %H:%M:%S")

    if status in ("Collected", "Returned", "Cancelled"):
        collected_str = parcel.get("collected_at")
        if collected_str and str(collected_str) != "None":
            comp_dt = datetime.strptime(str(collected_str)[:19], "%Y-%m-%d %H:%M:%S")
            diff_hrs = round((comp_dt - promised_dt).total_seconds() / 3600.0, 2)
            if diff_hrs <= 0:
                return {"sla_state": "On time (Completed)", "delay_hours": 0.0, "explain": "Collected within service standard."}
            return {"sla_state": "Completed late", "delay_hours": diff_hrs, "explain": f"Collected {diff_hrs}h after promised deadline."}
        return {"sla_state": status, "delay_hours": 0.0, "explain": f"Closed in state: {status}."}

    # Open parcel evaluation against reference clock
    delta_hrs = round((ref_time - promised_dt).total_seconds() / 3600.0, 2)
    if delta_hrs > minor_limit_hrs:
        return {
            "sla_state": "Serious delay",
            "delay_hours": delta_hrs,
            "explain": f"Exceeded promised delivery by {delta_hrs}h (> {minor_limit_hrs}h serious threshold). Officer intervention required.",
        }
    elif delta_hrs > 0:
        return {
            "sla_state": "Minor delay",
            "delay_hours": delta_hrs,
            "explain": f"Exceeded promised delivery by {delta_hrs}h (<= {minor_limit_hrs}h minor threshold). Automated AI trace eligible.",
        }
    elif abs(delta_hrs) <= near_risk_hrs:
        return {
            "sla_state": "At risk",
            "delay_hours": 0.0,
            "explain": f"Due within {round(abs(delta_hrs), 2)}h (inside {near_risk_hrs}h warning window).",
        }
    return {
        "sla_state": "On time",
        "delay_hours": 0.0,
        "explain": f"{round(abs(delta_hrs), 2)}h remaining before promised delivery.",
    }


def compute_explainable_risk(conn, operator_id: str) -> dict:
    # Combines licensing, fee, delay, tariff, and complaint indicators transparently (Rule RULE_SCORE: 100 max)
    lic = conn.execute("SELECT * FROM Licences WHERE operator_id = ?", (operator_id,)).fetchone()
    licence_points = 0
    reasons = []
    data_warnings = []

    if not lic:
        licence_points = 15
        data_warnings.append("Licence record missing; marked Unverified (does not prove unlicensed operation).")
    elif lic["data_freshness"] != "Current":
        licence_points = 10
        data_warnings.append(f"Licence snapshot freshness is {lic['data_freshness']}; verify against MACRA registry.")
    elif lic["licence_status"] != "Active":
        licence_points = 30
        reasons.append(f"Licence status is '{lic['licence_status']}' (valid until {lic['valid_until']}) (+30 pts).")

    unpaid = conn.execute(
        "SELECT COALESCE(SUM(outstanding_mwk), 0) AS bal FROM Fee_Reconciliation WHERE operator_id = ?",
        (operator_id,),
    ).fetchone()["bal"]
    fee_points = 20 if unpaid > 0 else 0
    if fee_points:
        reasons.append(f"Outstanding regulatory fee balance of MWK {unpaid:,.0f} (+20 pts).")

    parcels = conn.execute("SELECT * FROM Parcels WHERE operator_id = ?", (operator_id,)).fetchall()
    delayed_count = 0
    for p in parcels:
        sla = evaluate_parcel_sla(conn, dict(p))
        if sla["sla_state"] in ("Minor delay", "Serious delay"):
            delayed_count += 1
    delay_points = 20 if delayed_count >= 2 else (10 if delayed_count == 1 else 0)
    if delay_points:
        reasons.append(f"{delayed_count} open consignment(s) breaching service-standard delivery window (+{delay_points} pts).")

    tariff_exc = conn.execute(
        "SELECT COUNT(*) AS cnt FROM Exceptions WHERE operator_id = ? AND status = 'Open'",
        (operator_id,),
    ).fetchone()["cnt"]
    tariff_points = 15 if tariff_exc > 0 else 0
    if tariff_points:
        reasons.append(f"{tariff_exc} open tariff variance exception(s) detected (+15 pts).")

    open_cmp = conn.execute(
        "SELECT COUNT(*) AS cnt FROM Complaints WHERE operator_id = ? AND status != 'Closed'",
        (operator_id,),
    ).fetchone()["cnt"]
    complaint_points = 15 if open_cmp >= 3 else (5 if open_cmp > 0 else 0)
    if complaint_points:
        reasons.append(f"{open_cmp} unresolved consumer complaint(s) (+{complaint_points} pts).")

    total = licence_points + fee_points + delay_points + tariff_points + complaint_points
    band = "High" if total >= 65 else ("Medium" if total >= 30 else "Low")

    return {
        "operator_id": operator_id,
        "rule_version": "RULE_SCORE:v1",
        "breakdown": {
            "licence_points": licence_points,
            "fee_points": fee_points,
            "delay_points": delay_points,
            "tariff_points": tariff_points,
            "complaint_points": complaint_points,
        },
        "total_score": total,
        "risk_band": band,
        "reasons": reasons or ["All monitored regulatory indicators within acceptable thresholds."],
        "data_quality_warnings": data_warnings,
    }


def dispatch_consent_aware_notification(
    conn,
    operator_id: str,
    parcel_id: str,
    event_type: str,
    recipient_id: str,
    preferred_channel: str,
    consented: bool,
    consent_id: str,
) -> dict:
    dedup_key = f"{parcel_id}:{event_type}:{recipient_id}"
    existing = conn.execute(
        "SELECT * FROM Notifications WHERE deduplication_key = ?", (dedup_key,)
    ).fetchone()
    if existing:
        return dict(existing)

    count = conn.execute("SELECT COUNT(*) AS c FROM Notifications").fetchone()["c"] + 1
    notif_id = f"NOT{count:04d}"
    created_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    status = "Delivered" if consented else "Suppressed - no consent"
    attempts = 1 if consented else 0

    conn.execute(
        '''INSERT INTO Notifications
           (notification_id, operator_id, parcel_id, complaint_id, event_type, recipient_id, channel, created_at, delivery_status, attempt_count, deduplication_key, consent_id)
           VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (notif_id, operator_id, parcel_id, event_type, recipient_id, preferred_channel, created_at, status, attempts, dedup_key, consent_id),
    )
    return {
        "notification_id": notif_id,
        "parcel_id": parcel_id,
        "event_type": event_type,
        "recipient_id": recipient_id,
        "channel": preferred_channel,
        "delivery_status": status,
        "deduplication_key": dedup_key,
    }


def trigger_automated_ai_trace_if_needed(conn, parcel: dict, sla: dict) -> dict | None:
    if sla["sla_state"] != "Minor delay":
        return None
    existing = conn.execute(
        "SELECT * FROM Traces WHERE parcel_id = ? AND status = 'Open'", (parcel["parcel_id"],)
    ).fetchone()
    if existing:
        return dict(existing)

    cnt = conn.execute("SELECT COUNT(*) AS c FROM Traces").fetchone()["c"] + 1
    trace_id = f"TR{cnt:04d}"
    opened_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    req_text = (
        f"Automated AI Trace: Consignment {parcel['parcel_id']} is {sla['delay_hours']}h past promised delivery "
        f"({parcel['promised_at']}). Operator {parcel['operator_id']} requested to confirm custody scan within 2 hours."
    )
    conn.execute(
        '''INSERT INTO Traces
           (trace_id, parcel_id, operator_id, opened_at, initiator, status, channel, request_text, closed_at, human_override, trigger_rule)
           VALUES (?, ?, ?, ?, 'AI', 'Open', 'Existing operator messaging', ?, NULL, 0, 'RULE_DELAY')''',
        (trace_id, parcel["parcel_id"], parcel["operator_id"], opened_at, req_text),
    )
    append_audit_entry(
        conn,
        actor_id="AI_ENGINE",
        actor_role="System AI",
        operator_id=parcel["operator_id"],
        action="Initiate automated AI trace",
        entity_type="Trace",
        entity_id=trace_id,
        outcome="Success",
        reason=sla["explain"],
    )
    return {"trace_id": trace_id, "parcel_id": parcel["parcel_id"], "initiator": "AI", "request_text": req_text}
