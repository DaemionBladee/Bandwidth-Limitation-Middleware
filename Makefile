RUN := uv run --locked --python 3.12

.PHONY: install db migrate bootstrap demo api worker dev check

install:
	test -e .env || cp -n .env.example .env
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
