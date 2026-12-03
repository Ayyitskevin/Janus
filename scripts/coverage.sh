#!/usr/bin/env bash
# Report test coverage of src/janus, including code run in subprocesses.
#
# Measurement, not a gate: CI does not run this and Janus sets no floor. A
# subprocess started with an environment that drops coverage's variables is
# not measured; tests/test_cli_roundtrip.py runs the installed console script
# that way on purpose.
set -euo pipefail
cd "$(dirname "$0")/.."
python -m coverage erase
python -m coverage run -m pytest -q -p no:cacheprovider "$@"
python -m coverage combine -q
python -m coverage report
