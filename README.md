# Dispatch

Dispatch is a help desk for a company's internal support requests. Employees open tickets for a department, agents resolve them, and managers follow response and resolution times against business-hours targets.

![Dispatch dashboard in dark mode with ticket counts by status, a department summary and the latest tickets](docs/dashboard.png)

## Features

**Tickets**

- Open a ticket for a department and category with a priority, tags and attachments (PDF, PNG, JPEG or DOCX, up to 10 MB each).
- Confirm a resolution or reject it with a reason, then rate the closed ticket from 1 to 5. The third rejection escalates the ticket.
- Comment on a ticket and follow its full history.
- Get in-app notifications about assignments, status changes and deadlines that are close.

**Agents**

- Take, resolve and transfer tickets from a filterable list or a drag-and-drop kanban board.
- Let the system assign new tickets to the least busy agent, up to five active tickets each. Every department can turn this on or off.
- Write internal notes that the requester never sees.
- Reply with canned responses that fill in the requester's name, ticket code, subject and department.

**Managers and admins**

- See overdue tickets, first response times, target compliance and satisfaction ratings in reports, and export the ticket list as CSV, Excel or PDF.
- Assign tickets to agents, and resolve, reopen, delete or reprioritize several tickets at once.
- Manage department members, categories and canned responses. Managers work only in their own department.
- As an admin, approve new accounts, change roles, reset passwords and read the audit log.

**Interface**

- Switch between Turkish and English, and between light and dark mode.

Targets count only working hours, Monday to Friday, 09:00 to 18:00 Istanbul time:

| Priority | First response | Resolution |
| --- | --- | --- |
| Urgent | 1 hour | 4 hours |
| High | 4 hours | 24 hours |
| Normal | 8 hours | 72 hours |
| Low | 24 hours | 168 hours |

![Reports page with filters, target compliance, reopen rate, satisfaction ratings and ticket charts](docs/reports.png)

![Kanban board with tickets in the open, in progress, resolved and closed columns](docs/kanban.png)

## Tech stack

| Category | Technology |
| --- | --- |
| Backend | [Python 3.13](https://www.python.org/), [Django 6.1](https://www.djangoproject.com/), [Gunicorn](https://gunicorn.org/) |
| Frontend | Django templates, [Bootstrap 5.3](https://getbootstrap.com/), [Chart.js](https://www.chartjs.org/) |
| Database | [PostgreSQL 17](https://www.postgresql.org/) |
| Exports | [WeasyPrint](https://weasyprint.org/) (PDF), [openpyxl](https://openpyxl.readthedocs.io/) (Excel) |
| Login protection | [django-axes](https://django-axes.readthedocs.io/) |
| Static files | [WhiteNoise](https://whitenoise.readthedocs.io/) |
| Containers | [Docker](https://www.docker.com/) |

## Getting started

### With Docker

Requires Docker with Compose.

```sh
git clone https://github.com/batuhanmeral/helpdesk.git
cd helpdesk
cp .env.example .env             # set SECRET_KEY, DB_PASSWORD and DEBUG=True
docker compose up -d --build     # http://localhost:8000
docker compose exec web python manage.py createsuperuser
```

### Without Docker

Requires Python 3.13, PostgreSQL 17 and, for PDF export, the [system libraries of WeasyPrint](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#installation).

Pip builds Pillow from a [fixed upstream commit](https://github.com/python-pillow/Pillow/pull/10641) for CVE-2026-137940. Install a C compiler and the Python, JPEG, zlib and WebP development headers first. On Debian or Ubuntu, install `build-essential python3-dev libjpeg-dev zlib1g-dev libwebp-dev` and make sure the Python headers match your interpreter.

```sh
git clone https://github.com/batuhanmeral/helpdesk.git
cd helpdesk
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env             # set SECRET_KEY, DB_* and DEBUG=True
createdb dispatch_db             # the name in DB_NAME
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver       # http://localhost:8000
```

### Demo data

`python manage.py seed_demo` adds sample departments, users and 250 tickets. With Docker, put `docker compose exec web` in front of it. It runs only with `DEBUG=True` and creates the account `admin` with the password `admin123`, so do not use it on a public server.

## Deployment

Keep `DEBUG=False` and run the app behind a reverse proxy that serves HTTPS. In this mode the app redirects HTTP to HTTPS and sends secure cookies only. Set these values in `.env`:

| Variable | Value |
| --- | --- |
| `ALLOWED_HOSTS` | Your domain and `localhost`, which the container health check uses, such as `dispatch.example.com,localhost` |
| `CSRF_TRUSTED_ORIGINS` | Your address with the scheme, such as `https://dispatch.example.com` |
| `TRUSTED_PROXIES` | The IP addresses your proxy connects from, so that the audit log and login lockout see the real client address |

The proxy must overwrite the `X-Forwarded-Proto` header instead of passing on the client's value, and add the client address to `X-Forwarded-For`.

Three commands need a scheduler such as cron. The first closes tickets that stay resolved for three days without an answer, and the second warns about tickets that have used 75% of their resolution time. Add `--dry-run` to these two to see what they would do. The third deletes expired sessions from the database.

```cron
0 * * * * cd /path/to/helpdesk && docker compose exec -T web python manage.py auto_close_resolved
5 * * * * cd /path/to/helpdesk && docker compose exec -T web python manage.py notify_sla_warnings
30 3 * * * cd /path/to/helpdesk && docker compose exec -T web python manage.py clearsessions
```

## Tests

Run the tests from the setup without Docker, because the image does not contain them. The `DB_USER` account needs permission to create databases.

```sh
DEBUG=True python manage.py test             # all tests
DEBUG=True python manage.py test tickets     # one app
```

## Security

See [SECURITY.md](SECURITY.md) to report a vulnerability.

## License

[MIT](LICENSE)
