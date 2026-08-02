#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Integrated Klipper firmware build for Duet 2 (SAM4E8E).

Produces a flashable `klipper.bin` from source for the Duet 2 WiFi/Ethernet
(SAM4E8E, USB comm, no bootloader → app at 0x400000, which is bossac's base).
The resulting bin is flashed by the same BOSSA path as RepRapFirmware.

Usable two ways:
  - imported by server.py  → build_klipper(log_cb=...) returns Path to the bin
  - standalone for testing  → `python3 klipper_build.py`
"""

import json, os, shutil, subprocess, sys, tempfile, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "build" / "klipper"          # Klipper checkout (gitignored)
TC = HERE / "build" / "toolchain"          # vendored ARM toolchain (gitignored)
OUT = HERE / "firmware"                    # where we copy the built bin
KLIPPER_GIT = "https://github.com/Klipper3d/klipper.git"
# xpack arm-none-eabi-gcc bundles gcc+binutils+newlib (Homebrew's lacks newlib).
XPACK_API = "https://api.github.com/repos/xpack-dev-tools/arm-none-eabi-gcc-xpack/releases/latest"

# Duet 2 SAM4E8E over USB. make olddefconfig fills the rest from Kconfig
# defaults (FLASH_APPLICATION_ADDRESS=0x400000 for SAM4 = no bootloader;
# USB serial number from CHIPID → unique /dev/serial/by-id name).
SEED_CONFIG = """\
CONFIG_MACH_ATSAM=y
CONFIG_MACH_SAM4E8E=y
CONFIG_ATSAM_USB=y
"""


def _log(cb, msg):
    (cb or print)(msg)


def _has_newlib(gcc, env):
    """True if this gcc can find newlib headers (stdint.h) for Cortex-M4."""
    try:
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "t.c"
            c.write_text("#include <stdint.h>\nint main(){return 0;}\n")
            r = subprocess.run([gcc, "-mcpu=cortex-m4", "--specs=nosys.specs",
                                "-c", str(c), "-o", str(Path(d) / "t.o")],
                               env=env, capture_output=True, timeout=30)
            return r.returncode == 0
    except Exception:
        return False


def ensure_toolchain(cb=None):
    """Return a bin dir containing a complete arm-none-eabi-gcc (with newlib).

    Prefers a system toolchain that has newlib; otherwise uses (downloading if
    needed) the vendored xpack toolchain under build/toolchain/.
    """
    sys_gcc = shutil.which("arm-none-eabi-gcc")
    if sys_gcc and _has_newlib("arm-none-eabi-gcc", dict(os.environ)):
        _log(cb, f"Using system toolchain: {sys_gcc}")
        return None                                    # already on PATH
    vendored = TC / "bin" / "arm-none-eabi-gcc"
    if vendored.exists():
        _log(cb, "Using vendored xpack toolchain")
        return TC / "bin"
    # download xpack
    _log(cb, "Fetching xpack arm-none-eabi-gcc (one-time, ~290 MB)…")
    with urllib.request.urlopen(XPACK_API, timeout=30) as r:
        rel = json.load(r)
    url = next(a["browser_download_url"] for a in rel["assets"]
               if a["name"].endswith("linux-x64.tar.gz"))
    TC.mkdir(parents=True, exist_ok=True)
    tgz = TC.parent / "tc.tar.gz"
    with urllib.request.urlopen(url, timeout=600) as r, open(tgz, "wb") as f:
        shutil.copyfileobj(r, f)
    _log(cb, f"Extracting {url.split('/')[-1]}…")
    subprocess.run(["tar", "-xzf", str(tgz), "-C", str(TC), "--strip-components=1"],
                   check=True)
    tgz.unlink(missing_ok=True)
    if not vendored.exists():
        raise RuntimeError("toolchain extraction failed")
    return TC / "bin"


def toolchain_env(cb=None):
    """Return an environment with a complete arm-none-eabi-gcc on PATH."""
    env = dict(os.environ)
    bindir = ensure_toolchain(cb)
    if bindir:
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
    if not _has_newlib("arm-none-eabi-gcc", env):
        raise RuntimeError("arm-none-eabi-gcc found but newlib (stdint.h) missing")
    return env


def _run(cmd, cwd, env, cb):
    """Run a command, streaming combined output to the log callback."""
    _log(cb, f"$ {' '.join(cmd)}")
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, bufsize=1)
    for line in p.stdout:
        _log(cb, line.rstrip())
    p.wait()
    if p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}")


def ensure_source(cb=None):
    SRC.parent.mkdir(parents=True, exist_ok=True)
    if (SRC / ".git").exists():
        _log(cb, "Updating Klipper source…")
        _run(["git", "fetch", "--depth", "1", "origin"], SRC, os.environ, cb)
        _run(["git", "reset", "--hard", "origin/HEAD"], SRC, os.environ, cb)
    else:
        _log(cb, "Cloning Klipper…")
        _run(["git", "clone", "--depth", "1", KLIPPER_GIT, str(SRC)], HERE, os.environ, cb)
    rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=SRC,
                        capture_output=True, text=True).stdout.strip()
    _log(cb, f"Klipper at {rev}")
    return rev


def build_klipper(cb=None):
    """Build klipper.bin for the Duet 2 SAM4E8E. Returns (Path, klipper_rev)."""
    env = toolchain_env(cb)
    gcc_ver = subprocess.run(["arm-none-eabi-gcc", "--version"], env=env,
                            capture_output=True, text=True).stdout.splitlines()[0]
    _log(cb, f"Toolchain: {gcc_ver}")
    rev = ensure_source(cb)

    (SRC / ".config").write_text(SEED_CONFIG)
    _run(["make", "olddefconfig"], SRC, env, cb)            # resolve full config
    _run(["make", "clean"], SRC, env, cb)
    _run(["make", f"-j{os.cpu_count() or 2}"], SRC, env, cb)

    built = SRC / "out" / "klipper.bin"
    if not built.exists() or built.stat().st_size < 1000:
        raise RuntimeError("build finished but out/klipper.bin is missing/empty")
    OUT.mkdir(exist_ok=True)
    dest = OUT / f"klipper-duet2-{rev}.bin"
    shutil.copy2(built, dest)
    _log(cb, f"Built {dest.name} ({dest.stat().st_size} bytes)")
    return dest, rev


if __name__ == "__main__":
    try:
        path, rev = build_klipper(cb=print)
        print(f"\nOK → {path}  (klipper {rev})")
    except Exception as e:
        print(f"\nBUILD FAILED: {e}", file=sys.stderr)
        sys.exit(1)
