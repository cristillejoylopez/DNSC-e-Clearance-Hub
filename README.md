# DNSC e-Clearance Hub

[One-line pitch: a web system that replaces paper clearance at Davao del Norte State College.]

IT312 Final Project (Track A). The Hub pulls records from the Registrar, Library and Accounting systems into one clearance status, so a student can check it from a phone and show a QR clearance slip when fully cleared.

> **Screenshots:** add 2-3 images here (student dashboard, staff sign-off, QR slip), for example `docs/screenshots/student.png`.

## Team

| Member | Role | Main requirements |
|---|---|---|
| Cris Lopez | Project lead / solution architect | R3, R4 |
| Roniel Redulas | API developer | R5, R6, R7 |
| Christel Garganera | Data integration engineer | R1, R2, R9, R10 |
| Lowry Aigrom | Security engineer | R11 to R16 |
| Cris Lopez, Roniel Redulas | Front-end / QA developer | R8, R17 |

## What the Hub does

- Pulls the official student list from the Registrar API (JSON).
- Imports the Library export (XML) and the Accounting export (CSV) into one common clearance schema, and logs every rejected record with a reason.
- Computes each student's status per office (CLEARED or HOLD) and overall.
- Exposes a secured REST API for students, office staff and the Registrar.
- Gives students a web client and a clearance slip with a QR code and short code.
- Sets the clearance deadline using the Nager.Date public holidays API.

## How it fits together

```
Registrar API (JSON) ──┐
Library export (XML) ──┼──>  Hub REST API (Flask + SQLite)  <──  Web client (HTML/CSS/JS)
Accounting export (CSV)┘      signed manifests, roles, audit        student · staff · admin
```

## Project structure

```
DNSC-e-Clearance-Hub/
├── api/                   Hub REST API (Flask)
│   ├── app.py             Routes, database, report generation
│   ├── security.py        Password hashing, tokens, slip tokens, role checks
│   ├── registrar_client.py  Registrar API client with retry
│   ├── deadline_service.py  Clearance deadline (Nager.Date holidays)
│   └── requirements.txt
├── frontend/              Web client (index.html, style.css, app.js)
├── kit/                   Starter kit: mock Registrar, synthetic data, sample
│   │                      signed export files, manifest checker, tamper tests
│   ├── registrar_mock_api.py
│   ├── registrar_students.json
│   ├── drop_folder/       Sample Library XML and Accounting CSV with manifests
│   ├── tamper_tests/      A deliberately altered file that must be rejected
│   └── verify_manifest.py
├── .env.example           Environment variable names with placeholder values
└── README.md
```

## Requirements

- Python 3.10 or newer (confirm the exact version your team tested)
- A modern browser (Chrome, Edge, Brave or Firefox)
- VS Code with the **Live Server** extension (to run the client)
- Internet access for the QR code library and the public holidays API

## Setup

1. Clone the repository:
   ```
   git clone https://github.com/cristillejoylopez/DNSC-e-Clearance-Hub.git
   cd DNSC-e-Clearance-Hub
   ```
2. Create your environment file from the template, then fill in your own values:
   ```
   copy .env.example .env        (Windows)
   cp .env.example .env          (macOS / Linux)
   ```
   Never commit `.env`. It is listed in `.gitignore`.
3. Create a virtual environment and install the packages:
   ```
   cd api
   python -m venv venv
   venv\Scripts\activate         (Windows)
   source venv/bin/activate      (macOS / Linux)
   pip install -r requirements.txt
   ```

## Environment variables

Names only. Real values go in your local `.env` and are never committed.

| Name | Purpose | Default if unset |
|---|---|---|
| `REGISTRAR_API_KEY` | API key for the Registrar API (also used by the mock) | none, required |
| `REGISTRAR_API_URL` | Base URL of the Registrar API | `http://127.0.0.1:8001/api/v1` |
| `TOKEN_SECRET` | Signs login tokens | random key per run (logins reset on restart) |
| `SLIP_SECRET` | Signs the clearance slip token | random key per run |
| `SEED_PASSWORD` | Password given to all demo accounts | random, printed once at startup |
| `ALLOWED_ORIGINS` | Front-end addresses allowed to call the API (CORS) | `http://127.0.0.1:5500,http://localhost:5500` |
| `HUB_DB_PATH` | Path to the SQLite database file | `clearance_hub.db` |
| `PORT` | Port for the Hub API | `5000` |
| `STARTER_HMAC_KEY` | Key that verifies signed import manifests | none, required for `verify_manifest.py` |

## How to run

You need two terminals for the API side, plus the browser client.

### 1. Start the mock Registrar API

```
cd kit
set REGISTRAR_API_KEY=your-dev-key          (Windows)
REGISTRAR_API_KEY=your-dev-key python registrar_mock_api.py     (macOS / Linux)
```

It runs at `http://127.0.0.1:8001`. Use the same `REGISTRAR_API_KEY` in your `.env`.
By design, every 10th request returns 503, so the Hub's client must handle errors (R5).

### 2. Start the Hub API

```
cd api
venv\Scripts\activate
python app.py
```

The API runs at `http://127.0.0.1:5000`. On the first run it creates the database, loads the Registrar student list, and creates the demo accounts.

### 3. Open the client

1. Open the project folder in VS Code.
2. Right-click `frontend/index.html` and click **Open with Live Server**.
3. The page opens at `http://127.0.0.1:5500/frontend/index.html`.
4. Sign in with a demo account (below).

If the page shows "Cannot reach the server", the Hub API is not running, or `ALLOWED_ORIGINS` does not include your Live Server address. The API address the client calls is `API_BASE_URL` at the top of `frontend/app.js`.

### Demo accounts

All demo accounts use the password from `SEED_PASSWORD` in your `.env`. If it is not set, the server prints a random one at startup.

| Username | Role |
|---|---|
| `registrar_staff` | Staff, Registrar office |
| `library_staff` | Staff, Library office |
| `accounting_staff` | Staff, Accounting office |
| `affairs_staff` | Staff, Student Affairs office |
| `registrar_admin` | Admin |
| A student ID such as `2026-29417` | Student |

## Importing office files

The Library (XML) and Accounting (CSV) files arrive in a drop folder together with a signed manifest (`<file>.manifest.json`). A file with a missing, wrong or replayed signature is rejected.

Check a sample file with the reference script:

```
set STARTER_HMAC_KEY=your-key
python kit/verify_manifest.py kit/drop_folder/accounting_balances_2026-11-20.csv
```

`kit/tamper_tests/` holds an altered copy that must print `REJECTED`.

> **Status:** the importer that reads the drop folder is not in this repository yet. TODO (data integration engineer): commit it and put the exact run command here.

## Client screens

| Role | What they can do |
|---|---|
| Student | See clearance status per office, the deadline, and the QR clearance slip (shown when fully cleared) |
| Office staff | Sign off (CLEARED) or put a student on HOLD with a reason |
| Admin / Registrar | Load and download clearance reports in JSON, CSV or XML |

The client talks to the Hub only through the REST API. It never reads the database directly (R8).

## API endpoints

Request and response examples, status codes and error bodies are in Appendix E of the final documentation.

| Method | Path | Role | Purpose |
|---|---|---|---|
| POST | `/api/auth/login` | Any | Log in, returns a token |
| GET | `/api/clearance/me` | Student | Own clearance status and slip |
| POST | `/api/clearance/decision` | Staff, Admin | Sign off or hold a student |
| GET | `/api/reports/registrar?format=json\|csv\|xml` | Admin | Registrar report |
| GET | `/api/v1/health` | Any | Health check |
| GET | `/api/v1/deadline` | Any | Clearance deadline |
| POST | `/api/v1/registrar/sync` | Admin | Reload the student list from the Registrar |
| GET | `/api/v1/students` | Staff, Admin | List students |
| GET | `/api/v1/students/<id>/clearance` | Student, Staff, Admin | Clearance records for one student |
| POST | `/api/v1/students/<id>/clearance` | Staff, Admin | Create a clearance record |
| PATCH | `/api/v1/students/<id>/clearance/<office>` | Staff, Admin | Update one office's status |
| GET | `/api/v1/offices/<office>/holds` | Staff, Admin | Students on hold at an office |
| GET | `/api/v1/reports/clearance` | Staff, Admin | Clearance summary report |
| GET | `/api/v1/slips/verify?token=...` | Staff, Admin | Verify a QR slip token |
| GET | `/api/v1/audit` | Admin | Audit log |

The `/api/...` routes are used by the web client. The `/api/v1/...` routes are the versioned API.

## Running the tests

TODO (QA): there is no `tests/` folder yet. Add the commands once the test files exist, for example:

```
cd api
pytest -v
```

Test cases and results are recorded in Appendix G of the final documentation. The tests should cover mapping (XML and CSV), the API, and security (SQL injection, tampered file, wrong role, expired token).

## Security notes

- Passwords are stored as salted hashes. Roles control access to each endpoint.
- All database queries are parameterized.
- Import files must carry a valid HMAC-signed manifest. Tampered or replayed files are rejected.
- Student IDs are masked in public or posted reports.
- Secrets are read from environment variables and are never committed to the repository.

## Data

All data in this project is synthetic. It contains no real student records.

## Emerging technology

QR clearance slip: the slip token is shown as a QR code that any office can verify through the API. TODO: the project lead adds the second technology if the team chooses one.

## Documentation

The final documentation PDF (Chapters 1 to 5 and Appendices A to I) is submitted on the LMS in Week 18.
