.PHONY: install up docker test lint fmt backfill samples listen

install:            ## install dependencies (needs uv)
	uv sync

up:                 ## run the whole pipeline locally: watchers + workers + UI + WebSocket on :8000
	uv run concall serve

docker:             ## same, in Docker (pulls the official uv image; nothing is built)
	docker compose up

test:
	uv run pytest -q

lint:
	uv run ruff check src tests
	uv run ruff format --check src tests
	uv run mypy src

fmt:
	uv run ruff format src tests
	uv run ruff check --fix src tests

backfill:           ## pull and summarise the latest quarter for every tracked company
	uv run concall backfill --all --since 2026-10-01

samples:            ## write samples/<SYMBOL>/{transcript.txt,summary.json,summary.md}
	uv run concall export-samples samples

listen:             ## a sample downstream service printing the live feed
	uv run concall listen
