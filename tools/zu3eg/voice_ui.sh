#!/usr/bin/env bash
set -euo pipefail
VOICE_SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VOICE_REPO_ROOT="$(cd -- "$VOICE_SCRIPT_DIR/../.." && pwd)"
cd -- "$VOICE_REPO_ROOT"
if [[ -z "${AUDIO_PYTHON:-}" && -x "$VOICE_REPO_ROOT/.venv-voice/bin/python" ]]; then
  exec "$VOICE_REPO_ROOT/run_voice_ui.sh" "$@"
fi
VOICE_PYTHON="${AUDIO_PYTHON:-/home/mahdi/miniconda3/envs/torch-specific/bin/python}"
if [[ ! -x "$VOICE_PYTHON" ]]; then
  printf 'Python environment not found: %s\n' "$VOICE_PYTHON" >&2
  exit 1
fi
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-2}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-2}"
exec "$VOICE_PYTHON" -X faulthandler -u -m tools.zu3eg.voice_ui --prepare-board "$@"
