#!/usr/bin/env bash
# Speech-to-speech on the qualified MYIR openTPU accelerator.
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
cd -- "$REPO_ROOT"
AUDIO_PYTHON="${AUDIO_PYTHON:-/home/mahdi/miniconda3/envs/torch-specific/bin/python}"
if [[ ! -x "$AUDIO_PYTHON" ]]; then
  printf 'Python environment not found: %s\n' "$AUDIO_PYTHON" >&2
  exit 1
fi
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-2}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-2}"
exec "$AUDIO_PYTHON" -u -m tools.zu3eg.board_audio "$@"
