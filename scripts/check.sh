#!/bin/sh
# Local checks: lint, unit tests, private-identifier scan.
# Run by hand, or install as the pre-commit hook:
#   ln -sf ../../scripts/check.sh .git/hooks/pre-commit
set -e
cd "$(git rev-parse --show-toplevel)"
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
"$PY" -m ruff check .
"$PY" -m ruff format --check .
"$PY" -m pytest -q
"$PY" scripts/check_private_ids.py
