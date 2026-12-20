# Dispatch

> Track internal support requests from open to close — with role-based access, business-hours SLAs, auto-assignment, and full TR/EN support, all in a hardened, server-rendered Django app.

Dispatch is a Django help-desk platform that takes an internal support request from open to close. Employees raise tickets, the system routes each one to the right department and auto-assigns an available agent, and managers watch the whole pipeline against business-hours SLAs — with escalation, first-response targets, satisfaction ratings, and CSV/Excel/PDF reporting built in.

## Features

- **Full ticket lifecycle** — Open → In Progress → Resolved → Closed (+ Escalated), with reopen limits, requester confirmation, and auto-close of stale tickets.
- **Kanban board** — drag-and-drop tickets across status columns for an at-a-glance view of the whole queue.
- **Smart auto-assignment** — routes each ticket to the **least-loaded** agent in the department (round-robin as a tie-breaker), with a per-agent active-ticket cap so no one gets overloaded.
- **Role-based access** — Employee, Agent, Manager, Admin; each role sees and does only what it should.
- **Security hardening** — brute-force lockout (django-axes), uploads validated by extension, size, and real content, CSRF on every form, and auto-enabled HTTPS redirect, HSTS, and `Secure`/`HttpOnly` cookies in production.
- **Business-hours SLAs** — due dates from working hours (Mon–Fri, 09:00–18:00) per priority (Urgent 4h / High 24h / Normal 72h / Low 168h), with overdue tracking and early warnings.
- **First-response tracking (FRT)** — stamped the moment an agent first replies, measured in *business* hours against a per-priority target (Urgent 1h / High 4h / Normal 8h / Low 24h), with average, target compliance, and still-unanswered counts on the dashboard.
- **Internal notes** — agents discuss a ticket in-thread without the requester ever seeing it (even when the requester is an admin); filtered out server-side, never counted as a first response, never sent to the requester.
- **Canned responses** — reusable reply templates, global or per department, with placeholders (`{{talep_sahibi}}`, `{{bilet_kodu}}`, …) filled in from the ticket, and usage counted per template.
- **Collaboration** — threaded comments, file attachments, color-coded tags, and a full per-ticket audit trail.
- **In-app notifications** — live unread badge with alerts for assignments, status changes, and SLA warnings.
- **Reporting** — metrics dashboard with one-click **CSV / Excel / PDF** export.
- **Bilingual (TR / EN) + dark mode**, remembered per user.

## Tech Stack

| Layer | Technologies |
| --- | --- |
| **Backend** | Python 3.13, Django 6.1 |
| **Frontend** | Server-rendered templates, vanilla JS, custom CSS (light/dark) |
| **Database** | PostgreSQL 17 (`psycopg2`) |
| **Security** | django-axes (brute-force lockout), Django password validators, hardened upload validation, HSTS / secure cookies |
| **Documents** | WeasyPrint (PDF), openpyxl (Excel), Pillow (images) |
| **DevOps** | Gunicorn, WhiteNoise (static files), Docker, Docker Compose, gettext (i18n) |

## Project Structure

| App | Responsibility |
| --- | --- |
| `identity` | Accounts, registration limits, authentication, permissions and audit logging |
| `departments` | Departments, categories, auto-assignment config |
| `tickets` | Ticket lifecycle, assignment, business hours, SLA deadlines, resolution history, comments, attachments and canned responses |
| `notifications` | In-app notifications and the unread-count badge |
| `reports` | Report filters, dashboard metrics and CSV, Excel and PDF exports |
| `config` | Project settings, URLs, role-based landing dashboard |

## Installation

**With Docker** (app + PostgreSQL 17, migrations run on boot, served on `127.0.0.1:8000`):

```bash
cp .env.example .env              # set SECRET_KEY, DB_* and DEBUG=True in .env for local HTTP
docker compose up -d --build
```

**Manual setup** (requires Python ≥ 3.13 and PostgreSQL; PDF export needs [WeasyPrint's system libraries](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#installation)):

```bash
git clone https://github.com/batuhanmeral/helpdesk.git
cd helpdesk
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # set SECRET_KEY, ALLOWED_HOSTS, DB_* and DEBUG=True in .env for local HTTP
python manage.py migrate && python manage.py createsuperuser
python manage.py seed_demo        # optional demo data, requires DEBUG=True (admin / admin123)
python manage.py runserver        # http://localhost:8000
```

`DEBUG` defaults to `False` when unset (enabling HTTPS redirect, HSTS, and secure cookies, and serving collected static assets via WhiteNoise). Set `TRUSTED_PROXIES` to a comma-separated list of reverse proxy IPs if the app sits behind a proxy so audit logs record the real client IP from `X-Forwarded-For`; leave it empty otherwise.

**Scheduled tasks**

`auto_close_resolved` and `notify_sla_warnings` do not run automatically inside the web container. Schedule both commands to run hourly from an external scheduler such as cron or a systemd timer (both accept `--dry-run`). Example crontab entry for Docker Compose:

```cron
0 * * * * cd /path/to/helpdesk && docker compose exec -T web python manage.py auto_close_resolved && docker compose exec -T web python manage.py notify_sla_warnings
```

## Testing

The suite uses Django's test runner against PostgreSQL. Django creates and drops a throwaway `test_<DB_NAME>` database, so the `DB_*` user in `.env` needs permission to create databases. Because `DEBUG` defaults to `False` (which turns on HTTPS redirect), pass `DEBUG=True` when running tests without `.env` or when `.env` sets `DEBUG=False`.

```bash
DEBUG=True python manage.py test                                   # whole suite
DEBUG=True python manage.py test tickets                           # one app
DEBUG=True python manage.py test identity.tests.test_registration  # one module
```

Run tests from the source checkout. The Docker image excludes test files.

| Area | Covered |
| --- | --- |
| `identity` | Registration limits, login lockout, sessions, password resets, profile updates, avatars and admin actions |
| `departments` | Department and category permissions, membership and role changes |
| `notifications` | Ownership and read status |
| `tickets` | Business-hours SLA math, SLA due dates, auto-assignment, lifecycle transitions, first-response stamping, internal-note visibility, canned responses |
| `reports` | First-response metrics on the dashboard, export data and PDF summaries in both TR and EN, spreadsheet-formula neutralization in CSV/Excel exports |

## CI and security

- [CI](.github/workflows/ci.yml): Ruff, Django system and deploy checks, a missing-migration check and the full test suite on Python 3.13 + PostgreSQL 17.
- [Security](.github/workflows/security.yml): Semgrep, zizmor, gitleaks, Trivy (dependencies, Dockerfile, image) and a ZAP baseline scan.
- [Release](.github/workflows/release.yml): images for `vX.Y.Z` tags are pushed to `ghcr.io/batuhanmeral/helpdesk` by digest, with provenance attestation and a Cosign signature.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Screenshots

**Dashboard**

<img src="docs/dashboard.png" alt="Dashboard" width="850">

**Reports**

<img src="docs/reports.png" alt="Reports" width="850">

**Kanban Board**

<img src="docs/kanban.png" alt="Kanban Board" width="850">

## License

[MIT License](LICENSE). © 2026 Batuhan Meral.
