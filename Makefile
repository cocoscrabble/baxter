.PHONY: run test test-all test-browser rust-engine

run:
	uv run python manage.py runserver

test:
	uv run python manage.py test tournaments.tests pairing_diagram --exclude-tag slow

test-all:
	uv run python manage.py test tournaments.tests pairing_diagram

test-browser:
	npm run test:browser

# Rebuild the scrabble-pairing-py extension after editing the Rust crates. uv
# does not watch the crate source, so this must be run by hand.
rust-engine:
	uv sync --reinstall-package scrabble-pairing-py
