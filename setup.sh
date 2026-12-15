#!/usr/bin/env bash
# Set up the Reading Room on this machine (macOS or Linux). Safe to run again: it reuses .venv
# and reinstalls in place.
#
# Everything comes from this folder: the archivist packages the room runs on are vendored at
# vendor/mnem-archivist (the commit is in vendor/VENDORED.json), so no access to the mnem-archivist
# repo is needed.
set -euo pipefail
cd "$(dirname "$0")"

# A slow PyPI read otherwise surfaces as a resolver "conflict" (pip drops the versions it could not
# fetch metadata for, then reports the rest as impossible). Overridable.
export PIP_DEFAULT_TIMEOUT="${PIP_DEFAULT_TIMEOUT:-60}"

say() { printf '\n== %s\n' "$*"; }

find_python() {
  for c in python3.14 python3.13 python3.12 python3.11 python3 python; do
    if command -v "$c" >/dev/null 2>&1 &&
       "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
      command -v "$c"
      return 0
    fi
  done
  return 1
}

if [ ! -d vendor/mnem-archivist/services ]; then
  echo "vendor/mnem-archivist is missing — this does not look like a full clone of the Reading Room." >&2
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  if ! PY="$(find_python)"; then
    echo "Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/ and run ./setup.sh again." >&2
    exit 1
  fi
  say "Creating .venv with $PY ($("$PY" --version 2>&1))"
  "$PY" -m venv .venv
else
  say "Using the existing .venv ($(.venv/bin/python --version 2>&1))"
fi

V=vendor/mnem-archivist/services
W="$V/_wheels"
say "Installing mnem-core (the vendored wheel, by hash), the archivist packages (vendored) and the Reading Room"
.venv/bin/python -m pip install --quiet --upgrade pip
# mnem-core FIRST, from the vendored wheel only, checked against the sha256 in mnem-core.txt: content and
# mnembook declare mnem-core==<version>, which is on no public index. --no-deps: its three dependencies
# (blake3, cryptography, certifi) come with content, below.
if [ ! -f "$W/mnem-core.txt" ]; then
  echo "$W/mnem-core.txt is missing — this does not look like a full clone of the Reading Room." >&2
  exit 1
fi
.venv/bin/python -m pip install --quiet --no-index --find-links "$W" --no-deps --require-hashes \
  -r "$W/mnem-core.txt"
.venv/bin/python -m pip install --quiet \
  -e "$V/content[media]" \
  -e "$V/mnembook" \
  -e "$V/physical" \
  -e "$V/bootstrap" \
  -e "$V/index" \
  -e "$V/intake" \
  'substrate-interface>=1.7' blake3 qrcode
.venv/bin/python -m pip install --quiet -e '.[test]'

say "Checking each piece"
if ! .venv/bin/python -m readingroom.preflight; then
  echo >&2
  echo "A required check above did not pass. Run ./setup.sh again; if it still fails, send this output to whoever shared the Reading Room with you." >&2
  exit 1
fi

.venv/bin/readingroom build-check || true     # one line about this build's age; never fails the setup

say "Ready. Start the Reading Room with:"
echo "    .venv/bin/readingroom serve        # → http://127.0.0.1:8377"
