#!/usr/bin/env bash
# Start terminal chat using the latest qualified MYIR deployment on this PC.
set -euo pipefail

if [[ "${1:-}" == --help || "${1:-}" == -h ]]; then
  cat <<'USAGE'
Usage: ./tools/zu3eg/chat.sh [--max-new N] [--prompt "Your question"]

Prepare or check the four-row chat image, reload it onto the FPGA, and start
Qwen3.5-0.8B terminal chat. The default reply limit is 64 tokens; thinking is off.
The board must already have the qualified accelerator and Ethernet monitor
running, as after the board benchmark. Keep JTAG and Ethernet connected.

Examples:
  ./tools/zu3eg/chat.sh
  ./tools/zu3eg/chat.sh --max-new 128
  ./tools/zu3eg/chat.sh --prompt "What is an FPGA?" --max-new 64

At the chat prompt: /reset clears history; /quit exits.
USAGE
  exit 0
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
cd -- "$REPO_ROOT"

CHAT_PYTHON="$REPO_ROOT/.venv/bin/python"
HARDWARE_DIR="$REPO_ROOT/build/zu3eg/address_cache_20261105/hardware"
BENCHMARK_RUN="$REPO_ROOT/build/zu3eg/recheck_20261208/trial3"
CHAT_RUN_ROOT="$REPO_ROOT/build/zu3eg/recheck_20261208/chat_run"
MODEL_DIR="$REPO_ROOT/models/Qwen3.5-0.8B"
BOARD_ADDRESS=192.168.200.2

if [[ ! -x "$CHAT_PYTHON" ]]; then
  printf 'Missing Python environment: %s\n' "$CHAT_PYTHON" >&2
  exit 1
fi
for required in "$HARDWARE_DIR/configuration.json" "$HARDWARE_DIR/opentpu_zu3eg.bit" \
                "$MODEL_DIR/config.json" "$BENCHMARK_RUN/kernel_int8_result.json" \
                "$BENCHMARK_RUN/kernel_int4_result.json"; do
  if [[ ! -f "$required" ]]; then
    printf 'Missing required file: %s\n' "$required" >&2
    exit 1
  fi
done

export OTPU_Q35_ROWS_OVERLAP=1
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-2}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-2}"

CHAT_LAYOUT="$("$CHAT_PYTHON" -c 'from pathlib import Path; import sys; from tools.zu3eg.run_board import digest,model_layout; print(digest(model_layout(Path(sys.argv[1]),"mys-zu3eg:d64-m2-r6-cl2-fused",256,4,False))[:16])' "$MODEL_DIR")"
CHAT_RUN="$CHAT_RUN_ROOT/$CHAT_LAYOUT"
mkdir -p -- "$CHAT_RUN"
printf 'Preparing/checking the Qwen chat image...\n'
"$CHAT_PYTHON" -u -m tools.zu3eg.run_board \
  --target mys-zu3eg:d64-m2-r6-cl2-fused \
  --model "$MODEL_DIR" --out "$CHAT_RUN" \
  --prefill 128 --decode 16 --capacity 256 \
  --prefill-rows 4 --image-rows 4 --compute-overlap --prepare

cp -- "$BENCHMARK_RUN/kernel_int8_result.json" \
      "$BENCHMARK_RUN/kernel_int4_result.json" "$CHAT_RUN/"

printf 'Loading and verifying the chat image on the FPGA...\n'
"$CHAT_PYTHON" -u -m tools.zu3eg.load_ethernet \
  --hardware "$HARDWARE_DIR" --image "$CHAT_RUN/model_image.bin" \
  --address "$BOARD_ADDRESS" --keep-running

exec "$CHAT_PYTHON" -u -m tools.zu3eg.chat_board \
  --hardware "$HARDWARE_DIR" --run "$CHAT_RUN" --model "$MODEL_DIR" \
  --address "$BOARD_ADDRESS" "$@"
