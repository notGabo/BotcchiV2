#!/usr/bin/env bash

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python"

if [[ ! -x "$PYTHON" ]]; then
    printf 'No se encontró el Python ejecutable del entorno virtual: %s\n' "$PYTHON" >&2
    exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/main.py" "$@"
