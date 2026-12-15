RUN := uv run --locked --python 3.12

.PHONY: install db migrate bootstrap demo api worker dev check setup-ise ise-capture ise-live

install:
	test -e .env || (umask 077 && cp -n .env.example .env)
	uv sync --locked --python 3.12

db:
	docker compose up -d --wait db

migrate:
	$(RUN) alembic upgrade head

bootstrap:
	$(RUN) python -m bandwidth.cli bootstrap

demo:
	$(RUN) python -m bandwidth.cli demo

api:
	$(RUN) uvicorn bandwidth.api:app --host 127.0.0.1 --port "$${PORT:-8000}"

worker:
	$(RUN) python -m bandwidth.worker

dev:
	bash scripts/dev.sh

check:
	$(RUN) alembic check

setup-ise: install
	$(RUN) python -m bandwidth.ise_setup configure
	$(MAKE) db
	$(MAKE) migrate
	$(MAKE) bootstrap
	$(MAKE) ise-capture

ise-capture:
	$(RUN) python -m bandwidth.ise_setup start-collector

ise-live: install
	$(RUN) python -m bandwidth.ise_setup enable-live
