# Duet Flash Station

A small local web app that does the repeatable Duet 2 bench-flash loop we do by
hand: detect a board in SAM-BA, flash RepRapFirmware with `bossac`, prompt the
power-cycle, read `M115`/`M122` to identify the board (WiFi vs Ethernet + the
unique Board ID), and keep a board log you can export to Markdown.

Stdlib-only Python — **no pip installs**. All device work happens server-side;
the browser is just the UI (live updates over Server-Sent Events).

## Firmware profiles

- **RepRapFirmware** — downloads `Duet2CombinedFirmware.bin` for the chosen
  version from the Duet3D releases, flashes, identifies via `M115` + Board ID.
- **Klipper (integrated build)** — builds a real `klipper.bin` from source for
  the Duet 2 SAM4E8E (USB comm, no bootloader → app @ 0x400000) and flashes it
  by the same BOSSA path. On the first build it auto-vendors a complete ARM
  toolchain (xpack `arm-none-eabi-gcc`, ~290 MB, into `build/toolchain/`,
  because Homebrew's ARM gcc lacks newlib) and clones Klipper into
  `build/klipper/`. Subsequent builds reuse both; tick **Rebuild** to pull
  latest Klipper and recompile. A Klipper board is identified via its USB
  `/dev/serial/by-id/usb-Klipper_<mcu>_<chipid>` (MCU + unique chip id).
  `klipper_build.py` also runs standalone: `python3 klipper_build.py`.

## Requirements

- `bossac` on PATH (`brew install bossa`)
- `lsusb`, plus `git` + `make` for the Klipper build
- Read/write on `/dev/ttyACM*` (be in the `dialout` group, or run with sudo)
- Python 3.9+
- ~300 MB + a few minutes for the first Klipper build (toolchain + compile);
  fast thereafter

## Run

```bash
cd tools/duet-flash-station
python3 server.py
# open http://127.0.0.1:8753
```

Set a different port with `PORT=9000 python3 server.py`.

## Workflow (mirrors the manual process)

1. **Enter SAM-BA** — short the ERASE pads + press RESET on a board (DIAG goes
   solid). The banner turns blue and shows the chip (`ATSAM4E8`).
2. **Flash** — pick the RRF version (default 3.6.3; auto-downloaded into
   `firmware/` if missing) and click *Flash board*. Live write/verify progress.
3. **Power-cycle** — when it says so, fully unplug USB → 2 s → replug. (A soft
   reset or RESET-button press does **not** re-latch boot-from-flash on the
   SAM4E; only a power cycle does.) The banner turns green when firmware boots.
4. **Identify** — click *Read M115 / ID*. Shows variant + Board ID + RRF version.
   Set *Expected* to Ethernet/WiFi to catch a faulty board (populated RJ45 that
   reports WiFi = Ethernet controller not detected).
5. **Log it** — tag a disposition (spare / klipper / kit / printer / suspect) +
   notes, *Add to log*. Export the table with *Export .md*.

## Prepare SD card (shelf spare)

The **Prepare SD card** panel builds the file tree a Duet 2 wants so a
freshly-flashed board boots to DWC over WiFi and is ready for a real config:
`/firmware/` (combined + WiFi-server + SD-IAP bins), `/www/` (DuetWebControl,
unzipped), `/sys/config.g` (a minimal placeholder baseline — WiFi + HTTP only,
no kinematics, meant to be replaced at install). Pick a version and a target:

- a **mounted FAT card** (auto-detected removable mounts under `/run/media`,
  `/media`, `/mnt` — system disks are never offered) → written straight onto it;
- or **Download .zip** → unzip onto a card yourself.

Also runs standalone: `python3 sd_image.py --version 3.6.3 --zip sd.zip`
(or `--out /run/media/<user>/<card>`, `--list-cards`).

## Files

- `server.py` — backend (device ops + HTTP/SSE)
- `index.html` — single-page UI
- `klipper_build.py` — integrated Klipper SAM4E8E build (vendors toolchain)
- `sd_image.py` — SD-card image builder (firmware + DWC + baseline config)
- `firmware/`, `build/` — download/build caches (gitignored)
- `boards.json` — the board log (gitignored; export to Markdown for the repo)

## Notes / limitations

- One board at a time (matches the bench workflow).
- `ModemManager` can grab `/dev/ttyACM*` briefly on plug-in and interfere with
  the serial read; if identify reads come back empty, just click it again, or
  mask ModemManager.
- Scope is the bench-flash loop + shelf-spare SD prep. The full RRF2→RRF3
  config migration and WiFi provisioning we did for Delta-Silver is
  intentionally out of scope here (one-off, per-printer).
- The SD baseline `config.g` is a generic placeholder (no kinematics) — it gets
  the board onto DWC; the real machine config is added at install time.
