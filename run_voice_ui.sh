#!/usr/bin/env bash
set -euo pipefail
VOICE_CLIENT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$VOICE_CLIENT_ROOT"
VOICE_CLIENT_PYTHON="$VOICE_CLIENT_ROOT/.venv-voice/bin/python"
if [[ ! -x "$VOICE_CLIENT_PYTHON" ]]; then
  printf 'Run ./install.sh first.\n' >&2
  exit 1
fi
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-2}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-2}"
if command -v pavucontrol >/dev/null 2>&1; then
  pavucontrol &
fi
exec "$VOICE_CLIENT_PYTHON" -X faulthandler -u -m tools.zu3eg.voice_client "$@"
