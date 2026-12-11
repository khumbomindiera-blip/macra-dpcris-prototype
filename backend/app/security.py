import hashlib
import time
from collections import defaultdict
from datetime import datetime, timezone
from fastapi import Header, HTTPException
from backend.app.db import db_session

# Simple in-memory sliding-window rate limiter per API key / actor
_RATE_WINDOW_SEC = 60
_RATE_MAX_REQUESTS = 120
_request_log = defaultdict(list)


def check_rate_limit(identifier: str):
    now = time.time()
    window_start = now - _RATE_WINDOW_SEC
    recent = [t for t in _request_log[identifier] if t >= window_start]
    if len(recent) >= _RATE_MAX_REQUESTS:
        raise HTTPException(status_code=429, detail="Rate limit exceeded. Retry later.")
    recent.append(now)
    _request_log[identifier] = recent


def append_audit_entry(
    conn,
    actor_id: str,
    actor_role: str,
    operator_id: str | None,
    action: str,
    entity_type: str,
    entity_id: str,
    outcome: str = "Success",
    reason: str = "",
) -> dict:
    occurred_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    last = conn.execute(
        "SELECT seq_id, entry_hash FROM Tamper_Proof_Audit_Chain ORDER BY seq_id DESC LIMIT 1"
    ).fetchone()
    prev_hash = last["entry_hash"] if last else ("0" * 64)
    next_num = (last["seq_id"] + 1) if last else 1
    audit_id = f"AUD{next_num:04d}"

    payload = f"{audit_id}|{actor_id}|{actor_role}|{operator_id}|{action}|{entity_type}|{entity_id}|{occurred_at}|{outcome}|{reason}|{prev_hash}"
    entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    conn.execute(
        '''INSERT INTO Tamper_Proof_Audit_Chain
           (audit_id, actor_id, actor_role, operator_id, action, entity_type, entity_id, occurred_at, outcome, reason, prev_hash, entry_hash)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (audit_id, actor_id, actor_role, operator_id, action, entity_type, entity_id, occurred_at, outcome, reason, prev_hash, entry_hash),
    )
    return {"audit_id": audit_id, "entry_hash": entry_hash, "occurred_at": occurred_at}


def verify_audit_chain(conn) -> dict:
    rows = conn.execute("SELECT * FROM Tamper_Proof_Audit_Chain ORDER BY seq_id ASC").fetchall()
    prev_hash = "0" * 64
    for r in rows:
        payload = f"{r['audit_id']}|{r['actor_id']}|{r['actor_role']}|{r['operator_id']}|{r['action']}|{r['entity_type']}|{r['entity_id']}|{r['occurred_at']}|{r['outcome']}|{r['reason']}|{prev_hash}"
        expected = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if r["prev_hash"] != prev_hash or r["entry_hash"] != expected:
            return {"valid": False, "broken_at_audit_id": r["audit_id"], "checked_records": len(rows)}
        prev_hash = expected
    return {"valid": True, "checked_records": len(rows), "head_hash": prev_hash}


def mask_phone(token_or_phone: str | None) -> str:
    if not token_or_phone:
        return "***"
    if len(token_or_phone) <= 6:
        return "***" + token_or_phone[-2:]
    return token_or_phone[:5] + "****" + token_or_phone[-3:]


def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return "***@***"
    user, domain = email.split("@", 1)
    prefix = user[:2] if len(user) >= 2 else user[:1]
    return f"{prefix}***@{domain}"


def resolve_actor(
    x_role: str = Header(default="MACRA officer"),
    x_operator_id: str | None = Header(default=None),
    x_user_id: str = Header(default="OFF001"),
    x_mfa_verified: str = Header(default="true"),
) -> dict:
    check_rate_limit(f"{x_role}:{x_user_id}")
    allowed_roles = {
        "MACRA administrator",
        "MACRA officer",
        "Operator administrator",
        "Operator agent",
        "Customer",
    }
    if x_role not in allowed_roles:
        raise HTTPException(status_code=403, detail=f"Unsupported role: {x_role}")

    if x_role in {"MACRA administrator", "MACRA officer"} and x_mfa_verified.lower() != "true":
        raise HTTPException(status_code=401, detail="Multi-factor authentication (MFA) required for MACRA officers.")

    if x_role in {"Operator administrator", "Operator agent"} and not x_operator_id:
        raise HTTPException(status_code=403, detail="Operator tenant header (X-Operator-Id) is required.")

    return {
        "role": x_role,
        "operator_id": x_operator_id,
        "user_id": x_user_id,
        "mfa_verified": x_mfa_verified.lower() == "true",
    }


def validate_operator_api_key(x_api_key: str = Header(...)) -> str:
    check_rate_limit(f"apikey:{x_api_key}")
    with db_session() as conn:
        row = conn.execute(
            "SELECT operator_id, active FROM Operator_API_Keys WHERE api_key = ?", (x_api_key,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="Invalid operator API key.")
        if int(row["active"]) != 1:
            raise HTTPException(status_code=403, detail="Operator API key has been revoked.")
        return row["operator_id"]
