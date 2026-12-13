# Install the FPGA voice client

The installers set up a laptop that talks to the FPGA over Ethernet. They install
the Python environment and GUI/audio dependencies, configure a persistent
Ethernet connection, verify the copied model image, and check the board service.
They require Internet access for the initial package downloads. Vivado and a C
compiler are unnecessary on the client laptop.

The FPGA must already boot the matching openTPU design and Arm audio firmware.
These installers do not program the board or create its SD/flash boot image.
If it still relies on the development workstation for JTAG boot, boot it there
first and keep its power connected while changing laptops.

A ready-to-copy SD image and build instructions are described in
[the FZ3B SD-boot guide](docs/mys_zu3eg_sd_boot.md). Copy its `BOOT.BIN` to the
SD boot partition manually; the client installers continue to verify the model
files you copy to the laptop yourself.

Copy the following files and folders together, preserving their relative paths:

```text
install.sh
install_windows.cmd
install_windows.ps1
run_voice_ui.sh
run_voice_ui.cmd
opentpu/
tools/zu3eg/
targets/
build/zu3eg/lfm_board/deployment.json
build/zu3eg/lfm_board/image.bin
```

The prepared image is about 1.53 GB. The installer checks its size and SHA-256
against the manifest. Original PARS checkpoints, old environments, compiled
waveform libraries and FPGA build directories are unnecessary for this client.

## Linux

Automatic system packages target Ubuntu 22.04/24.04 and Debian 12 desktops using
NetworkManager. The environment supports standard 64-bit Python 3.10 through 3.13. Connect the
FPGA's dedicated Ethernet cable, then run from the copied folder:

```bash
bash install.sh
./run_voice_ui.sh
```

The installer requests sudo for system packages and NetworkManager settings. It
creates `.venv-voice` locally and installs the requirements as binary wheels.
No compiler/build-tool package is requested. It selects the connected dedicated
Ethernet adapter when the choice is unambiguous, or asks for a port number.

Specify the interface explicitly if needed:

```bash
bash install.sh --interface enp3s0
```

To use an installed Python 3.13 explicitly:

```bash
bash install.sh --python python3.13
```

`--python /path/to/python` selects a supported interpreter. `--dry-run` prints
the installation plan without changes. `--skip-system-packages` supports systems
where Python, venv, NetworkManager and the desktop Qt/XCB/audio libraries have
already been installed. `--skip-network` prepares only the software and saves the
chosen IP settings, leaving Ethernet configuration to the user.

## Windows

Use Windows 10/11 x64. Double-click `install_windows.cmd` and accept its UAC
request, or run it in a terminal:

```bat
install_windows.cmd
run_voice_ui.cmd
```

The PowerShell installer finds a supported x64 Python 3.10-3.13 installation,
checking Python 3.13 first. If
none is present, it downloads the signed Python 3.12.10 Windows installer from
python.org. It also installs the signed Microsoft Visual C++ runtime when
needed; this is a runtime dependency of Qt, not a compiler. Downloads are checked
with Authenticode before execution. The requirements install from wheels into
`.venv-voice`. A desktop shortcut named **openTPU Voice** starts the client.

To select a particular adapter or interpreter:

```powershell
.\install_windows.ps1 -InterfaceAlias "Ethernet 2" -Python "C:\Python313\python.exe"
```

`install_windows.cmd -Python "C:\path\to\Python313\python.exe"` selects that
same interpreter through the batch wrapper. The environment is created from
your installed Python 3.13; Python 3.12 is not installed when 3.13 is available.

The requirements select NumPy 2.2.6 on Python 3.13 and retain NumPy 1.26.4 on
Python 3.10-3.12. SciPy 1.15.3 and PySide6 6.8.1.1 provide the supported 3.13
wheels ([NumPy](https://pypi.org/project/numpy/2.2.6/),
[SciPy](https://pypi.org/project/scipy/1.15.3/),
[PySide6](https://pypi.org/project/PySide6/6.8.1.1/)). If `.venv-voice` uses a
different Python major/minor version, the installer preserves it as
`.venv-voice.previous-*` and creates the environment with the selected interpreter.
FPGA boot and model files are unaffected.

`-DryRun`, `-SkipNetwork` and `-NoShortcut` are available. A running UI uses normal
user privileges; administrator access is needed for installation/network setup.

## Ethernet and board readiness

Defaults are laptop **172.16.142.168/24**, FPGA **172.16.142.169:8020**. Both installers
reject an adapter carrying an Internet/default route and configure only the
dedicated Ethernet port. The setup adds a persistent route for the FPGA address
without assigning a default gateway. Wi-Fi and other adapters are left alone.
Original settings are recorded under `build/voice_client/network_before_*`.

Linux uses a persistent NetworkManager profile with `ipv4.never-default=yes`.
Windows disables DHCP on the selected dedicated port, then writes the IP and
board-only route to both active and persistent stores. This follows the platform
APIs described by [NetworkManager](https://networkmanager.pages.freedesktop.org/NetworkManager/NetworkManager/nm-settings-nmcli.html)
and [Microsoft NetTCPIP](https://learn.microsoft.com/en-us/powershell/module/nettcpip/new-netipaddress).

When several ports are available, choose the one connected directly to the FPGA.
An unplugged Linux profile is saved and will activate when its link comes up.
The final board probe reads capabilities/firmware only. If the board is offline
or has different firmware, installation completes with a pending-board message;
boot the board with the matching firmware before using the UI.

Configuration is saved to `build/voice_client/client.json`. Custom addressing is
available through Linux `--host-address`, `--board-address`, `--prefix`, or Windows
`-HostAddress`, `-BoardAddress`, `-PrefixLength`. The client launcher reads those
saved values and always uses Ethernet-only mode, with no JTAG recovery.

The existing `tools/zu3eg/voice_ui.sh` also selects the installed client environment
when present. `AUDIO_PYTHON` retains its development-workstation override.

Python installer source: [Python 3.12.10](https://www.python.org/downloads/release/python-31210/).
Runtime source: [Microsoft Visual C++ Redistributable](https://learn.microsoft.com/en-us/cpp/windows/latest-supported-vc-redist).
