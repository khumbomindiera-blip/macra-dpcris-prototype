# MACRA DPCRIS v2
## Digital Postal and Courier Regulatory Information System

**Developed by:** MIND ERA Innovations  
**Challenge:** MACRA Digital Innovation Challenge — Track 1  
**Project status:** Functional demonstration prototype

DPCRIS is a digital regulatory information system prototype for the postal and courier sector in Malawi. It brings together parcel movement, operator operations, tariff monitoring, consumer experience and regulatory oversight in one application.

The prototype is designed around the MACRA Track 1 simulated dataset and demonstrates how connected sector records can support service transparency, compliance monitoring and evidence-based regulatory decision-making.

> **Demonstration notice:** This repository uses simulated data and demonstration authentication. It is a prototype, not a production MACRA system. Synthetic operators, people, licences, transactions, tariffs and financial amounts must not be treated as real records or official regulatory determinations.

## 1. What the prototype includes

### Public and industry workspace
- Sender and receiver parcel tracking.
- Parcel status and movement history.
- QR-based parcel identification.
- Driver and delivery-agent handover workflows.
- Operator operational workspace.
- Batch operator manifest ingestion in Format A and Format B.

### MACRA regulatory command centre
- Sector-wide parcel monitoring.
- Operator performance indicators and explainable risk scoring.
- Tariff discrepancy and exception monitoring.
- Service-level agreement (SLA) delay monitoring.
- Regulatory alerts and corrective-action workflows.
- Licensing information and simulated licensing synchronisation.
- Hash-linked audit-chain integrity verification.
- Parcel evidence export.

### Consumer experience
- English, Chichewa and Tumbuka interface support.
- OTP-verified parcel assistance (demonstration OTP only).
- Complaint submission.
- Consent-aware notification records.
- Customer satisfaction recording.

## 2. Technology

| Layer | Technology |
|---|---|
| Frontend | HTML, CSS, JavaScript, Tailwind CSS |
| Backend API | Python, FastAPI |
| Database | SQLite |
| Workbook ingestion | OpenPyXL |
| API specification | FastAPI / OpenAPI |
| Automated tests | Pytest, FastAPI TestClient |

The frontend is currently served by the FastAPI application from `frontend/index.html`. The backend is organised under `backend/app/`.

## 3. Repository structure

```text
macra-dpcris-prototype/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── engine.py
│   │   ├── security.py
│   │   ├── chatbot.py
│   │   └── db.py
│   ├── seed.py
│   └── requirements.txt
├── data/
│   ├── DPCRIS DUMMY DATA.xlsx
│   └── DPCRIS DUMMY DATA(Catalogue).csv
├── frontend/
│   └── index.html
├── tests/
│   └── test_dpcris_acceptance.py
├── requirements.txt
└── README.md
```

## 4. Run locally

### Requirements
- Python 3.10 or later.
- pip.

### Windows (PowerShell)

```powershell
git clone https://github.com/khumbomindiera-blip/macra-dpcris-prototype.git
cd macra-dpcris-prototype

python -m venv .venv
.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
pip install -r requirements.txt

uvicorn backend.app.main:app --reload
```

### Linux / macOS

```bash
git clone https://github.com/khumbomindiera-blip/macra-dpcris-prototype.git
cd macra-dpcris-prototype

python3 -m venv .venv
source .venv/bin/activate

python -m pip install --upgrade pip
pip install -r requirements.txt

uvicorn backend.app.main:app --reload
```

Open:
- Application: http://127.0.0.1:8000
- Interactive API documentation: http://127.0.0.1:8000/docs

Run the server command from the repository root. The database seeding code expects the supplied workbook at `data/DPCRIS DUMMY DATA.xlsx`.

### Database initialisation

On application startup, the backend seeds the SQLite database from the Excel workbook if the configured database file does not already exist. The default database path is `dpcris_prototype.db` in the repository root.

The seeding function currently deletes and rebuilds the target database when explicitly run. **Do not run `python backend/seed.py` against a database containing records you need to preserve.** Use a backup or a separate test database when reseeding.

To use a different database path, set `DPCRIS_DB_PATH` before starting the application. The workbook path can be configured with `DPCRIS_EXCEL_PATH`.

## 5. Simulated dataset

The supplied MACRA Track 1 dataset is a connected, privacy-protected simulation. The workbook contains modules covering operator authorisation, tariffs, service delivery, parcel movement, customer experience, performance monitoring and regulatory intelligence.

The project uses linked identifiers such as operator IDs, parcel IDs, licence IDs and complaint IDs to connect records across modules.

The prototype's SLA engine uses a reference timestamp aligned with the dataset snapshot: **17 November 2026, 10:00 CAT (08:00 UTC)**. This is a fixed demonstration reference time, not a live clock.

The CSV catalogue and Excel workbook are included as supplied project data. Preserve their original identifiers and values when preparing demonstrations.

## 6. API route overview

The API is versioned under `/api/v1`.

| Route | Purpose |
|---|---|
| `GET /api/v1/meta` | Retrieve districts, operators, tariffs, rules and scenario metadata |
| `GET /api/v1/parcels` | Search/list parcel records |
| `POST /api/v1/parcels` | Register a parcel |
| `GET /api/v1/parcels/{parcel_id}` | Retrieve parcel details and related history |
| `POST /api/v1/parcels/events` | Record a parcel movement event |
| `POST /api/v1/bridge/ingest` | Ingest operator records in Format A or B |
| `POST /api/v1/bridge/upload-csv` | Upload a CSV manifest |
| `POST /api/v1/connect/chat` | Consumer assistant endpoint |
| `POST /api/v1/connect/complaints` | Submit a complaint |
| `GET /api/v1/response/dashboard` | Retrieve regulatory dashboard data |
| `GET /api/v1/response/audit-chain` | Verify and inspect the audit chain |
| `GET /api/v1/response/evidence/{parcel_id}` | Export parcel evidence |

See `/docs` for the complete live API schema and request models.

## 7. Automated tests

From the repository root, with dependencies installed:

```bash
pytest -q
```

The current acceptance suite covers:
- Operator tenant access isolation.
- SLA delay detection, automated trace generation and audit-chain validity.
- Format A and Format B ingestion, validation and revoked-key rejection.
- Trilingual assistant verification and basic guardrails.

Passing this suite is evidence for those tested cases only; it does not establish complete functional, security or production readiness.

## 8. Demonstration authentication and security limitations

The prototype includes role-based request handling, operator API-key checks, a demonstration OTP, an in-memory rate limiter and hash-linked audit records. These are demonstration mechanisms and must not be represented as production-grade identity or security infrastructure.

In particular:
- Role identity is currently supplied through request headers; this is not a production login or session system.
- The OTP `4182` is a public demonstration code, not a secure one-time credential.
- Seeded operator API keys are demonstration credentials. Never reuse them in a live environment.
- The rate limiter is process-local and does not coordinate across multiple application workers.
- CORS is currently permissive and should be restricted before deployment.
- A hash-linked audit chain can detect certain record changes, but by itself does not make the database independently immutable.
- The prototype uses SQLite; production deployment would require a reviewed database, backup, access-control and operational architecture.

Before production use, complete a security review covering authentication and authorisation, secrets management, encryption in transit and at rest, database permissions, audit retention, backup/recovery, logging, rate limiting, dependency management and penetration testing.

## 9. Development and contribution

DPCRIS is being developed by MIND ERA Innovations for the MACRA Digital Innovation Challenge, Track 1. Improvements should preserve the supplied dataset, its identifiers and the tested end-to-end workflows.

When changing the application:
1. Make changes in small, reviewable steps.
2. Run the acceptance tests after each meaningful change.
3. Test the affected user journey in the browser.
4. Clearly distinguish implemented functionality from roadmap items and simulated integrations.

## 10. Project links

- GitHub repository: https://github.com/khumbomindiera-blip/macra-dpcris-prototype
