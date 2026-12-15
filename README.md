# Bandwidth Engine

Bandwidth Engine is a local dashboard, API, and background worker for subscriber quotas and accounting. The CachyOS development setup uses PostgreSQL 16 and simulates accounting input and Cisco ISE enforcement.

## Set up on CachyOS

From a terminal on CachyOS, install the tools and start Docker.

```sh
sudo pacman -Syu --needed docker docker-compose make uv
sudo systemctl enable --now docker.service
sudo usermod -aG docker "$USER"
```

Sign out and back in to apply the group change. Confirm that `docker info` and `docker compose version` work before starting the app.

From this repository, run:

```sh
make dev
```

The command creates `.env` from `.env.example` if needed, prepares Python 3.12 and the locked dependencies with uv, starts PostgreSQL, and applies migrations. The API and worker run in the foreground. PostgreSQL uses a named Docker volume.

In a second terminal, create a local administrator. The command prompts for a password of at least 12 characters.

```sh
make bootstrap
```

Open [the dashboard](http://127.0.0.1:8000/) and sign in as `admin`. The [health endpoint](http://127.0.0.1:8000/health) reports whether the API can reach PostgreSQL.
`curl -f http://127.0.0.1:8000/ready` also checks whether the required worker jobs and accounting readers are running.

## Try the dashboard

1. Run `make demo` to add a sample policy and the subscriber `demo@example.com`.
2. Open **Overview → Accounting input → Submit mock usage**. Submit 50 GB of combined upload and download for the demo subscriber.
3. Check that **Subscribers** shows the requested **LIMITED** profile and **MOCK · confirmed** after the worker processes the record.

## Cisco ISE and rsyslog

For a fresh Cisco ISE 3.4 installation, run `make setup-ise` after installing the CachyOS prerequisites. It prepares the capture, ISE connection, database, and local admin account. Start the middleware with `make dev`.

Follow the [ANC quota pilot](docs/cachyos-ise-anc-quota.md) for the ISE settings and the `make ise-live` preflight. The [CachyOS accounting guide](docs/cachyos-rsyslog-ise.md) covers manual deployments and capture rotation.

## Daily development

| Command | Use |
| --- | --- |
| `make install` | Prepare the local configuration and Python dependencies. |
| `make setup-ise` | Configure a fresh Cisco ISE 3.4 installation and start its accounting collector. |
| `make ise-live` | Run the Cisco ISE preflight for an active pilot user and enable live ANC. |
| `make dev` | Start PostgreSQL, apply migrations, and run the API and worker. |
| `make check` | Check the running database schema against the SQLAlchemy models. |
| `docker compose stop db` | Stop PostgreSQL and retain its data. |

Press Ctrl+C in the development terminal to stop the API and worker. To use a different API port, run `PORT=8001 make dev`. If port 5432 is already in use, stop the other local PostgreSQL service before starting the Compose database.

| Path | Contents |
| --- | --- |
| `bandwidth/api.py`, `bandwidth/policy_routes.py` | FastAPI entry point, subscriber operations, and quota plan routes |
| `bandwidth/dashboard.py`, `bandwidth/dashboard_views.py`, `bandwidth/audit.py` | Dashboard snapshots, live updates, and audit history |
| `bandwidth/engine.py`, `bandwidth/accounting.py`, `bandwidth/worker.py` | Quota decisions, accounting, and background jobs |
| `bandwidth/ise*.py` | Cisco ISE integration and accounting formats |
| `bandwidth/static/` | Dashboard markup, styles, and browser modules |
| `migrations/` | Alembic schema history |
| `scripts/dev.sh` | Local service startup and shutdown |
