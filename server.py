#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Duet Flash Station — local web app for bench-flashing Duet 2 (SAM4E) boards.

Stdlib only (no pip installs). Serves a single-page UI and does all device work
server-side: poll for SAM-BA, run `bossac`, detect the post-flash power-cycle,
read M115/M122 over USB serial to identify the board, and put a never-configured
board onto WiFi with M587.

Run:  python3 server.py        then open http://127.0.0.1:8753
"""

import glob, json, os, queue, re, select, shutil, signal, subprocess, sys, termios
import threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import klipper_build
import sd_image

HERE = Path(__file__).resolve().parent
FW_DIR = HERE / "firmware"
BOARDS_JSON = HERE / "boards.json"
PORT = int(os.environ.get("PORT", "8753"))

SAMBA_USB = "03eb:6124"          # Atmel SAM-BA ROM bootloader
DUET_CDC = "1d50:60ec"           # RRF firmware CDC (Duet 2 WiFi/Ethernet)
KLIPPER_CDC = "1d50:614e"        # Klipper USB CDC
FW_URL = "https://github.com/Duet3D/RepRapFirmware/releases/download/{v}/Duet2CombinedFirmware.bin"
WIFI_TIMEOUT = 30                # seconds to wait for association + DHCP after M552 S1

# ---- shared state -------------------------------------------------------------

LOCK = threading.RLock()         # serialize device access (poller vs flash vs identify)
SUBS = []                        # SSE subscriber queues
STATE = {"phase": "empty", "device": None, "chip": None, "busy": False,
         "progress": None, "last": None, "fw": None}   # fw: 'rrf' | 'klipper' (when running firmware)


def publish(event):
    """Push an event dict to every connected SSE client."""
    for q in list(SUBS):
        try:
            q.put_nowait(event)
        except queue.Full:
            pass


def set_state(**kw):
    STATE.update(kw)
    publish({"type": "state", "state": STATE})


def log(msg, level="info"):
    publish({"type": "log", "level": level, "msg": msg, "ts": time.time()})


# ---- device helpers -----------------------------------------------------------

def usb_has(vidpid):
    try:
        out = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return False
    return vidpid.lower() in out.lower()


def tty_devices():
    return sorted(str(p) for p in Path("/dev").glob("ttyACM*"))


def bossac_info(dev):
    """Return parsed `bossac -i` dict, or None if not a SAM-BA device."""
    try:
        r = subprocess.run(["bossac", "-p", dev, "-i"], capture_output=True,
                           text=True, timeout=12)
    except Exception:
        return None
    if "ATSAM4E" not in r.stdout:
        return None
    info = {}
    for line in r.stdout.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            info[k.strip()] = v.strip()
    return info


def serial_query(dev, cmd, timeout=3.0, settle=0.25):
    """Send one G/M-code over USB-CDC and return the reply (termios raw, no pyserial)."""
    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        a = termios.tcgetattr(fd)
        a[0] = a[1] = a[3] = 0                    # iflag oflag lflag -> raw
        a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        # Baud goes in the ispeed/ospeed slots of the attribute list. Python's
        # termios does NOT expose cfsetispeed/cfsetospeed on any platform or
        # version — calling them raises AttributeError.
        a[4] = a[5] = termios.B115200
        a[6][termios.VMIN] = 0
        a[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, a)
        termios.tcflush(fd, termios.TCIOFLUSH)
        time.sleep(settle)
        try:                                       # drain anything pending
            while select.select([fd], [], [], 0)[0]:
                if not os.read(fd, 4096):
                    break
        except OSError:
            pass
        os.write(fd, (cmd + "\n").encode())
        end, buf = time.time() + timeout, b""
        while time.time() < end:
            if select.select([fd], [], [], 0.3)[0]:
                try:
                    chunk = os.read(fd, 4096)
                except (BlockingIOError, OSError):
                    chunk = b""
                if chunk:
                    buf += chunk
        return buf.decode(errors="replace").replace("\r", "")
    finally:
        os.close(fd)


def identify(dev):
    """Read M115 + Board ID from a booted board. Returns dict."""
    m115 = ""
    for _ in range(4):
        m115 = serial_query(dev, "M115", 4)
        if "ELECTRONICS" in m115:
            break
        time.sleep(1.5)
    m = re.search(r"FIRMWARE_VERSION:\s*([0-9.]+)", m115)
    version = m.group(1) if m else None
    m = re.search(r"ELECTRONICS:\s*(Duet \w+[^F]*?)\s*FIRMWARE", m115)
    variant = m.group(1).strip() if m else None
    nic = "WiFi" if (variant and "WiFi" in variant) else ("Ethernet" if variant else None)
    m122 = serial_query(dev, "M122 B0", 4)
    m = re.search(r"Board ID:\s*([A-Z0-9-]+)", m122)
    board_id = m.group(1) if m else None
    return {"fw": "rrf", "version": version, "variant": variant,
            "nic": nic, "board_id": board_id}


def klipper_serial_id():
    """A booted Klipper board exposes /dev/serial/by-id/usb-Klipper_<mcu>_<chipid>-if00."""
    for p in glob.glob("/dev/serial/by-id/*Klipper*"):
        m = re.search(r"Klipper_([a-z0-9]+)_([0-9A-Fa-f]+)", os.path.basename(p))
        if m:
            return {"mcu": m.group(1), "chipid": m.group(2).upper(),
                    "dev": os.path.realpath(p)}
    return None


def identify_klipper():
    """Identify a Klipper board via its USB serial-by-id (MCU + unique chip id)."""
    sid = klipper_serial_id()
    if not sid:
        return {"fw": "klipper", "version": None, "variant": "Klipper",
                "nic": None, "board_id": None}
    return {"fw": "klipper", "version": "klipper",
            "variant": f"Klipper ({sid['mcu']})", "nic": None,
            "board_id": sid["chipid"]}


# ---- WiFi provisioning helpers ------------------------------------------------

WIFI_IP_RE = re.compile(r"IP address (\d+\.\d+\.\d+\.\d+)")
WIFI_AP_RE = re.compile(r"connected to access point (.+?)(?:,\s*IP|$)", re.IGNORECASE)


def gq(s):
    """Quote a string for an RRF gcode parameter — RRF escapes `"` by doubling it."""
    return s.replace('"', '""')


def scrub(text, *secrets):
    """Redact secrets before anything reaches the log/UI."""
    for s in secrets:
        if s:
            text = text.replace(s, "********")
    return text


def newest_klipper_bin():
    bins = sorted(FW_DIR.glob("klipper-duet2-*.bin"), key=lambda p: p.stat().st_mtime)
    return bins[-1] if bins else None


def ensure_firmware(version):
    """Download Duet2CombinedFirmware.bin for `version` into FW_DIR if missing."""
    FW_DIR.mkdir(exist_ok=True)
    dest = FW_DIR / f"Duet2CombinedFirmware-{version}.bin"
    if dest.exists() and dest.stat().st_size > 100000:
        return dest
    url = FW_URL.format(v=version)
    log(f"Downloading firmware {version} …")
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    if tmp.stat().st_size < 100000:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"download too small — bad version {version}?")
    tmp.rename(dest)
    log(f"Firmware {version} ready ({dest.stat().st_size} bytes)")
    return dest


# ---- background poller --------------------------------------------------------

def poller():
    """Continuously reflect device state, unless an action holds the lock."""
    while True:
        if not STATE["busy"] and LOCK.acquire(blocking=False):
            try:
                if usb_has(SAMBA_USB):
                    devs = tty_devices()
                    dev = devs[0] if devs else None
                    if STATE["phase"] != "samba" or STATE["device"] != dev:
                        chip = bossac_info(dev) if dev else None
                        set_state(phase="samba", device=dev, chip=chip, fw=None)
                elif usb_has(KLIPPER_CDC) or klipper_serial_id():
                    sid = klipper_serial_id()
                    dev = sid["dev"] if sid else (tty_devices() or [None])[0]
                    if STATE["phase"] != "firmware" or STATE["fw"] != "klipper":
                        set_state(phase="firmware", device=dev, chip=None, fw="klipper")
                elif usb_has(DUET_CDC):
                    devs = tty_devices()
                    dev = devs[0] if devs else None
                    if STATE["phase"] != "firmware" or STATE["fw"] != "rrf" or STATE["device"] != dev:
                        set_state(phase="firmware", device=dev, chip=None, fw="rrf")
                else:
                    if STATE["phase"] != "empty":
                        set_state(phase="empty", device=None, chip=None, fw=None)
            finally:
                LOCK.release()
        time.sleep(1.5)


# ---- actions (run in their own thread) ----------------------------------------

def do_flash(profile="rrf", version="3.6.3", rebuild=False):
    with LOCK:
        if not (STATE["phase"] == "samba" and STATE["device"]):
            log("No SAM-BA board to flash.", "error"); return
        dev = STATE["device"]
        set_state(busy=True, progress={"phase": "preparing", "pct": 0})
        try:
            if profile == "klipper":
                cached = newest_klipper_bin()
                if cached and not rebuild:
                    fw = cached
                    log(f"Using cached {fw.name} (tick Rebuild to recompile)")
                else:
                    log("Building Klipper for Duet 2 (SAM4E8E)…")
                    fw, rev = klipper_build.build_klipper(cb=lambda m: log(m))
            else:
                fw = ensure_firmware(version)
        except Exception as e:
            set_state(busy=False, progress=None); log(f"Firmware error: {e}", "error"); return
        set_state(busy=True, progress={"phase": "starting", "pct": 0})
        log(f"Flashing {fw.name} → {dev}")
        # No -R: a soft reset doesn't re-latch boot mode; UI prompts a power-cycle.
        cmd = ["bossac", "-p", dev, "-b", "-U", "-e", "-w", "-v", str(fw)]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, bufsize=1)
        verify_ok = False
        buf = ""
        while True:
            ch = proc.stdout.read(1)
            if not ch:
                break
            c = ch.decode(errors="replace")
            if c in "\r\n":
                line = buf.strip(); buf = ""
                if not line:
                    continue
                m = re.search(r"(\d+)%\s*\((\d+)/(\d+)", line)
                if m:
                    phase = "verify" if "Verify" in STATE["progress"].get("phase","") \
                            or "erify" in line else "write"
                    set_state(progress={"phase": phase, "pct": int(m.group(1))})
                elif "Verify successful" in line:
                    verify_ok = True; log("Verify successful")
                elif line.startswith(("Write ", "Verify ", "Erase", "Done")):
                    if line.startswith("Verify"):
                        set_state(progress={"phase": "verify", "pct": 0})
                    log(line)
                elif "error" in line.lower() or "fail" in line.lower():
                    log(line, "error")
            else:
                buf += c
        proc.wait()
        if verify_ok:
            set_state(busy=False, progress={"phase": "done", "pct": 100})
            log("Flash + verify clean. Power-cycle the board (unplug → 2s → replug).", "ok")
            publish({"type": "flashed"})
        else:
            set_state(busy=False, progress=None)
            log("Flash did NOT verify — check connection/cable and retry.", "error")


def do_identify():
    with LOCK:
        if STATE["phase"] != "firmware":
            log("Board isn't running firmware yet — power-cycle it first.", "error"); return
        set_state(busy=True)
        try:
            if STATE["fw"] == "klipper":
                log("Reading Klipper USB serial id …")
                info = identify_klipper()
            else:
                log(f"Reading M115 / Board ID from {STATE['device']} …")
                info = identify(STATE["device"])
        except Exception as e:
            set_state(busy=False); log(f"Identify failed: {e}", "error"); return
        set_state(busy=False, last=info)
        if info["board_id"]:
            fwlabel = "Klipper" if info["fw"] == "klipper" else f"RRF {info['version']}"
            log(f"Identified: {info['variant']} · {info['board_id']} · {fwlabel}", "ok")
            publish({"type": "identified", "info": info})
        else:
            log("Couldn't read board id — try again (board may still be booting).", "error")


def do_provision_wifi(ssid="", psk="", forget=True):
    """Store WiFi credentials on the board and bring the link up.

    M587 writes the credentials into the *ESP8266 module's* own flash — not the
    SD card, and not the SAM4E firmware. So they survive a BOSSA reflash, and a
    board that already has them will rejoin on its own after every flash. This
    step is only needed on a board that has never been on this network.

    The password is never written to disk, never echoed to the activity log, and
    never leaves this process except over the USB cable.
    """
    ssid = (ssid or "").strip()
    if not ssid:
        log("Enter an SSID first.", "error"); return
    if not psk:
        log("Enter the WiFi password first.", "error"); return
    with LOCK:
        if STATE["phase"] != "firmware" or STATE["fw"] != "rrf":
            log("WiFi setup needs a board running RepRapFirmware — flash it and "
                "power-cycle first.", "error"); return
        dev = STATE["device"]
        if not dev:
            log("No serial device for this board.", "error"); return
        set_state(busy=True)
        try:
            serial_query(dev, "M552 S0", 3)
            log("M552 S0 — WiFi disabled")
            if forget:
                serial_query(dev, 'M588 S"*"', 3)
                log('M588 S"*" — cleared stored networks')

            out = serial_query(dev, f'M587 S"{gq(ssid)}" P"{gq(psk)}"', 4)
            if re.search(r"error|bad |invalid|fail", out, re.IGNORECASE):
                log(f"M587 rejected it: {scrub(out, psk).strip()}", "error")
                set_state(busy=False); return
            log(f"M587 — saved '{ssid}' to the ESP module's flash")

            serial_query(dev, "M552 S1", 3)
            log(f"M552 S1 — associating, polling up to {WIFI_TIMEOUT}s …")
            ip = ap = None
            end = time.time() + WIFI_TIMEOUT
            while time.time() < end:
                time.sleep(2)
                out = serial_query(dev, "M552", 3)
                m = WIFI_AP_RE.search(out)
                if m:
                    ap = m.group(1).strip().strip('",')
                m = WIFI_IP_RE.search(out)
                if m and m.group(1) != "0.0.0.0":
                    ip = m.group(1); break

            if not ip:
                log("Didn't associate or get an IP in time. Usual causes:", "error")
                log("  · SSID typo, or wrong password", "error")
                log("  · 5 GHz-only network — the Duet 2's ESP8266 is 2.4 GHz only", "error")
                log("  · WPA3-only — it generally needs WPA2, or WPA2/3 mixed mode", "error")
                log("  · hidden SSID — join it once by name with the AP broadcasting", "error")
                set_state(busy=False)
                publish({"type": "wifi", "ok": False})
                return

            set_state(busy=False)
            log(f"Associated with '{ap or ssid}' — IP {ip}", "ok")
            publish({"type": "wifi", "ok": True, "ip": ip, "ssid": ap or ssid})
        except Exception as e:
            set_state(busy=False)
            log(f"WiFi setup failed: {scrub(str(e), psk)}", "error")
            publish({"type": "wifi", "ok": False})


# ---- SD card image ------------------------------------------------------------

SD = {"busy": False, "zip": None}


def do_sd_prepare(version="3.6.3", target=""):
    """Build a shelf-ready SD tree; write it to a mounted card, or zip for download."""
    if SD["busy"]:
        log("SD prepare already running.", "error"); return
    SD["busy"] = True
    publish({"type": "sd", "busy": True})
    try:
        staging = HERE / "build" / f"sd-{version}"
        log(f"Building SD image for RRF {version} (firmware + DWC + baseline config)…")
        sd_image.build_tree(version, staging, cb=lambda m: log(m))
        if target:
            sd_image.write_to_card(staging, target, cb=lambda m: log(m))
            log(f"SD card written at {target} — eject and insert into a flashed board.", "ok")
            publish({"type": "sd", "busy": False, "mode": "card"})
        else:
            zp = FW_DIR / f"sd-{version}.zip"
            sd_image.build_zip(staging, zp, cb=lambda m: log(m))
            SD["zip"] = str(zp)
            log("SD image zip ready — downloading…", "ok")
            publish({"type": "sd", "busy": False, "mode": "zip", "zip": zp.name})
    except Exception as e:
        log(f"SD prepare failed: {e}", "error")
        publish({"type": "sd", "busy": False})
    finally:
        SD["busy"] = False


# ---- board log ----------------------------------------------------------------

def load_boards():
    if BOARDS_JSON.exists():
        try:
            return json.loads(BOARDS_JSON.read_text())
        except Exception:
            return []
    return []


def save_boards(rows):
    BOARDS_JSON.write_text(json.dumps(rows, indent=2))


def boards_markdown(rows):
    out = ["# Bench-flashed boards", "",
           "| # | Board ID | Variant | Firmware | Disposition | Notes |",
           "|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        fw = "Klipper" if r.get("fw") == "klipper" else f"RRF {r.get('version','?')}"
        out.append(f"| {i} | `{r.get('board_id','—')}` | {r.get('variant','?')} | "
                   f"{fw} | {r.get('disposition','spare')} | {r.get('notes','')} |")
    return "\n".join(out) + "\n"


# ---- HTTP ---------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/index"):
            self._send(200, (HERE / "index.html").read_text(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self._send(200, json.dumps({"state": STATE}))
        elif self.path == "/api/boards":
            self._send(200, json.dumps(load_boards()))
        elif self.path == "/api/boards.md":
            self._send(200, boards_markdown(load_boards()), "text/markdown; charset=utf-8")
        elif self.path == "/api/sd/cards":
            self._send(200, json.dumps(sd_image.candidate_sd_mounts()))
        elif self.path == "/api/sd/download":
            zp = SD.get("zip")
            if zp and Path(zp).exists():
                data = Path(zp).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{Path(zp).name}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send(404, "{}")
        elif self.path == "/api/events":
            self._sse()
        else:
            self._send(404, "{}")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(n) or "{}") if n else {}
        if self.path == "/api/flash":
            threading.Thread(target=do_flash, kwargs={
                "profile": data.get("profile", "rrf"),
                "version": data.get("version", "3.6.3"),
                "rebuild": bool(data.get("rebuild"))}, daemon=True).start()
            self._send(200, "{}")
        elif self.path == "/api/identify":
            threading.Thread(target=do_identify, daemon=True).start()
            self._send(200, "{}")
        elif self.path == "/api/wifi":
            threading.Thread(target=do_provision_wifi, kwargs={
                "ssid": data.get("ssid", ""),
                "psk": data.get("psk", ""),
                "forget": bool(data.get("forget", True))}, daemon=True).start()
            self._send(200, "{}")
        elif self.path == "/api/sd/prepare":
            threading.Thread(target=do_sd_prepare, kwargs={
                "version": data.get("version", "3.6.3"),
                "target": data.get("target", "")}, daemon=True).start()
            self._send(200, "{}")
        elif self.path == "/api/boards":
            rows = load_boards(); rows.append(data); save_boards(rows)
            self._send(200, json.dumps(rows))
        else:
            self._send(404, "{}")

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        q = queue.Queue(maxsize=256)
        SUBS.append(q)
        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.write(f"data: {json.dumps({'type':'state','state':STATE})}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15)
                    self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if q in SUBS:
                SUBS.remove(q)


def main():
    FW_DIR.mkdir(exist_ok=True)
    threading.Thread(target=poller, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    signal.signal(signal.SIGINT, lambda *a: (srv.shutdown(), sys.exit(0)))
    print(f"Duet Flash Station → http://127.0.0.1:{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
