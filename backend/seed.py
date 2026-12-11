import datetime
import hashlib
import os
import sqlite3
import sys
import openpyxl

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from backend.app.db import DB_PATH, EXCEL_PATH


def seed_database(db_path: str = DB_PATH, excel_path: str = EXCEL_PATH) -> dict:
    if os.path.exists(db_path):
        os.remove(db_path)

    wb = openpyxl.load_workbook(excel_path, data_only=True)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    summary = {}

    skip_sheets = {"ReadMe", "Data_Dictionary"}
    for sheet_name in wb.sheetnames:
        if sheet_name in skip_sheets:
            continue
        ws = wb[sheet_name]
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            continue
        headers = [str(h).strip() if h is not None else f"col_{i}" for i, h in enumerate(rows[0])]
        data_rows = rows[1:]

        col_defs = ", ".join([f'"{h}" TEXT' for h in headers])
        cur.execute(f'CREATE TABLE IF NOT EXISTS "{sheet_name}" ({col_defs})')

        placeholders = ", ".join(["?"] * len(headers))
        quoted_cols = ", ".join([f'"{h}"' for h in headers])
        inserted = 0
        for r in data_rows:
            if all(v is None for v in r):
                continue
            cleaned = []
            for v in r:
                if isinstance(v, datetime.datetime):
                    cleaned.append(v.strftime("%Y-%m-%d %H:%M:%S"))
                elif isinstance(v, datetime.date):
                    cleaned.append(v.strftime("%Y-%m-%d"))
                elif v is None:
                    cleaned.append(None)
                else:
                    cleaned.append(str(v))
            cur.execute(f'INSERT INTO "{sheet_name}" ({quoted_cols}) VALUES ({placeholders})', cleaned)
            inserted += 1
        summary[sheet_name] = inserted

    cur.execute('''
    CREATE TABLE IF NOT EXISTS Operator_API_Keys (
        api_key TEXT PRIMARY KEY,
        operator_id TEXT NOT NULL,
        label TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    ''')
    demo_keys = [
        ("op1-live-key-2026", "OP0001", "Demo Operator A Primary Key", 1, "2026-11-01 08:00:00"),
        ("op2-live-key-2026", "OP0002", "Demo Operator B Primary Key", 1, "2026-11-01 08:00:00"),
        ("op3-live-key-2026", "OP0003", "Demo Operator C Primary Key", 1, "2026-11-01 08:00:00"),
        ("op-revoked-key-000", "OP0001", "Revoked Legacy Key", 0, "2026-10-01 08:00:00"),
    ]
    cur.executemany("INSERT OR REPLACE INTO Operator_API_Keys VALUES (?, ?, ?, ?, ?)", demo_keys)

    cur.execute('''
    CREATE TABLE IF NOT EXISTS Custody_Telemetry (
        telemetry_id TEXT PRIMARY KEY,
        parcel_id TEXT NOT NULL,
        operator_id TEXT NOT NULL,
        event_status TEXT NOT NULL,
        driver_gps_consented INTEGER NOT NULL DEFAULT 0,
        latitude REAL,
        longitude REAL,
        vehicle_ble_hash TEXT,
        peer_proximity_verified INTEGER NOT NULL DEFAULT 0,
        device_tier TEXT NOT NULL DEFAULT 'KEYPAD_OTP',
        verification_method TEXT NOT NULL,
        verification_ref TEXT,
        recorded_at TEXT NOT NULL
    )
    ''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS Tamper_Proof_Audit_Chain (
        seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
        audit_id TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        actor_role TEXT NOT NULL,
        operator_id TEXT,
        action TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        outcome TEXT NOT NULL,
        reason TEXT,
        prev_hash TEXT NOT NULL,
        entry_hash TEXT NOT NULL
    )
    ''')

    existing_audits = cur.execute("SELECT * FROM Audit_Log ORDER BY audit_id").fetchall()
    prev_hash = "0" * 64
    for row in existing_audits:
        payload = f"{row[0]}|{row[1]}|MACRA officer|{row[2]}|{row[3]}|{row[4]}|{row[5]}|{row[6]}|{row[7]}|{row[8]}|{prev_hash}"
        entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        cur.execute(
            '''INSERT INTO Tamper_Proof_Audit_Chain
               (audit_id, actor_id, actor_role, operator_id, action, entity_type, entity_id, occurred_at, outcome, reason, prev_hash, entry_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (row[0], row[1], "MACRA officer", row[2], row[3], row[4], row[5], row[6], row[7], row[8], prev_hash, entry_hash),
        )
        prev_hash = entry_hash

    cur.execute("CREATE INDEX IF NOT EXISTS idx_parcels_op ON Parcels(operator_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_events_parcel ON Parcel_Events(parcel_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_alerts_op ON Alerts(operator_id)")

    conn.commit()
    conn.close()
    return summary


if __name__ == "__main__":
    counts = seed_database()
    print(f"Seeded {DB_PATH} successfully from {EXCEL_PATH}:")
    for k, v in counts.items():
        print(f"  - {k}: {v} rows")

