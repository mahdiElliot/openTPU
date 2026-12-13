# LFM voice SD boot on MYIR FZ3B

The generated image is:

```text
build/zu3eg/lfm_sd_boot/release_172_16_142_169/sd_card/BOOT.BIN
```

It targets the board confirmed in this session: **MYS-ZU3EG-8E4D / FZ3B,
4 GB DDR4**, XCZU3EG. The accelerator continues to use its existing lower-2-GB
address window and qualified D64/MCOLS2 200-MHz implementation.

## Copy to the SD card

1. Keep a backup of the SD boot partition's previous `BOOT.BIN`.
2. Copy the new `BOOT.BIN` to the **root of the FAT32 boot partition**. Existing
   unrelated files may remain; this bare-metal boot image starts its own Arm
   service directly.
3. Safely eject the card, power off the board and insert it. Keep/select the
   board's **SD1 boot mode**, then power on. The live boot-mode register was
   `0x5` in this session, already selecting SD1. Use the MYIR switch markings
   or manual if changing the mode; no unverified DIP-switch orientation is
   assumed here.
4. Connect Ethernet and start the installed laptop UI. The board listens at
   **172.16.142.169:8020**; the laptop defaults to **172.16.142.168/24**.

The SD card needs this one boot file. The image includes the first-stage
bootloader, PMU firmware, FPGA bitstream and Arm audio application. Keep
`image.bin` and `deployment.json` in the laptop's
`openTPU/build/zu3eg/lfm_board/` directory. The UI sends the prepared model to
board DDR over Ethernet after a fresh boot; the 1.53-GB model is not embedded in
`BOOT.BIN`. Vivado/JTAG is unnecessary on that laptop.

This memory layout gives openTPU exclusive ownership of board DDR. The boot
image runs the standalone audio service without a concurrent Linux system.

## Startup configuration

The FSBL source comes from the existing MYIR FZ3B platform in
`../Yolov3Tiny_acc/test_project/vitis/build/sd_boot_2026-11-10/workspace/fz3b_sd/`.
Its board-specific `psu_init.c` is copied **unchanged**. The generated generic PS
initialization in the openTPU XSA has different DDR device/address-map and PLL
values, so it is unsuitable as a substitute for this board's cold startup.

Live read-only JTAG checks matched the FZ3B source values for DDR MSTR,
ADDRMAP0/1/6, IOPLL and RPLL. The added FSBL hooks:

- Check the expected initialized DDR and board PLL values.
- Change PL0 from its factory 300-MHz setting to **100 MHz before bitstream
  configuration**, feeding the qualified 200/332.8125-MHz MMCM outputs.
- Select 32-bit HPM0-LPD control and 128-bit HP0/HP1 data interfaces.
- Set both HP ports to 16 read credits, four write credits and static QoS zero.
- Check the accelerator ID, 200-MHz clock metadata and architecture hash before
  handoff to the existing audio application.

The packaged `monitor.elf` is byte-identical to the deployment's current
application. Its initialized ELF segment begins at `0x00100000`, and the image
hands it A53-0 secure EL3 execution. Thus its firmware identity and model layout
continue to match the laptop's existing `deployment.json`.

## Rebuild and evidence

Run on the development workstation with its existing Vitis 2022.2 installation:

```bash
.venv/bin/python -m tools.zu3eg.build_sd_boot \
  --out build/zu3eg/lfm_sd_boot/new_release
```

Use a fresh output directory so an existing package is preserved. Inputs can be
selected through `--platform`, `--hardware` and `--deployment`. The original
platform, bitstream and audio ELF are preserved. The build does not write an SD
card, eMMC or QSPI flash.

The release directory contains the BIF, component hashes, build/readback logs,
the patched FSBL source/BSP and `manifest.json`. Offline validation checks the
boot header and partition-header checksums, BootROM PMU-firmware presence, PL
partition presence, secure EL3/A53-0 attributes and every packaged initialized
application byte against the source ELF. Focused tests verify the hook register
changes and reject corrupted boot images.

Check `manifest.json` for live-test status. A successful Bootgen build or a
volatile JTAG component test does not establish that SD cold boot has passed.
The first power-on with the new SD file is the final end-to-end boot check.

References: [AMD ZynqMP SD-boot guide](https://www.xilinx.com/support/documents/sw_manuals/xilinx2022_2/ug1137-zynq-ultrascale-mpsoc-swdev.pdf#page=61),
[AMD Bootgen 2022.2 guide](https://www.xilinx.com/support/documents/sw_manuals/xilinx2022_2/ug1283-bootgen-user-guide.pdf).
