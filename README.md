# Dispatch

Dispatch is a help desk for a company's internal support requests. Employees open tickets for a department, agents resolve them, and managers follow response and resolution times against business-hours targets.

![Dispatch dashboard in dark mode with ticket counts by status, a department summary and the latest tickets](docs/dashboard.png)

## Features

**Tickets**

- Open a ticket for a department with a category, priority, tags and attachments.
- Confirm or reject the resolution, then rate the closed ticket.
- Comment on a ticket and follow its full history.
- Get in-app notifications about assignments, status changes and deadlines.

**Agents**

- Take, resolve and transfer tickets from a filterable list or a drag-and-drop kanban board.
- Let the system assign new tickets to the least busy agent.
- Write internal notes for the team and answer faster with canned responses.

**Managers and admins**

- Follow response times, target compliance and satisfaction ratings in reports, and export tickets as CSV, Excel or PDF.
- Assign tickets, or update several of them at once.
- Manage departments, members, categories and canned responses.
- Approve accounts, change roles, reset passwords and read the audit log.

**Interface**

- Switch between Turkish and English, and between light and dark mode.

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

Requires Python 3.13, PostgreSQL 17, a C compiler and the [system libraries of WeasyPrint](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#installation). On Debian or Ubuntu, also install the build packages:

```sh
sudo apt install build-essential python3-dev libjpeg-dev zlib1g-dev libwebp-dev
```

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

`python manage.py seed_demo` adds sample departments, users and tickets. With Docker, put `docker compose exec web` in front of it. Sign in as `admin` with the password `admin123`.

## Deployment

Keep `DEBUG=False`, run the app behind a reverse proxy that serves HTTPS, and set these values in `.env`:

| Variable | Value |
| --- | --- |
| `ALLOWED_HOSTS` | Your domain and `localhost`, such as `dispatch.example.com,localhost` |
| `CSRF_TRUSTED_ORIGINS` | Your address, such as `https://dispatch.example.com` |
| `TRUSTED_PROXIES` | The IP addresses of your proxy |

Let the proxy set the `X-Forwarded-Proto` header and add the client address to `X-Forwarded-For`.

Schedule the regular tasks with cron. They close resolved tickets, send deadline warnings and delete expired sessions:

```cron
0 * * * * cd /path/to/helpdesk && docker compose exec -T web python manage.py auto_close_resolved
5 * * * * cd /path/to/helpdesk && docker compose exec -T web python manage.py notify_sla_warnings
30 3 * * * cd /path/to/helpdesk && docker compose exec -T web python manage.py clearsessions
```

## Tests

Run the tests from the setup without Docker.

```sh
DEBUG=True python manage.py test             # all tests
DEBUG=True python manage.py test tickets     # one app
```

## Security

See [SECURITY.md](SECURITY.md) to report a vulnerability.

## License

[MIT](LICENSE)
