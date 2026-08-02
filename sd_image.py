#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build a shelf-ready Duet 2 SD-card image (firmware + DWC + baseline config).

Assembles the file tree a Duet 2 wants on its FAT SD card so a freshly-flashed
board boots to DWC over WiFi and is ready to receive a real machine config:

    /firmware/Duet2CombinedFirmware.bin
    /firmware/DuetWiFiServer.bin            (M997 S1 source)
    /firmware/Duet2_SDiap32_WiFiEth.bin     (SD IAP for future M997 S0)
    /www/...                                 (DuetWebControl, unzipped)
    /sys/config.g                            (minimal placeholder baseline)

Stdlib only. Can write the tree straight onto a mounted SD card, or zip it.
CLI:  python3 sd_image.py --version 3.6.3 --out /run/media/<user>/<card>
      python3 sd_image.py --version 3.6.3 --zip sd-3.6.3.zip
"""

import argparse, os, re, shutil, sys, urllib.request, zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / "firmware"                   # shared download cache (gitignored)
REL = "https://github.com/Duet3D/RepRapFirmware/releases/download/{v}/{f}"
FW_BINS = ["Duet2CombinedFirmware.bin", "DuetWiFiServer.bin", "Duet2_SDiap32_WiFiEth.bin"]
DWC_ZIP = "DuetWebControl-SD.zip"

BASELINE_CONFIG = """\
; config.g — GENERIC SHELF SPARE baseline for Duet 2 (RRF 3.x)
; -----------------------------------------------------------------------------
; PLACEHOLDER. Configures NO kinematics/drives/heaters/fans — the real machine
; type is unknown until this board is installed. It only gets the board onto
; WiFi + DWC so a real config.g can be uploaded. Replace this on deploy.
; -----------------------------------------------------------------------------
G90                         ; absolute coordinates
M83                         ; relative extruder moves
M550 P"Duet2-Spare"         ; printer name (rename per board on deploy)

; Network
M552 S1                     ; enable WiFi (credentials stored in ESP flash via M587)
M586 P0 S1                  ; enable HTTP (DWC)
M586 P1 S0                  ; disable FTP
M586 P2 S0                  ; disable Telnet

; --- Nothing else configured by design ---
; On deploy, replace with the machine's real config: drives (M569/M584/M350/
; M92/M906), kinematics (M669/M665/M666 or M208), endstops (M574 P"..."),
; Z-probe (M558 C"..."), heaters (M308/M950/M307), fans (M950 F.. + M106),
; tools (M563). Then G32/mesh + M500.
"""


def _log(cb, m):
    (cb or print)(m)


def ensure_release_file(version, fname, cb=None):
    CACHE.mkdir(exist_ok=True)
    dest = CACHE / f"{version}-{fname}"
    if dest.exists() and dest.stat().st_size > 1000:
        return dest
    url = REL.format(v=version, f=fname)
    _log(cb, f"Downloading {fname} ({version})…")
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    if tmp.stat().st_size < 1000:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"download too small — bad version {version}?")
    tmp.rename(dest)
    return dest


def build_tree(version, dest, cb=None):
    """Assemble the SD tree under `dest`. Returns the dest Path."""
    dest = Path(dest)
    for sub in ("firmware", "www", "sys", "macros"):
        (dest / sub).mkdir(parents=True, exist_ok=True)
    for b in FW_BINS:
        shutil.copy2(ensure_release_file(version, b, cb), dest / "firmware" / b)
    _log(cb, "Unpacking DuetWebControl into /www…")
    with zipfile.ZipFile(ensure_release_file(version, DWC_ZIP, cb)) as z:
        z.extractall(dest / "www")
    (dest / "sys" / "config.g").write_text(BASELINE_CONFIG)
    n = sum(1 for _ in dest.rglob("*") if _.is_file())
    _log(cb, f"SD tree ready at {dest} ({n} files)")
    return dest


def candidate_sd_mounts():
    """Removable FAT mounts that look like an SD card (never system disks)."""
    out = []
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            dev, mnt, fs = (line.split() + ["", "", ""])[:3]
            mnt = mnt.replace("\\040", " ")
            if fs in ("vfat", "exfat", "msdos") and re.match(
                    r"^/(run/media|media|mnt)/", mnt):
                try:
                    st = os.statvfs(mnt)
                    gb = st.f_blocks * st.f_frsize / 1e9
                except OSError:
                    gb = 0
                out.append({"mount": mnt, "fs": fs, "size_gb": round(gb, 1)})
    except OSError:
        pass
    return out


def write_to_card(tree, mount, cb=None):
    """Copy the SD tree onto a mounted FAT card (merges, overwrites firmware/www/sys)."""
    mount = Path(mount)
    if not mount.is_dir():
        raise RuntimeError(f"{mount} is not a mounted directory")
    cands = {c["mount"] for c in candidate_sd_mounts()}
    if str(mount) not in cands:
        raise RuntimeError(f"{mount} is not a removable FAT mount — refusing for safety")
    for sub in ("firmware", "www", "sys", "macros"):
        src = Path(tree) / sub
        if not src.is_dir():
            continue
        for f in src.rglob("*"):
            if f.is_file():
                rel = f.relative_to(tree)
                tgt = mount / rel
                tgt.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, tgt)
    _log(cb, f"Wrote SD image to {mount}")
    return str(mount)


def build_zip(tree, zippath, cb=None):
    tree = Path(tree)
    with zipfile.ZipFile(zippath, "w", zipfile.ZIP_DEFLATED) as z:
        for f in tree.rglob("*"):
            if f.is_file():
                z.write(f, f.relative_to(tree))
    _log(cb, f"Wrote {zippath} ({Path(zippath).stat().st_size} bytes)")
    return zippath


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default="3.6.3")
    ap.add_argument("--out", help="write tree to this dir (e.g. a mounted SD card)")
    ap.add_argument("--zip", help="also build a .zip of the tree")
    ap.add_argument("--list-cards", action="store_true")
    a = ap.parse_args()
    if a.list_cards:
        for c in candidate_sd_mounts():
            print(f"{c['mount']}  ({c['fs']}, {c['size_gb']} GB)")
        return
    staging = HERE / "build" / f"sd-{a.version}"
    build_tree(a.version, staging, cb=print)
    if a.out:
        if a.out in {c["mount"] for c in candidate_sd_mounts()}:
            write_to_card(staging, a.out, cb=print)
        else:
            shutil.copytree(staging, a.out, dirs_exist_ok=True)
            print(f"Copied tree to {a.out}")
    if a.zip:
        build_zip(staging, a.zip, cb=print)
    print("done")


if __name__ == "__main__":
    main()
