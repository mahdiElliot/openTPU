#!/usr/bin/env bash
# Install the Ethernet voice client on an Ubuntu/Debian desktop.
set -euo pipefail
VOICE_INSTALL_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd -- "$VOICE_INSTALL_ROOT"
VOICE_INSTALL_PYTHON="${AUDIO_PYTHON:-}"
VOICE_INSTALL_INTERFACE="${OPENTPU_VOICE_IFACE:-}"
VOICE_INSTALL_HOST=172.16.142.168
VOICE_INSTALL_BOARD=172.16.142.169
VOICE_INSTALL_PREFIX=24
VOICE_INSTALL_DRY=0
VOICE_INSTALL_SKIP_SYSTEM=0
VOICE_INSTALL_SKIP_NETWORK=0

usage() {
  cat <<'EOF'
Usage: ./install.sh [--interface NAME] [--python PATH] [--dry-run]
                    [--host-address IP] [--board-address IP] [--prefix LENGTH]
                    [--skip-system-packages] [--skip-network]

Creates .venv-voice, installs binary Python wheels and desktop audio/Qt libraries,
configures a persistent dedicated Ethernet profile, and checks the client.
Copy build/zu3eg/lfm_board/image.bin and deployment.json before installing.
Use a dedicated Ethernet port; the installer leaves the Internet adapter alone.
EOF
}
while (($#)); do
  case "$1" in
    --interface|--python|--host-address|--board-address|--prefix)
      if (($# < 2)); then usage >&2; exit 2; fi
      case "$1" in
        --interface) VOICE_INSTALL_INTERFACE="$2" ;;
        --python) VOICE_INSTALL_PYTHON="$2" ;;
        --host-address) VOICE_INSTALL_HOST="$2" ;;
        --board-address) VOICE_INSTALL_BOARD="$2" ;;
        --prefix) VOICE_INSTALL_PREFIX="$2" ;;
      esac
      shift 2 ;;
    --dry-run) VOICE_INSTALL_DRY=1; shift ;;
    --skip-system-packages) VOICE_INSTALL_SKIP_SYSTEM=1; shift ;;
    --skip-network) VOICE_INSTALL_SKIP_NETWORK=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'Unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done
if [[ "$(uname -s)" != Linux ]]; then
  printf 'Use install_windows.cmd on Windows. This installer supports Linux.\n' >&2
  exit 1
fi
for VOICE_INSTALL_FILE in tools/zu3eg/requirements-voice.txt build/zu3eg/lfm_board/deployment.json build/zu3eg/lfm_board/image.bin; do
  if [[ ! -f "$VOICE_INSTALL_FILE" ]]; then
    printf 'Copy the client and prepared model first. Missing: %s\n' "$VOICE_INSTALL_FILE" >&2
    exit 1
  fi
done
run() {
  if ((VOICE_INSTALL_DRY)); then
    printf 'Would run:'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
}
VOICE_INSTALL_SUDO=()
if ((EUID != 0)); then VOICE_INSTALL_SUDO=(sudo); fi
if ((!VOICE_INSTALL_SKIP_SYSTEM)); then
  if ! command -v apt-get >/dev/null; then
    printf 'Automatic system packages support Ubuntu/Debian. Install Python 3.10-3.13, venv, NetworkManager and Qt/XCB/audio libraries, then use --skip-system-packages.\n' >&2
    exit 1
  fi
  run "${VOICE_INSTALL_SUDO[@]}" apt-get update
  VOICE_INSTALL_PACKAGES=(python3 python3-venv python3-pip ca-certificates iproute2 network-manager
    libgl1 libegl1 libopengl0 libdbus-1-3 libfontconfig1 libxkbcommon-x11-0 libxcb-cursor0
    libxcb-xinerama0 libxcb-xkb1 libxcb-icccm4 libxcb-image0 libxcb-keysyms1
    libxcb-randr0 libxcb-render-util0 libpulse0 fonts-dejavu-core)
  if apt-cache show libasound2t64 >/dev/null 2>&1; then
    VOICE_INSTALL_PACKAGES+=(libasound2t64)
  else
    VOICE_INSTALL_PACKAGES+=(libasound2)
  fi
  run "${VOICE_INSTALL_SUDO[@]}" apt-get install -y --no-install-recommends "${VOICE_INSTALL_PACKAGES[@]}"
fi
supported_python() {
  "$1" -c 'import sys,sysconfig; assert (3,10)<=sys.version_info[:2]<(3,14) and sys.maxsize>2**32 and not sysconfig.get_config_var("Py_GIL_DISABLED")' >/dev/null 2>&1
}
python_version() {
  "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])'
}
if [[ -n "$VOICE_INSTALL_PYTHON" ]]; then
  if ! supported_python "$VOICE_INSTALL_PYTHON"; then
    printf 'The selected interpreter must be standard 64-bit Python 3.10 through 3.13.\n' >&2; exit 1
  fi
else
  for VOICE_INSTALL_CANDIDATE in python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$VOICE_INSTALL_CANDIDATE" >/dev/null && supported_python "$VOICE_INSTALL_CANDIDATE"; then
      VOICE_INSTALL_PYTHON="$(command -v "$VOICE_INSTALL_CANDIDATE")"; break
    fi
  done
fi
if [[ -z "$VOICE_INSTALL_PYTHON" ]]; then
  printf 'Use --python /path/to/standard-64-bit-python3.10-3.13. The pinned GUI wheels require one of those versions.\n' >&2
  exit 1
fi
printf 'Using Python: %s\n' "$VOICE_INSTALL_PYTHON"
if ! "$VOICE_INSTALL_PYTHON" -c 'import ensurepip' >/dev/null 2>&1 && ((!VOICE_INSTALL_SKIP_SYSTEM)); then
  VOICE_INSTALL_VENV_PACKAGE="python$(python_version "$VOICE_INSTALL_PYTHON")-venv"
  if apt-cache show "$VOICE_INSTALL_VENV_PACKAGE" >/dev/null 2>&1; then
    run "${VOICE_INSTALL_SUDO[@]}" apt-get install -y --no-install-recommends "$VOICE_INSTALL_VENV_PACKAGE"
  fi
fi
run "$VOICE_INSTALL_PYTHON" -m tools.zu3eg.voice_client --assets-only
VOICE_INSTALL_ENV="$VOICE_INSTALL_ROOT/.venv-voice/bin/python"
VOICE_INSTALL_RECREATE_ENV=0
if [[ -d .venv-voice ]]; then
  if ! supported_python "$VOICE_INSTALL_ENV" || [[ "$(python_version "$VOICE_INSTALL_ENV")" != "$(python_version "$VOICE_INSTALL_PYTHON")" ]]; then
    run mv .venv-voice ".venv-voice.previous-$(date +%Y%m%d%H%M%S_%N)"
    VOICE_INSTALL_RECREATE_ENV=1
  fi
fi
if ((VOICE_INSTALL_RECREATE_ENV)) || ! supported_python "$VOICE_INSTALL_ENV"; then
  run "$VOICE_INSTALL_PYTHON" -m venv .venv-voice
fi
run "$VOICE_INSTALL_ENV" -m pip install --only-binary=:all: --upgrade pip
run "$VOICE_INSTALL_ENV" -m pip install --only-binary=:all: -r tools/zu3eg/requirements-voice.txt
run "$VOICE_INSTALL_ENV" -m tools.zu3eg.voice_client --check-install
if ((!VOICE_INSTALL_SKIP_NETWORK)); then
  if ! command -v nmcli >/dev/null && ((!VOICE_INSTALL_DRY)); then
    printf 'NetworkManager (nmcli) is required for persistent Ethernet setup.\n' >&2; exit 1
  fi
  VOICE_INSTALL_NETWORK=(--host-address "$VOICE_INSTALL_HOST" --board-address "$VOICE_INSTALL_BOARD" --prefix "$VOICE_INSTALL_PREFIX")
  if [[ -n "$VOICE_INSTALL_INTERFACE" ]]; then VOICE_INSTALL_NETWORK+=(--interface "$VOICE_INSTALL_INTERFACE"); fi
  if ((VOICE_INSTALL_DRY)); then
    run "$VOICE_INSTALL_ENV" -m tools.zu3eg.install_voice_network "${VOICE_INSTALL_NETWORK[@]}"
  else
    "$VOICE_INSTALL_ENV" -m tools.zu3eg.install_voice_network "${VOICE_INSTALL_NETWORK[@]}"
  fi
else
  run "$VOICE_INSTALL_ENV" -m tools.zu3eg.voice_client --write-settings --host-address "$VOICE_INSTALL_HOST" \
    --board-address "$VOICE_INSTALL_BOARD" --prefix "$VOICE_INSTALL_PREFIX"
fi
run chmod +x run_voice_ui.sh tools/zu3eg/voice_ui.sh
run "$VOICE_INSTALL_ENV" -m tools.zu3eg.voice_client --probe --board-address "$VOICE_INSTALL_BOARD"
if ((VOICE_INSTALL_DRY)); then printf '\nDry run complete; no changes were made.\n';
else printf '\nSetup complete. Start the UI with: ./run_voice_ui.sh\n'; fi
printf 'The FPGA must boot the matching accelerator and Arm audio firmware.\n'
