#!/usr/bin/env python3
"""
VoltCheck - Laptop battery drain-test & health monitor.

Live data  : CallNtPowerInformation / GetSystemPowerStatus via ctypes (no deps)
Static data: powercfg /batteryreport HTML + WMI root\\wmi fallback (one-shot)
UI         : customtkinter + embedded matplotlib graph
Report     : self-contained HTML (inline SVG chart) + CSV log export
Demo       : simulated drain for machines without a battery (python battery_monitor.py --demo)
"""

import ctypes
import csv
import hashlib
import html
import json
import math
import os
import queue
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from tkinter import filedialog, messagebox

import customtkinter as ctk
import matplotlib

matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

# ---------------------------------------------------------------- constants

APP_NAME = "VoltCheck"
APP_VERSION = "1.4.1"
GITHUB_REPO = "gcnewbief/VoltTest"   # releases feed for the update check
SAMPLE_MS = 2000               # poll interval
GRAPH_MAX_POINTS = 5400        # ~3h of data at 2s

BG        = "#0a0e0a"          # near-black, green tint
PANEL     = "#101510"
PANEL_ALT = "#0c110c"
BORDER    = "#1d2b1d"
GREEN     = "#00e676"
GREEN_DIM = "#1b5e20"
LIME      = "#9ccc65"           # light green - "worn but fine" health tier
TEAL      = "#69f0ae"
BLUE      = "#40c4ff"
PURPLE    = "#b388ff"           # second-battery line - distinct from B1 green
TEXT      = "#d9ffe4"
TEXT_DIM  = "#6f8f76"
ORANGE    = "#ffab40"
RED       = "#ff5252"
GRID      = "#1c281c"

HEALTH_GOOD = 90.0            # >= green: excellent
HEALTH_FAIR = 65.0            # >= light green: normal wear, nothing to flag
HEALTH_WORN = 40.0            # >= orange: worn, worth watching; below = red


def _health_color(h: float) -> str:
    """4-tier health colour. Unknown (<0) renders dim; >=90 green,
    >=65 light green, >=40 orange, below that red."""
    if h < 0:
        return TEXT_DIM
    if h >= HEALTH_GOOD:
        return GREEN
    if h >= HEALTH_FAIR:
        return LIME
    if h >= HEALTH_WORN:
        return ORANGE
    return RED
DROP_FAULT_PCT = 3            # % drop per sample that suggests a dead cell
SPIKE_W = 55                  # sustained discharge rate worth flagging (W)
LOW_BATT_PCT = 10             # below this, % drops are normal — no dead-cell
                            # faults; during a test the report auto-saves here
CHARGE_STALL_PCT = 98         # at/above this %, no gain while "charging" is
                            # normal top-off behaviour - no stall fault

APP_DIR = os.path.dirname(os.path.abspath(sys.argv[0] if getattr(sys, "frozen", False) else __file__))
LOG_DIR = os.path.join(APP_DIR, "logs")
REPORT_DIR = os.path.join(APP_DIR, "reports")
CFG_PATH = os.path.join(APP_DIR, "voltcheck.ini")
YT_DEFAULT = ("https://www.youtube.com/results?search_query="
              "norwegian+train+cab+view+livestream")


# ---------------------------------------------------------------- ctypes data

class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


class SYSTEM_BATTERY_STATE(ctypes.Structure):
    # 4 x BOOLEAN + Spare1[3] + Tag = 8 bytes, then ULONGs from offset 8
    _fields_ = [
        ("AcOnLine", ctypes.c_bool),
        ("BatteryPresent", ctypes.c_bool),
        ("Charging", ctypes.c_bool),
        ("Discharging", ctypes.c_bool),
        ("Spare1", ctypes.c_bool * 3),
        ("Tag", ctypes.c_byte),
        ("MaxCapacity", ctypes.c_ulong),        # full-charged capacity, mWh
        ("RemainingCapacity", ctypes.c_ulong),  # mWh
        ("RateOfCharge", ctypes.c_int32),       # mW; + charging, - discharging
        ("EstimatedTime", ctypes.c_ulong),      # seconds, 0xFFFFFFFF = unknown
        ("DefaultAlert1", ctypes.c_ulong),
        ("DefaultAlert2", ctypes.c_ulong),
    ]


@dataclass
class LiveReading:
    present: bool = False
    plugged: bool = False
    charging: bool = False
    discharging: bool = False
    percent: int = -1                       # -1 = unknown
    remaining_mwh: int = 0
    full_charge_mwh: int = 0
    rate_mw: int = 0                        # signed: + charging, - discharging
    voltage_mv: int = 0
    est_secs: int = -1                      # seconds to empty (discharging)


def _read_power_status() -> LiveReading:
    """Live battery data straight from powrprof/kernel32 - no WMI needed."""
    r = LiveReading()
    try:
        sps = SYSTEM_POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
            r.present = sps.BatteryFlag != 128 and sps.BatteryLifePercent != 255
            r.plugged = sps.ACLineStatus == 1
            r.percent = sps.BatteryLifePercent if sps.BatteryLifePercent <= 100 else -1
            r.charging = bool(sps.BatteryFlag & 8)
    except Exception:
        pass
    try:
        sbs = SYSTEM_BATTERY_STATE()
        # CallNtPowerInformation(InformationLevel=5 SystemBatteryState)
        rc = ctypes.windll.powrprof.CallNtPowerInformation(
            5, None, 0, ctypes.byref(sbs), ctypes.sizeof(sbs))
        if rc == 0:
            r.present = r.present or sbs.BatteryPresent
            r.plugged = r.plugged or bool(sbs.AcOnLine)
            r.charging = r.charging or bool(sbs.Charging)
            r.discharging = bool(sbs.Discharging)
            # sentinel values: 0xFFFFFFFF capacity unknown / 0x80000000 rate unknown
            if sbs.RemainingCapacity != 0xFFFFFFFF:
                r.remaining_mwh = int(sbs.RemainingCapacity)
            if sbs.MaxCapacity != 0xFFFFFFFF:
                r.full_charge_mwh = int(sbs.MaxCapacity)
            r.rate_mw = 0 if sbs.RateOfCharge == -2147483648 else int(sbs.RateOfCharge)
            r.est_secs = -1 if sbs.EstimatedTime == 0xFFFFFFFF else int(sbs.EstimatedTime)
    except Exception:
        pass
    # reconcile: some firmware leaves the flags stale - trust AC line + charging bit
    if r.present and not r.plugged and not r.charging:
        r.discharging = True
    return r


def _run_ps(script: str, timeout: int = 20) -> str:
    """Run a PowerShell snippet, return stdout (never raises)."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout or ""
    except Exception:
        return ""


def _fetch_static_wmi() -> dict:
    """One-shot WMI probe for design capacity / cycle count / identity.
    Returns arrays so multi-battery systems are fully covered."""
    script = (
        "$d = @(Get-CimInstance -Namespace root/wmi -ClassName BatteryStaticData -ErrorAction SilentlyContinue);"
        "$c = @(Get-CimInstance -Namespace root/wmi -ClassName BatteryCycleCount -ErrorAction SilentlyContinue);"
        "$b = @(Get-CimInstance -ClassName Win32_Battery -ErrorAction SilentlyContinue);"
        "[pscustomobject]@{"
        "  designed  = @($d | ForEach-Object { $_.DesignedCapacity });"
        "  chemistry = @($d | ForEach-Object { $_.Chemistry });"
        "  serial    = @($d | ForEach-Object { $_.SerialNumber });"
        "  mfg       = @($d | ForEach-Object { $_.ManufactureName });"
        "  devname   = @($d | ForEach-Object { $_.DeviceName });"
        "  cycles    = @($c | ForEach-Object { $_.CycleCount });"
        "  win_name  = @($b | ForEach-Object { $_.Name });"
        "  win_devid = @($b | ForEach-Object { $_.DeviceID });"
        "} | ConvertTo-Json"
    )
    try:
        return json.loads(_run_ps(script)) or {}
    except Exception:
        return {}


_PWR_LABELS = ("NAME", "MANUFACTURER", "SERIAL NUMBER", "CHEMISTRY",
               "DESIGN CAPACITY", "FULL CHARGE CAPACITY", "CYCLE COUNT")


def _fetch_powercfg_static() -> dict:
    """Parse `powercfg /batteryreport` HTML -> one dict per installed battery."""
    path = os.path.join(os.environ.get("TEMP", APP_DIR), "voltcheck_pwr.html")
    try:
        subprocess.run(["powercfg", "/batteryreport", "/output", path],
                       capture_output=True, timeout=30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = open(path, encoding="utf-8", errors="ignore").read()
    except Exception:
        return {"batteries": []}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

    # isolate the "Installed batteries" section (each battery is its own table)
    sec = re.search(r"Installed batteries\s*</h2>(.*?)(?=<h2>)", text, re.S)
    text = sec.group(1) if sec else text
    pairs = re.findall(
        r'<span class="label">\s*(' + "|".join(_PWR_LABELS) +
        r")\s*</span></td><td[^>]*>\s*([^<]*?)\s*</td>", text)

    def mwh(s):
        m = re.search(r"([\d,]+)\s*mWh", s or "")
        return int(m.group(1).replace(",", "")) if m else 0

    batteries, cur = [], {}
    for lbl, val in pairs:
        if lbl == "NAME" and cur:          # a new battery table begins
            batteries.append(cur)
            cur = {}
        cur[lbl] = html.unescape(val.strip())
    if cur:
        batteries.append(cur)

    for b in batteries:
        b["design_mwh"] = mwh(b.get("DESIGN CAPACITY"))
        b["full_charge_mwh"] = mwh(b.get("FULL CHARGE CAPACITY"))
    return {"batteries": batteries}


@dataclass
class StaticInfo:
    # aggregates across ALL installed batteries
    name: str = ""
    manufacturer: str = ""
    serial: str = ""
    chemistry: str = ""
    design_mwh: int = 0
    full_charge_mwh: int = 0
    cycle_count: str = "-"
    batteries: list = field(default_factory=list)  # per-battery dicts

    @property
    def count(self) -> int:
        return max(len(self.batteries), 1) if self.batteries or self.design_mwh else 0

    @property
    def health_pct(self) -> float:
        if self.design_mwh and self.full_charge_mwh:
            return self.full_charge_mwh / self.design_mwh * 100.0
        return -1.0


def fetch_static_info() -> StaticInfo:
    info = StaticInfo()
    batts = _fetch_powercfg_static().get("batteries", [])
    info.batteries = [{
        "name": b.get("NAME", ""), "manufacturer": b.get("MANUFACTURER", ""),
        "serial": b.get("SERIAL NUMBER", ""), "chemistry": b.get("CHEMISTRY", ""),
        "design_mwh": b.get("design_mwh", 0),
        "full_charge_mwh": b.get("full_charge_mwh", 0),
        "cycle_count": b.get("CYCLE COUNT", "-"),
    } for b in batts]

    info.design_mwh = sum(b["design_mwh"] for b in info.batteries)
    info.full_charge_mwh = sum(b["full_charge_mwh"] for b in info.batteries)
    if info.batteries:
        first = info.batteries[0]
        info.name = " + ".join(b["name"] or "?" for b in info.batteries) \
            if len(info.batteries) > 1 else first["name"]
        info.manufacturer = first["manufacturer"]
        info.serial = " / ".join(b["serial"] for b in info.batteries if b["serial"])
        info.chemistry = first["chemistry"]
        info.cycle_count = " / ".join(b["cycle_count"] for b in info.batteries) or "-"

    wmi = _fetch_static_wmi()  # fill gaps (BatteryStaticData when present)
    if not info.design_mwh and wmi.get("designed"):
        info.design_mwh = sum(int(x) for x in wmi["designed"] if x)
    win_names = [str(x).strip() for x in (wmi.get("win_name") or []) if x]
    # powercfg can list fewer packs than WMI sees - join the fuller list so
    # every installed pack's model shows
    if win_names and (not info.name or len(win_names) > len(info.batteries)):
        info.name = " + ".join(win_names)
    if not info.manufacturer and wmi.get("mfg"):
        info.manufacturer = str(wmi["mfg"][0]).strip()
    if not info.serial and wmi.get("serial"):
        info.serial = " / ".join(str(x).strip() for x in wmi["serial"] if x)
    if not info.chemistry and wmi.get("chemistry"):
        info.chemistry = str(wmi["chemistry"][0]).strip()
    if info.cycle_count in ("-", "") and wmi.get("cycles"):
        info.cycle_count = " / ".join(str(x) for x in wmi["cycles"] if x is not None)
    return info


# ---------------------------------------------------------------- demo provider

class DemoBattery:
    """Simulated drain incl. a fake dead-cell drop at ~65% (runs 60x speed)."""

    SPEED = 60

    def __init__(self):
        self.t0 = time.time()
        self.capacity = 48000
        self.remaining = float(self.capacity)
        self.dropped = False
        # second simulated pack so dual-battery UI paths can be exercised
        self.capacity2 = 32000
        self.remaining2 = float(self.capacity2)
        self.dropped2 = False
        self.pack_pcts: tuple = ()

    def static(self) -> StaticInfo:
        return StaticInfo(name="DemoCell X1 + DemoCell S2", manufacturer="VoltCheck Sim",
                          serial="SIM-0001", chemistry="Li-ion",
                          design_mwh=56000, full_charge_mwh=48000,
                          cycle_count="312",
                          batteries=[
                              {"name": "DemoCell X1", "manufacturer": "VoltCheck Sim",
                               "serial": "SIM-0001", "chemistry": "Li-ion",
                               "design_mwh": 56000, "full_charge_mwh": 48000,
                               "cycle_count": "312"},
                              {"name": "DemoCell S2", "manufacturer": "VoltCheck Sim",
                               "serial": "SIM-0002", "chemistry": "Li-ion",
                               "design_mwh": 36000, "full_charge_mwh": 32000,
                               "cycle_count": "410"},
                          ])

    def read(self, dt: float) -> LiveReading:
        dt *= self.SPEED
        rate = -(15000 + 4000 * math.sin(time.time() / 30) + random.uniform(-1500, 1500))
        self.remaining += rate * dt / 3600  # mWh over dt
        self.remaining2 += rate * 1.18 * dt / 3600  # pack 2 drains a little harder
        pct = self.remaining / self.capacity * 100
        if not self.dropped and pct < 65:
            self.remaining -= self.capacity * 0.06       # sudden 6% drop
            self.dropped = True
        pct2 = self.remaining2 / self.capacity2 * 100
        if not self.dropped2 and pct2 < 50:
            self.remaining2 -= self.capacity2 * 0.05     # pack 2 stumbles at 50%
            self.dropped2 = True
        pct = max(0.0, self.remaining / self.capacity * 100)
        pct2 = max(0.0, self.remaining2 / self.capacity2 * 100)
        self.pack_pcts = (int(round(pct)), int(round(pct2)))
        return LiveReading(present=True, plugged=False, discharging=True,
                           percent=int(round(pct)),
                           remaining_mwh=int(self.remaining),
                           full_charge_mwh=self.capacity,
                           rate_mw=int(rate), voltage_mv=int(11000 + pct * 12),
                           est_secs=int(self.remaining / (-rate) * 3600))


# ---------------------------------------------------------------- user sim

class LoadSim:
    """Human-ish CPU load: PBKDF2 runs in OpenSSL (outside the GIL) so one
    thread per core gives real multi-core load. Duty cycle wanders like a
    person working - bursts, pauses, light periods."""

    def __init__(self):
        self._stop = threading.Event()
        self.target = 0.35
        self._threads: list[threading.Thread] = []
        self.active = False

    def start(self):
        self._stop.clear()
        self.active = True
        n = os.cpu_count() or 4
        for _ in range(n):
            t = threading.Thread(target=self._worker, daemon=True)
            t.start()
            self._threads.append(t)
        threading.Thread(target=self._wander, daemon=True).start()

    def stop(self):
        self.active = False
        self._stop.set()
        self._threads.clear()

    def _worker(self):
        salt = os.urandom(16)
        while not self._stop.is_set():
            t0 = time.perf_counter()
            budget = self.target * 0.1            # busy secs per 100ms window
            while time.perf_counter() - t0 < budget:
                hashlib.pbkdf2_hmac("sha256", b"voltcheck", salt, 4000)
            time.sleep(max(0.001, 0.1 - (time.perf_counter() - t0)))

    def _wander(self):
        rng = random.Random()
        while not self._stop.is_set():
            roll = rng.random()
            if roll < 0.12:                       # burst: "opened an app"
                self.target = rng.uniform(0.6, 0.85)
                dwell = rng.uniform(2, 5)
            elif roll < 0.25:                     # pause: "reading / typing"
                self.target = rng.uniform(0.03, 0.08)
                dwell = rng.uniform(2, 6)
            else:                                 # normal work
                self.target = rng.uniform(0.3, 0.55)
                dwell = rng.uniform(5, 14)
            self._stop.wait(dwell)


# ---------------------------------------------------------------- recording

@dataclass
class Sample:
    ts: float
    percent: int
    remaining_mwh: int
    rate_mw: int
    voltage_mv: int
    plugged: bool
    charging: bool
    pack_pcts: tuple = ()          # per-pack % (dual-battery systems)


@dataclass
class Event:
    ts: float
    level: str      # "ok" | "warn" | "fault" | "info"
    text: str


class Recorder:
    def __init__(self):
        self.samples: list[Sample] = []
        self.events: list[Event] = []
        self.recording = False
        self.csv_path = ""
        self._csv_file = None
        self._csv_writer = None
        self.start_ts = 0.0

    def start(self, carry: bool = False):
        """Start a new CSV. carry=True keeps the current samples/events (a
        loaded log being continued) and writes them into the new file."""
        os.makedirs(LOG_DIR, exist_ok=True)
        if not carry:
            self.samples.clear()
            self.events.clear()
        self.recording = True
        self.start_ts = time.time()
        self.csv_path = os.path.join(
            LOG_DIR, "drain_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".csv")
        self._csv_file = open(self.csv_path, "w", newline="", encoding="utf-8")
        self._csv_writer = csv.writer(self._csv_file)
        self._csv_writer.writerow(
            ["timestamp", "iso_time", "percent", "remaining_mwh",
             "rate_mw", "voltage_mv", "plugged", "charging", "pack_pcts"])
        for s in self.samples:
            self._write_row(s)

    def stop(self):
        self.recording = False
        self._csv_writer = None
        if self._csv_file:
            self._csv_file.close()
            self._csv_file = None

    def _write_row(self, s: Sample):
        self._csv_writer.writerow(
            [f"{s.ts:.3f}", datetime.fromtimestamp(s.ts).isoformat(timespec="seconds"),
             s.percent, s.remaining_mwh, s.rate_mw, s.voltage_mv,
             int(s.plugged), int(s.charging),
             "|".join(str(p) for p in s.pack_pcts)])
        self._csv_file.flush()

    def add(self, s: Sample):
        self.samples.append(s)
        if self._csv_writer:
            self._write_row(s)


# ---------------------------------------------------------------- report

def _svg_chart(samples: list[Sample], w=920, h=260) -> str:
    if len(samples) < 2:
        return '<p style="color:#6f8f76">Not enough samples to chart.</p>'
    pad_l, pad_r, pad_t, pad_b = 46, 46, 18, 30
    iw, ih = w - pad_l - pad_r, h - pad_t - pad_b
    t0, t1 = samples[0].ts, samples[-1].ts
    span = max(t1 - t0, 1)
    rates = [abs(s.rate_mw) for s in samples]
    rmax = max(max(rates), 1)

    def x(ts): return pad_l + (ts - t0) / span * iw
    def yp(p): return pad_t + (1 - p / 100) * ih
    def yr(mw): return pad_t + (1 - mw / rmax) * ih

    parts = [f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
             f'xmlns="http://www.w3.org/2000/svg" style="background:{PANEL_ALT};'
             f'border:1px solid {BORDER};border-radius:8px">']
    for gp in range(0, 101, 25):          # horizontal gridlines (percent)
        y = yp(gp)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w-pad_r}" y2="{y:.1f}" '
                     f'stroke="{GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l-6}" y="{y+4:.1f}" fill="{TEXT_DIM}" '
                     f'font-size="10" text-anchor="end">{gp}%</text>')
    for i in range(5):                     # time labels
        ts = t0 + span * i / 4
        parts.append(f'<text x="{x(ts):.1f}" y="{h-8}" fill="{TEXT_DIM}" font-size="10" '
                     f'text-anchor="middle">{datetime.fromtimestamp(ts):%H:%M}</text>')
    # charge % line - or one line per pack on dual-battery machines
    dual = any(s.pack_pcts for s in samples)
    if dual:
        for j, (col, lbl) in enumerate(((GREEN, "B1"), (PURPLE, "B2"))):
            pts = " ".join(f"{x(s.ts):.1f},{yp(s.pack_pcts[j]):.1f}"
                           for s in samples
                           if len(s.pack_pcts) > j and s.pack_pcts[j] >= 0)
            parts.append(f'<polyline points="{pts}" fill="none" stroke="{col}" '
                         f'stroke-width="1.8"/>')
            # legend in the top margin, not over the traces
            parts.append(f'<text x="{pad_l+10+j*46}" y="{pad_t-8}" fill="{col}" '
                         f'font-size="10">&#8212; {lbl}</text>')
    else:
        pts = " ".join(f"{x(s.ts):.1f},{yp(s.percent):.1f}" for s in samples)
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{GREEN}" '
                     f'stroke-width="1.8"/>')
    # power line coloured by direction: blue discharging, orange charging.
    # consecutive same-sign samples are grouped so a polyline never bridges
    # a direction flip (a zero-rate sample continues the current run, and
    # each new run starts on the previous sample so the line is unbroken);
    # flips get a dot like the live graph's transition markers
    runs, run, sgn, prev, flips = [], [], -1, None, []
    for s in samples:
        g = 1 if s.rate_mw > 0 else (-1 if s.rate_mw < 0 else sgn)
        if g != sgn and run:
            runs.append((sgn, run))
            run = [prev] if prev else []
            flips.append(s)
        sgn = g
        run.append(s)
        prev = s
    if run:
        runs.append((sgn, run))
    for g, rs in runs:
        rpts = " ".join(f"{x(s.ts):.1f},{yr(abs(s.rate_mw)):.1f}" for s in rs)
        parts.append(f'<polyline points="{rpts}" fill="none" '
                     f'stroke="{ORANGE if g > 0 else BLUE}" '
                     f'stroke-width="1" opacity="0.6"/>')
    for s in flips:
        parts.append(f'<circle cx="{x(s.ts):.1f}" cy="{yr(abs(s.rate_mw)):.1f}" '
                     f'r="3" fill="{TEXT}"/>')
    parts.append(f'<text x="{w-pad_r-82}" y="{pad_t-8}" fill="{BLUE}" font-size="10" '
                 f'text-anchor="end">&#8212; discharge ({rmax//1000}W max)</text>')
    parts.append(f'<text x="{w-pad_r-6}" y="{pad_t-8}" fill="{ORANGE}" font-size="10" '
                 f'text-anchor="end">&#8212; charge</text>')
    parts.append('</svg>')
    return "".join(parts)


def generate_report(rec: Recorder, st: StaticInfo, demo: bool) -> str:
    os.makedirs(REPORT_DIR, exist_ok=True)
    now = datetime.now()
    path = os.path.join(REPORT_DIR, f"report_{now:%Y%m%d_%H%M%S}.html")
    samples = rec.samples
    dur = (samples[-1].ts - samples[0].ts) if len(samples) > 1 else 0
    pct_first = samples[0].percent if samples else 0
    pct_last = samples[-1].percent if samples else 0
    discharged = [s for s in samples if not s.plugged and s.rate_mw < 0]
    avg_w = (sum(-s.rate_mw for s in discharged) / len(discharged) / 1000) if discharged else 0
    drain_per_hr = ((pct_first - pct_last) / (dur / 3600)) if dur > 60 else 0
    health = st.health_pct
    h_color = _health_color(health)
    faults = [e for e in rec.events if e.level == "fault"]
    warns = [e for e in rec.events if e.level == "warn"]
    verdict, v_color = ("PASS — no anomalies detected", GREEN)
    if health >= 0 and health < HEALTH_WORN:
        verdict, v_color = "FAIL — battery health critically low, replacement recommended", RED
    elif faults:
        verdict, v_color = f"FAIL — {len(faults)} fault(s) detected (possible dead cell / gauge fault)", RED
    elif warns or (health >= 0 and health < HEALTH_FAIR):
        verdict, v_color = "CAUTION — battery is noticeably worn or warnings were recorded", ORANGE
    elif health >= 0 and health < HEALTH_GOOD:
        verdict, v_color = "PASS — battery shows normal wear", LIME

    def card(title, value, color=TEXT):
        return (f'<div class="card"><div class="ct">{html.escape(title)}</div>'
                f'<div class="cv" style="color:{color}">{html.escape(str(value))}</div></div>')

    ev_rows = "".join(
        f'<tr><td>{datetime.fromtimestamp(e.ts):%H:%M:%S}</td>'
        f'<td class="{e.level}">{e.level.upper()}</td>'
        f'<td>{html.escape(e.text)}</td></tr>'
        for e in rec.events) or '<tr><td colspan="3" style="color:#6f8f76">No events recorded.</td></tr>'

    batt_rows = ""
    if len(st.batteries) > 1:
        for i, b in enumerate(st.batteries, 1):
            bh = (b["full_charge_mwh"] / b["design_mwh"] * 100) if b["design_mwh"] else -1
            bc = _health_color(bh)
            batt_rows += (
                f'<tr><td>Battery {i}</td><td>{html.escape(b["name"] or "-")}</td>'
                f'<td>{html.escape(b["serial"] or "-")}</td>'
                f'<td>{b["design_mwh"]:,} mWh</td><td>{b["full_charge_mwh"]:,} mWh</td>'
                f'<td>{html.escape(str(b["cycle_count"]))}</td>'
                f'<td style="color:{bc};font-weight:700">'
                f'{f"{bh:.0f}%" if bh >= 0 else "n/a"}</td></tr>')
        batt_rows = ("<h2>Per-battery detail</h2><table><tr><th>#</th><th>Name</th>"
                     "<th>Serial</th><th>Design</th><th>Full charge</th>"
                     "<th>Cycles</th><th>Health</th></tr>" + batt_rows + "</table>")

    doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>VoltCheck Battery Report {now:%Y-%m-%d %H:%M}</title><style>
body{{background:{BG};color:{TEXT};font-family:'Segoe UI',Arial,sans-serif;margin:32px}}
h1{{color:{GREEN};margin-bottom:4px}} h2{{color:{TEAL};border-bottom:1px solid {BORDER};padding-bottom:6px}}
.meta{{color:{TEXT_DIM};margin-bottom:24px}}
.cards{{display:flex;flex-wrap:wrap;gap:12px;margin:16px 0}}
.card{{background:{PANEL};border:1px solid {BORDER};border-radius:8px;padding:14px 20px;min-width:160px}}
.ct{{color:{TEXT_DIM};font-size:11px;text-transform:uppercase;letter-spacing:1px}}
.cv{{font-size:22px;font-weight:600;margin-top:4px}}
table{{border-collapse:collapse;width:100%;margin-top:8px}}
td,th{{border:1px solid {BORDER};padding:6px 10px;text-align:left;font-size:13px}}
th{{background:{PANEL};color:{TEAL}}} td{{background:{PANEL_ALT}}}
.ok{{color:{GREEN}}}.warn{{color:{ORANGE}}}.fault{{color:{RED}}}.info{{color:{TEAL}}}
.verdict{{font-size:20px;font-weight:700;padding:14px 20px;border-radius:8px;
background:{PANEL};border:1px solid {BORDER};margin:20px 0}}
</style></head><body>
<h1>VoltCheck Battery Report{' <span style="color:#ffab40;font-size:14px">[DEMO DATA]</span>' if demo else ''}</h1>
<div class="meta">Generated {now:%Y-%m-%d %H:%M:%S} · VoltCheck v{APP_VERSION}</div>
<div class="verdict" style="color:{v_color}">VERDICT: {html.escape(verdict)}</div>
<h2>Battery{' (aggregate — ' + str(len(st.batteries)) + ' installed)' if len(st.batteries) > 1 else ''}</h2><div class="cards">
{card("Name", st.name or "-")}{card("Manufacturer", st.manufacturer or "-")}
{card("Serial", st.serial or "-")}{card("Chemistry", st.chemistry or "-")}
{card("Cycle count", st.cycle_count)}
</div><div class="cards">
{card("Design capacity", f"{st.design_mwh:,} mWh" if st.design_mwh else "-")}
{card("Full charge capacity", f"{st.full_charge_mwh:,} mWh" if st.full_charge_mwh else "-")}
{card("Health", f"{health:.1f}%" if health >= 0 else "n/a", h_color)}
</div>
{batt_rows}
<h2>Drain test</h2><div class="cards">
{card("Duration", f"{int(dur//3600)}h {int(dur%3600//60)}m {int(dur%60)}s")}
{card("Start / end charge", f"{pct_first}% → {pct_last}%")}
{card("Avg discharge rate", f"{avg_w:.1f} W")}
{card("Drain rate", f"{drain_per_hr:.1f} %/hr")}
{card("Samples", len(samples))}
{card("Faults / warnings", f"{len(faults)} / {len(warns)}", RED if faults else (ORANGE if warns else GREEN))}
</div>
<h2>Charge over time</h2>{_svg_chart(samples)}
<h2>Event log</h2>
<table><tr><th>Time</th><th>Level</th><th>Event</th></tr>{ev_rows}</table>
</body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return path


# ---------------------------------------------------------------- UI

def fmt_dur(secs: float) -> str:
    secs = int(secs)
    return f"{secs//3600}:{secs%3600//60:02d}:{secs%60:02d}"


def _ver_tuple(s: str) -> tuple:
    """'v1.2.0' -> (1, 2, 0) for release-tag comparison."""
    return tuple(int(x) for x in re.findall(r"\d+", s)[:3])


class App(ctk.CTk):
    def __init__(self, demo: bool = False):
        super().__init__()
        self.title(f"{APP_NAME} v{APP_VERSION}")
        ctk.set_appearance_mode("dark")
        self.configure(fg_color=BG)
        self.update_idletasks()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.wm_geometry(f"{min(1180, sw - 60)}x{min(980, sh - 70)}+20+20")
        self.minsize(900, 760)

        self.demo = demo
        self.rec = Recorder()
        self.live_samples: list[Sample] = []          # rolling buffer, always live
        self._view_samples = self.live_samples        # what the graph shows
        self._loaded_csv = ""                         # log open for review/continue
        self._auto_reported = False                   # low-% report already saved
        self.demo_batt = DemoBattery() if demo else None
        self.static = StaticInfo()
        self.last_sample: Sample | None = None
        self.last_ts = 0.0
        self.charge_stall_since = 0.0
        self._report_busy = False
        self._upd_retried = False
        self._voltages: list[int] = []
        self._wmi_packs: list = []
        self._wmi_fcc: list[int] = []
        self._drain_unlocked = False
        self._saved_power: dict = {}
        self._awake_unlocked = False
        self._saved_awake: dict = {}
        self._ui_queue: queue.Queue = queue.Queue()  # threads -> main thread
        self.sim = LoadSim()
        self._yt_url = self._load_cfg()

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._log("info", f"{APP_NAME} started" + (" [DEMO MODE]" if demo else ""))
        threading.Thread(target=self._load_static, daemon=True).start()
        threading.Thread(target=self._check_update, daemon=True).start()
        if not self.demo_batt:
            threading.Thread(target=self._poll_wmi, daemon=True).start()
        self.after(300, self._tick)

    # ---------------- layout

    def _build_ui(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)   # body absorbs shrink, top bar fixed

        # top bar
        top = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, height=44)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        top.grid_propagate(False)
        ctk.CTkLabel(top, text=f"⚡ VOLTCHECK  v{APP_VERSION}", text_color=GREEN,
                     font=("Consolas", 20, "bold")).pack(side="left", padx=16)
        self.update_lbl = ctk.CTkLabel(top, text="", text_color=ORANGE,
                                       font=("Consolas", 12, "bold"), cursor="hand2")
        self.update_lbl.pack(side="left")
        self.rec_lbl = ctk.CTkLabel(top, text="● IDLE", text_color=TEXT_DIM,
                                    font=("Consolas", 14, "bold"))
        self.rec_lbl.pack(side="right", padx=16)
        self.clock_lbl = ctk.CTkLabel(top, text="", text_color=TEXT_DIM,
                                      font=("Consolas", 12))
        self.clock_lbl.pack(side="right", padx=8)

        # bottom: content row + log
        body = ctk.CTkFrame(self, fg_color=BG)
        body.grid(row=1, column=0, columnspan=2, sticky="nsew")
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        side = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=8, width=280,
                            border_color=BORDER, border_width=1)
        side.grid(row=0, column=0, sticky="ns", padx=(10, 5), pady=10)
        side.grid_propagate(False)
        side.grid_rowconfigure(0, weight=1)   # spacer above
        side.grid_rowconfigure(2, weight=1)   # spacer below
        side.grid_columnconfigure(0, weight=1)

        # live stats + buttons as one block. The scrollable sits between two
        # weighted spacer rows: while the block fits, the viewport is shrunk
        # to the content so it centres and never scrolls; only when the panel
        # is too short - small window or high DPI - does it fill and scroll.
        inner = ctk.CTkScrollableFrame(side, fg_color="transparent",
                                       scrollbar_button_color=BORDER,
                                       scrollbar_button_hover_color=GREEN_DIM)
        inner.grid(row=1, column=0, sticky="nsew")
        block = ctk.CTkFrame(inner, fg_color="transparent")
        block.pack(fill="x")

        side_canvas = getattr(inner, "_parent_canvas", None)
        side_vsb = getattr(inner, "_scrollbar", None)
        if side_canvas is None:
            # customtkinter internals changed - fill the panel and always scroll
            inner.grid_configure(row=0, rowspan=3, sticky="nsew")
            self._fit_side = lambda: None
        else:
            def _fit_side(_=None):
                # canvas is a raw tk widget - height is physical px
                avail = max(0, side.winfo_height() - 4)
                need = block.winfo_reqheight()
                if need > avail:          # overflow: fill, show scrollbar
                    if side_vsb is not None:
                        side_vsb.grid()
                    side_canvas.configure(height=max(60, avail))
                else:                     # fits: shrink to content, centre, no scrollbar
                    if side_vsb is not None:
                        side_vsb.grid_remove()
                    side_canvas.configure(height=max(60, need))
            side.bind("<Configure>", lambda e: _fit_side())
            block.bind("<Configure>", lambda e: _fit_side())
            self.after(150, _fit_side)
            self._fit_side = _fit_side   # re-fit each _tick; heals stale measurements

        self.pct_lbl = self._mk_label(block, "–%", ("Consolas", 34, "bold"), GREEN, pady=(4, 0))
        self.state_lbl = self._mk_label(block, "Detecting…", ("Segoe UI", 14), TEXT_DIM)
        self.rate_lbl = self._mk_label(block, "", ("Consolas", 16, "bold"), BLUE, pady=(4, 0))
        self.eta_lbl = self._mk_label(block, "", ("Segoe UI", 12), TEXT_DIM, pady=(0, 2))
        self.pack_lbl = self._mk_label(block, "", ("Segoe UI", 11), TEAL)
        # empty CTkLabels still request full height -> unpack them so they
        # don't leave dead space between the stats and the buttons
        self.eta_lbl.pack_forget()
        self.pack_lbl.pack_forget()
        self._side_sep = ctk.CTkFrame(block, fg_color=BORDER, height=1)
        self._side_sep.pack(fill="x", padx=14, pady=(2, 0))

        btn = ctk.CTkFrame(block, fg_color="transparent")
        btn.pack(fill="x", padx=14, pady=(6, 0))
        self.test_btn = ctk.CTkButton(
            btn, text="▶  START DRAIN TEST", fg_color=GREEN_DIM, hover_color="#2e7d32",
            text_color="#eaffea", font=("Segoe UI", 13, "bold"),
            command=self._toggle_test)
        self.test_btn.pack(fill="x", pady=1)
        self.cancel_btn = ctk.CTkButton(
            btn, text="✕  CANCEL (discard)", fg_color="#3a1a1a", hover_color="#5a2626",
            text_color="#ff8a80", font=("Segoe UI", 12, "bold"),
            command=self._cancel_test, state="disabled")
        self.cancel_btn.pack(fill="x", pady=1)
        self.drain_btn = ctk.CTkButton(
            btn, text="🔋  DRAIN TO EMPTY: OFF", fg_color="#1a2b1a",
            hover_color="#274427", text_color=ORANGE,
            font=("Segoe UI", 12, "bold"), command=self._toggle_drain)
        self.drain_btn.pack(fill="x", pady=1)
        self.awake_btn = ctk.CTkButton(
            btn, text="💤  KEEP AWAKE: OFF", fg_color="#1a2b1a",
            hover_color="#274427", text_color=ORANGE,
            font=("Segoe UI", 12, "bold"), command=self._toggle_awake)
        self.awake_btn.pack(fill="x", pady=1)
        self.sim_btn = ctk.CTkButton(
            btn, text="👤  USER SIM: OFF", fg_color="#1a2b1a",
            hover_color="#274427", text_color=TEAL,
            font=("Segoe UI", 12, "bold"), command=self._toggle_sim)
        self.sim_btn.pack(fill="x", pady=1)
        self.yt_btn = ctk.CTkButton(
            btn, text="📺  YT VIDEO TEST", fg_color="#1a2b1a",
            hover_color="#274427", text_color=TEAL,
            font=("Segoe UI", 12, "bold"), command=self._yt_test)
        self.yt_btn.pack(fill="x", pady=1)
        self.yt_btn.bind("<Button-3>", lambda e: self._yt_url_prompt())
        ctk.CTkButton(btn, text="�  OPEN LOG", fg_color="#1a2b1a",
                      hover_color="#274427", text_color=TEAL,
                      font=("Segoe UI", 12, "bold"),
                      command=self._open_log).pack(fill="x", pady=1)
        ctk.CTkButton(btn, text="�📄  GENERATE REPORT", fg_color="#1a2b1a",
                      hover_color="#274427", text_color=TEAL,
                      font=("Segoe UI", 12, "bold"),
                      command=self._gen_report).pack(fill="x", pady=1)
        ctk.CTkButton(btn, text="🪟  WINDOWS REPORT", fg_color="#1a2b1a",
                      hover_color="#274427", text_color=TEXT_DIM,
                      font=("Segoe UI", 12, "bold"),
                      command=self._windows_report).pack(fill="x", pady=1)

        # graph
        graphf = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=8,
                              border_color=BORDER, border_width=1)
        graphf.grid(row=0, column=1, sticky="nsew", padx=(5, 10), pady=10)

        self.fig = Figure(figsize=(6, 4), dpi=100, facecolor=PANEL)
        self.ax = self.fig.add_subplot(111)
        self.ax2 = self.ax.twinx()
        for a in (self.ax, self.ax2):
            a.set_facecolor(PANEL_ALT)
            for s in a.spines.values():
                s.set_color(BORDER)
            a.tick_params(colors=TEXT_DIM, labelsize=8)
        self.ax.set_ylim(0, 100)
        self.ax.set_ylabel("Charge %", color=GREEN, fontsize=9)
        self.ax2.set_ylabel("Power W", color=BLUE, fontsize=9)
        self.ax.grid(True, color=GRID, linewidth=0.6)
        self.ax.set_title("Charge / discharge", color=TEXT_DIM, fontsize=10,
                          loc="center")
        (self.line_pct,) = self.ax.plot([], [], color=GREEN, lw=1.6)
        (self.line_rate,) = self.ax2.plot([], [], color=BLUE, lw=0.9, alpha=0.65)
        (self.line_chg,) = self.ax2.plot([], [], color=ORANGE, lw=0.9, alpha=0.75)
        # legends hug the outside top corners so they never cover the traces
        self.ax2.legend([self.line_rate, self.line_chg],
                        ["discharging", "charging"], loc="lower right",
                        bbox_to_anchor=(1.0, 1.0), borderaxespad=0.2,
                        fontsize=7, facecolor=PANEL_ALT, edgecolor=BORDER,
                        labelcolor=TEXT_DIM)
        (self.line_b1,) = self.ax.plot([], [], color=GREEN, lw=1.6)
        (self.line_b2,) = self.ax.plot([], [], color=PURPLE, lw=1.6)
        self.legend_batt = self.ax.legend(
            [self.line_b1, self.line_b2], ["B1", "B2"], loc="lower left",
            bbox_to_anchor=(0.0, 1.0), borderaxespad=0.2,
            fontsize=7, facecolor=PANEL_ALT, edgecolor=BORDER,
            labelcolor=TEXT_DIM)
        self.legend_batt.set_visible(False)
        # run after the outside legends exist so it reserves room for them
        self.fig.tight_layout(pad=1.2)
        self.anom_scatter = self.ax.scatter([], [], color=RED, s=18, zorder=5)
        self.trans_scatter = self.ax2.scatter([], [], color=TEXT, s=14, zorder=5)
        self.canvas = FigureCanvasTkAgg(self.fig, master=graphf)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=4, pady=4)

        # info tile strip: battery health + capacity, always visible. Tiles
        # widen to fill the window but floor at TILE_W and scroll sideways
        # past that - small windows / high-DPI never squish them
        strip = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=8,
                             border_color=BORDER, border_width=1)
        strip.grid(row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 8))
        tilesf = ctk.CTkScrollableFrame(strip, orientation="horizontal",
                                        fg_color="transparent", height=100,
                                        scrollbar_button_color=BORDER,
                                        scrollbar_button_hover_color=GREEN_DIM)
        tilesf.pack(fill="x")

        TILE_W = 190
        tile_frames = []

        def tile(title):
            f = ctk.CTkFrame(tilesf, fg_color=PANEL_ALT, corner_radius=6,
                             width=TILE_W, height=94)
            f.pack_propagate(False)
            f.pack(side="left", fill="y", padx=5, pady=6)
            tile_frames.append(f)
            ctk.CTkLabel(f, text=title, font=("Segoe UI", 9, "bold"),
                         text_color=TEXT_DIM).pack(anchor="w", padx=10, pady=(5, 0))
            return f

        def vtile(title):
            v = ctk.CTkLabel(tile(title), text="–",
                             font=("Consolas", 13, "bold"), text_color=TEXT,
                             justify="left")
            v.pack(anchor="w", padx=10, pady=(2, 8))
            return v

        tf = tile("BATTERY HEALTH")
        self.health_lbl = ctk.CTkLabel(tf, text="–",
                                       font=("Consolas", 16, "bold"), text_color=GREEN)
        self.health_lbl.pack(anchor="w", padx=10)
        self.health_bar = ctk.CTkProgressBar(tf, fg_color=PANEL,
                                             progress_color=GREEN, height=9)
        self.health_bar.pack(fill="x", padx=10, pady=(2, 7))
        self.health_bar.set(0)

        tf = tile("BATTERY")
        self.batt_info = ctk.CTkLabel(tf, text="", font=("Segoe UI", 10),
                                      text_color=TEXT, justify="left")
        self.batt_info.pack(anchor="w", padx=10)
        self.cycle_lbl = ctk.CTkLabel(tf, text="", font=("Segoe UI", 9),
                                      text_color=TEXT_DIM, justify="left")
        self.cycle_lbl.pack(anchor="w", padx=10, pady=(0, 6))

        self.cap_rem = vtile("REMAINING")
        self.cap_fcc = vtile("FULL CHARGE")
        self.cap_des = vtile("DESIGN")

        def _fit_tiles(_=None):
            # winfo is physical px; CTk widths are in unscaled units that get
            # multiplied by widget scaling - convert so tiles fill or scroll
            sc = ctk.ScalingTracker.get_widget_scaling(strip) or 1
            w = max(TILE_W, int((strip.winfo_width() - 60) / 5 / sc))
            for f in tile_frames:
                f.configure(width=w)
            self.batt_info.configure(wraplength=w - 20)
            self.cycle_lbl.configure(wraplength=w - 20)
        strip.bind("<Configure>", lambda e: _fit_tiles())
        self.after(150, _fit_tiles)

        # event log
        logf = ctk.CTkFrame(body, fg_color=PANEL, corner_radius=8,
                            border_color=BORDER, border_width=1, height=110)
        logf.grid(row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 10))
        logf.grid_propagate(False)
        self.log_box = ctk.CTkTextbox(logf, fg_color=PANEL_ALT, text_color=TEXT,
                                      font=("Consolas", 11), corner_radius=6)
        self.log_box.pack(fill="both", expand=True, padx=6, pady=6)
        self.log_box.configure(state="disabled")
        self._log_tags = {"info": TEAL, "ok": GREEN, "warn": ORANGE, "fault": RED}
        inner = self.log_box._textbox
        for k, c in self._log_tags.items():
            inner.tag_configure(k, foreground=c)

    def _mk_label(self, parent, text, font, color, pady=(0, 0)):
        l = ctk.CTkLabel(parent, text=text, font=font, text_color=color)
        l.pack(pady=pady)
        return l

    # ---------------- logging / events

    def _log(self, level: str, text: str, ts: float | None = None):
        t = datetime.fromtimestamp(ts) if ts else datetime.now()
        self.rec.events.append(Event(ts or time.time(), level, text))
        self.log_box.configure(state="normal")
        inner = self.log_box._textbox
        inner.insert("end", f"[{t.strftime('%H:%M:%S')}] ", "info")
        inner.insert("end", text + "\n", level)
        inner.see("end")
        self.log_box.configure(state="disabled")

    # ---------------- static info

    def _poll_wmi(self):
        """WMI BatteryStatus per pack every ~8s - fallback for fields the
        kernel API can't give us (voltage always; rate/capacity on some kit)."""
        while True:
            try:
                out = _run_ps(
                    "$bs = @(Get-CimInstance -Namespace root/wmi -ClassName"
                    " BatteryStatus -ErrorAction SilentlyContinue | Select-Object"
                    " Voltage,ChargeRate,DischargeRate,RemainingCapacity,"
                    "Discharging,Charging,PowerOnline);"
                    "$fc = @(Get-CimInstance -Namespace root/wmi -ClassName"
                    " BatteryFullChargedCapacity -ErrorAction SilentlyContinue"
                    " | ForEach-Object { $_.FullChargedCapacity });"
                    "[pscustomobject]@{ packs = $bs; fcc = $fc }"
                    " | ConvertTo-Json -Compress")
                data = json.loads(out) if out.strip() else None
                if data:
                    packs = data.get("packs") or []
                    self._wmi_packs = packs if isinstance(packs, list) else [packs]
                    fcc = data.get("fcc") or []
                    fcc = fcc if isinstance(fcc, list) else [fcc]
                    self._wmi_fcc = [int(x) for x in fcc
                                     if isinstance(x, (int, float)) and x > 0]
                    packs = self._wmi_packs
                    volts = [b["Voltage"] for b in packs
                             if isinstance(b.get("Voltage"), int) and b["Voltage"] > 0]
                    if volts:
                        self._voltages = volts
            except Exception:
                pass
            time.sleep(8)

    def _merge_wmi(self, r: LiveReading) -> LiveReading:
        """Fill gaps in the kernel reading with the last WMI poll."""
        packs = self._wmi_packs
        if not packs:
            return r
        if not r.present:
            r.present = True
        if not r.remaining_mwh:
            r.remaining_mwh = sum(b.get("RemainingCapacity") or 0 for b in packs)
        if not r.discharging:
            r.discharging = any(b.get("Discharging") for b in packs) or \
                            (r.present and not r.plugged)
        if not r.charging:
            r.charging = any(b.get("Charging") for b in packs)
        if r.rate_mw == 0:
            UNK = -2147483648
            if r.charging:
                r.rate_mw = sum(max(b.get("ChargeRate") or 0, 0)
                                for b in packs if b.get("ChargeRate") != UNK)
            elif r.discharging:
                r.rate_mw = -sum(max(b.get("DischargeRate") or 0, 0)
                                 for b in packs if b.get("DischargeRate") != UNK)
        return r

    def _load_static(self):
        if self.demo_batt:
            st = self.demo_batt.static()
        else:
            st = fetch_static_info()
        self._ui_queue.put(lambda: self._apply_static(st))

    def _apply_static(self, st: StaticInfo):
        self.static = st
        self.cap_des.configure(text=f"{st.design_mwh:,} mWh" if st.design_mwh else "unknown")
        if st.full_charge_mwh:
            self.cap_fcc.configure(text=f"{st.full_charge_mwh:,} mWh")
        h = st.health_pct
        if h >= 0:
            col = _health_color(h)
            self.health_bar.set(min(h, 100) / 100)
            self.health_bar.configure(progress_color=col)
            self.health_lbl.configure(text=f"{h:.0f}%", text_color=col)
            if h < HEALTH_WORN:
                self._log("fault", f"Battery health {h:.0f}% — critically low, replace battery")
            elif h < HEALTH_FAIR:
                self._log("warn", f"Battery health {h:.0f}% — worn ({st.full_charge_mwh:,}/{st.design_mwh:,} mWh)")
            else:
                self._log("ok", f"Battery health {h:.0f}% ({st.full_charge_mwh:,}/{st.design_mwh:,} mWh)")
        else:
            self.health_lbl.configure(text="n/a", text_color=TEXT_DIM)
            self._log("warn", "Design capacity unavailable — health cannot be computed")

        # per-battery health (matters on dual-battery machines e.g. ThinkPads)
        per = []
        for i, b in enumerate(st.batteries, 1):
            bh = (b["full_charge_mwh"] / b["design_mwh"] * 100) if b["design_mwh"] else -1
            per.append(bh)
            tag = f"Battery {i} ({b['name'] or '?'})"
            if 0 <= bh < HEALTH_WORN:
                self._log("fault", f"{tag}: health {bh:.0f}% — critically low")
            elif 0 <= bh < HEALTH_FAIR:
                self._log("warn", f"{tag}: health {bh:.0f}% — worn")
        if len(per) > 1 and min(per) >= 0 and max(per) - min(per) > 25:
            self._log("warn", f"Battery imbalance: health spread "
                              f"{min(per):.0f}%–{max(per):.0f}% across units")

        if len(st.batteries) > 1:
            names = " + ".join(b["name"] or "?" for b in st.batteries)
            desc = " · ".join(x for x in (names, st.chemistry or st.manufacturer) if x)
            self._log("info", f"{len(st.batteries)} batteries: " +
                              ", ".join(f"{b['name'] or '?'} ({b['full_charge_mwh']:,}/"
                                        f"{b['design_mwh']:,} mWh)" for b in st.batteries))
        else:
            desc = " · ".join(x for x in (st.name, st.manufacturer, st.chemistry) if x)
        self.batt_info.configure(text=desc[:64])
        if len(per) > 1:
            self.cycle_lbl.configure(
                text="Per-unit health: " + " · ".join(f"B{i} {x:.0f}%" for i, x in enumerate(per, 1)))
        else:
            self.cycle_lbl.configure(
                text=f"Cycles: {st.cycle_count}   S/N: {st.serial or '-'}")

    # ---------------- update check

    @staticmethod
    def _upd_ctxs():
        """TLS contexts to try, best first. Machines with stale Windows
        roots work via certifi; AV/proxy TLS inspection can send chains
        that strict verification rejects - the last context still
        verifies but without VERIFY_X509_STRICT."""
        ctxs = [None]
        try:
            import certifi
            ctxs.append(ssl.create_default_context(cafile=certifi.where()))
        except ImportError:
            pass
        if hasattr(ssl, "VERIFY_X509_STRICT"):
            lax = ssl.create_default_context()
            lax.verify_flags &= ~ssl.VERIFY_X509_STRICT
            ctxs.append(lax)
        return ctxs

    def _check_update(self):
        """One-shot GitHub releases check. Stays quiet on any failure
        (offline, rate-limited, no releases) - it's a nicety, not vital."""
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                headers={"Accept": "application/vnd.github+json",
                         "User-Agent": f"{APP_NAME}/{APP_VERSION}"})
            data, last_err = None, None
            for ctx in self._upd_ctxs():
                try:
                    data = json.loads(
                        urllib.request.urlopen(req, timeout=10,
                                               context=ctx).read())
                    break
                except urllib.error.URLError as e:
                    # urllib wraps TLS failures in URLError - only fall
                    # through to the next context when the reason is SSL
                    if not isinstance(getattr(e, "reason", None), ssl.SSLError):
                        raise
                    last_err = e
                except ssl.SSLError as e:
                    last_err = e
            if data is None:
                raise last_err
            ver = str(data.get("tag_name", "")).lstrip("vV")
            if ver and _ver_tuple(ver) > _ver_tuple(APP_VERSION):
                url = data.get("html_url") or \
                    f"https://github.com/{GITHUB_REPO}/releases"
                self._ui_queue.put(lambda: self._show_update(ver, url))
            elif ver:
                self._ui_queue.put(self._show_uptodate)
        except Exception as e:
            self._ui_queue.put(lambda e=e: self._log(
                "dim", f"Update check failed: {e}"))
            if not self._upd_retried:
                # retry once in ~45s - network/VPN may not be up at app start
                self._upd_retried = True
                self._ui_queue.put(lambda: self.after(45_000, self._check_update))

    def _show_uptodate(self):
        self.update_lbl.configure(text="✓ up to date", text_color=TEAL,
                                  cursor="arrow")

    def _show_update(self, ver: str, url: str):
        self.update_lbl.configure(text=f"⬇ new version: v{ver}",
                                  text_color=ORANGE, cursor="hand2")
        self.update_lbl.bind("<Button-1>", lambda e: webbrowser.open(url))
        self._log("info", f"Update available: v{ver} (running v{APP_VERSION}) — "
                          "click ⬇ in the title bar to download")

    # ---------------- polling loop

    def _tick(self):
        while True:                          # run work queued by bg threads
            try:
                self._ui_queue.get_nowait()()
            except queue.Empty:
                break
        now = time.time()
        dt = max(now - self.last_ts, 0.1) if self.last_ts else SAMPLE_MS / 1000
        self.last_ts = now
        self.clock_lbl.configure(text=datetime.now().strftime("%H:%M:%S"))
        self._fit_side()

        r = self.demo_batt.read(dt) if self.demo_batt else _read_power_status()
        if not self.demo_batt:
            r = self._merge_wmi(r)
        if not r.present and not self.demo_batt:
            self.pct_lbl.configure(text="NO\nBATT", text_color=TEXT_DIM)
            self.state_lbl.configure(text="No battery detected — use --demo")
            self.after(SAMPLE_MS, self._tick)
            return

        if not r.voltage_mv and self._voltages:
            r.voltage_mv = self._voltages[0]
        s = Sample(now, r.percent, r.remaining_mwh, r.rate_mw, r.voltage_mv,
                   r.plugged, r.charging)
        if self.demo_batt:
            s.pack_pcts = self.demo_batt.pack_pcts
        elif len(self._wmi_packs) == 2 and len(self._wmi_fcc) == 2:
            pp = []
            for i in range(2):
                fcc = self._wmi_fcc[i]
                rem = self._wmi_packs[i].get("RemainingCapacity") or 0
                pp.append(min(100, int(rem * 100 / fcc)) if rem else -1)
            s.pack_pcts = tuple(pp)
        if s.rate_mw == 0:
            s.rate_mw = self._derive_rate(s)   # firmware gave no rate -> measure it
        self._analyze(s)
        self.live_samples.append(s)
        if len(self.live_samples) > GRAPH_MAX_POINTS:
            del self.live_samples[:len(self.live_samples) - GRAPH_MAX_POINTS]
        if self.rec.recording:
            self.rec.add(s)
            # battery is nearly dead - save a report now, the machine may
            # cut power before the test is stopped manually
            if (not self._auto_reported and not s.plugged
                    and 0 <= s.percent <= LOW_BATT_PCT):
                self._auto_reported = True
                self._log("warn", f"Battery at {s.percent}% — auto-saving report "
                                  "before shutdown")
                self._gen_report(open_browser=False)
        self.last_sample = s
        self._refresh_stats(r, s)
        self._refresh_graph()
        self.after(SAMPLE_MS, self._tick)

    def _derive_rate(self, s: Sample) -> int:
        """Estimate charge rate in mW from capacity deltas over ~15s window.
        Sign convention matches firmware: + charging, - discharging."""
        for old in reversed(self.live_samples[-40:]):
            if s.ts - old.ts >= 15 and old.remaining_mwh and s.remaining_mwh:
                return int((s.remaining_mwh - old.remaining_mwh)
                           * 3600 / (s.ts - old.ts))
        return 0

    def _analyze(self, s: Sample):
        prev = self.last_sample
        if prev:
            drop = prev.percent - s.percent
            # drops below LOW_BATT_PCT are normal - cells fall off a cliff
            # near empty; only flag mid-range drops as dead-cell suspects
            if (s.percent >= 0 and prev.percent >= 0 and not s.plugged
                    and s.percent > LOW_BATT_PCT and drop >= DROP_FAULT_PCT):
                self._log("fault", f"SUDDEN DROP {prev.percent}%→{s.percent}% "
                                   f"— possible dead cell / gauge fault", ts=s.ts)
            if s.plugged != prev.plugged:
                self._log("info", "AC adapter " + ("connected" if s.plugged else "removed"),
                          ts=s.ts)
        if s.charging and s.percent < CHARGE_STALL_PCT:
            if self.charge_stall_since == 0:
                self.charge_stall_since = s.ts
                self._stall_base = s.percent
            elif s.ts - self.charge_stall_since > 300 and s.percent <= getattr(self, "_stall_base", 0):
                self._log("fault", "Charging for 5+ min with no % gain — charge circuit fault?",
                          ts=s.ts)
                self.charge_stall_since = s.ts
                self._stall_base = s.percent
        else:
            self.charge_stall_since = 0
        if s.rate_mw <= -SPIKE_W * 1000 and (not prev or prev.rate_mw > -SPIKE_W * 1000):
            self._log("warn", f"High discharge rate {-s.rate_mw/1000:.0f} W — heavy load",
                      ts=s.ts)

    def _refresh_stats(self, r: LiveReading, s: Sample):
        pct_txt = f"{s.percent}%" if s.percent >= 0 else "–%"
        col = GREEN if s.percent > 40 else (ORANGE if s.percent > 15 else RED)
        self.pct_lbl.configure(text=pct_txt, text_color=col if not r.plugged else GREEN)
        state = ("Charging ⚡" if r.charging else
                 "Discharging" if r.discharging else
                 "On AC (idle)" if r.plugged else "On battery")
        self.state_lbl.configure(text=state)
        if r.rate_mw or self._voltages:
            w = r.rate_mw / 1000
            volts = self._voltages or ([r.voltage_mv] if r.voltage_mv else [])
            vtxt = "  ·  " + " / ".join(f"{v/1000:.1f} V" for v in volts) if volts else ""
            self.rate_lbl.configure(text=f"{w:+.1f} W{vtxt}")
        if not r.plugged and s.rate_mw < 0 and s.remaining_mwh:
            eta = s.remaining_mwh / -s.rate_mw * 3600
            self.eta_lbl.configure(text=f"~{fmt_dur(eta)} remaining")
        elif r.est_secs > 0:
            self.eta_lbl.configure(text=f"~{fmt_dur(r.est_secs)} remaining")
        else:
            self.eta_lbl.configure(text="")
        if s.pack_pcts:
            self.pack_lbl.configure(text="  ·  ".join(
                f"B{i+1} {p}%" for i, p in enumerate(s.pack_pcts) if p >= 0))
        else:
            self.pack_lbl.configure(text="")
        # labels with no text leave dead space - only pack them when populated
        if self.eta_lbl.cget("text"):
            self.eta_lbl.pack(before=self._side_sep, pady=(0, 2))
        else:
            self.eta_lbl.pack_forget()
        if self.pack_lbl.cget("text"):
            self.pack_lbl.pack(before=self._side_sep)
        else:
            self.pack_lbl.pack_forget()
        if s.remaining_mwh:
            self.cap_rem.configure(text=f"{s.remaining_mwh:,} mWh")
        fcc = self.static.full_charge_mwh or r.full_charge_mwh
        if fcc:
            self.cap_fcc.configure(text=f"{fcc:,} mWh")

    def _refresh_graph(self):
        samples = self._view_samples
        if not samples:
            self.canvas.draw_idle()
            return
        step = max(1, len(samples) // GRAPH_MAX_POINTS)
        ss = samples[::step]
        t0 = ss[0].ts
        x = [(s.ts - t0) / 60 for s in ss]
        # dual-battery machines: the left axis swaps the aggregate % line
        # for one line per pack (B1 green / B2 purple) with a legend
        if any(s.pack_pcts for s in ss):
            self.line_pct.set_data([], [])
            for j, line in enumerate((self.line_b1, self.line_b2)):
                line.set_data(x, [s.pack_pcts[j] if len(s.pack_pcts) > j
                                  and s.pack_pcts[j] >= 0 else None
                                  for s in ss])
            self.legend_batt.set_visible(True)
        else:
            self.line_pct.set_data(x, [s.percent for s in ss])
            self.line_b1.set_data([], [])
            self.line_b2.set_data([], [])
            self.legend_batt.set_visible(False)
        # split power by direction (blue discharge / orange charge). Each
        # sample inherits the previous sign when the rate reads 0, and the
        # boundary sample is shared between both series so the line stays
        # continuous across a flip - flips get a dot instead of a gap
        n = len(ss)
        eff, sgn = [], -1
        for s in ss:
            if s.rate_mw > 0:
                sgn = 1
            elif s.rate_mw < 0:
                sgn = -1
            eff.append(sgn)
        w = [abs(s.rate_mw) / 1000 for s in ss]
        dis = [w[i] if eff[i] < 0 else None for i in range(n)]
        chg = [w[i] if eff[i] > 0 else None for i in range(n)]
        flips = [i for i in range(1, n) if eff[i] != eff[i - 1]]
        for i in flips:
            dis[i], chg[i - 1] = w[i], w[i - 1]
        self.line_rate.set_data(x, dis)
        self.line_chg.set_data(x, chg)
        self.trans_scatter.set_offsets(
            [(x[i], w[i]) for i in flips] if flips else [[0, -10]])
        drops_x, drops_y = [], []  # mark samples right after a big drop
        for i in range(1, len(ss)):
            if (ss[i - 1].percent - ss[i].percent >= DROP_FAULT_PCT
                    and ss[i].percent > LOW_BATT_PCT):
                drops_x.append((ss[i].ts - t0) / 60)
                drops_y.append(ss[i].percent)
        self.anom_scatter.set_offsets(list(zip(drops_x, drops_y)) if drops_x else [[0, -10]])
        xmax = max(x[-1], 5)
        self.ax.set_xlim(0, xmax)
        self.ax2.set_xlim(0, xmax)
        rmax = max((abs(s.rate_mw) / 1000 for s in ss), default=30)
        self.ax2.set_ylim(0, max(rmax * 1.3, 20))
        self.ax.set_xlabel("minutes", color=TEXT_DIM, fontsize=8)
        self.canvas.draw_idle()

    # ---------------- actions

    def _toggle_test(self):
        if self.rec.recording:
            self.rec.stop()
            self.rec_lbl.configure(text="● IDLE", text_color=TEXT_DIM)
            self.test_btn.configure(text="▶  START DRAIN TEST", fg_color=GREEN_DIM)
            self.cancel_btn.configure(state="disabled")
            self._summarize()
        else:
            resume = bool(self._loaded_csv) and messagebox.askyesno(
                "Continue test?", parent=self,
                message=f"Continue from loaded log {os.path.basename(self._loaded_csv)}?\n\n"
                        "Yes = new samples are appended onto the loaded data (a new "
                        "combined CSV is written; the old log is untouched).\n"
                        "No = start a fresh test.")
            self.rec.start(carry=resume)
            self._loaded_csv = ""
            self._view_samples = self.rec.samples
            self._auto_reported = False
            self.ax.set_title("Drain test — live", color=TEXT_DIM,
                              fontsize=10, loc="left")
            self.rec_lbl.configure(text="● REC", text_color=RED)
            self.test_btn.configure(text="■  STOP TEST", fg_color="#5d1a1a",
                                    hover_color="#7a2222")
            self.cancel_btn.configure(state="normal")
            self.log_box.configure(state="normal")
            self.log_box._textbox.delete("1.0", "end")
            self.log_box.configure(state="disabled")
            self._log("ok", f"Drain test {'resumed onto loaded log' if resume else 'started'}"
                            f" → {os.path.basename(self.rec.csv_path)}")
            if self.last_sample and self.last_sample.plugged:
                self._log("warn", "AC is connected — unplug to begin discharging")

    def _cancel_test(self):
        """Abort the test: stop recording and discard the CSV + samples."""
        if not self.rec.recording:
            return
        csv_path = self.rec.csv_path
        self.rec.stop()
        self.rec.samples.clear()
        self._view_samples = self.live_samples
        self.ax.set_title("Charge / discharge", color=TEXT_DIM, fontsize=10, loc="left")
        self.rec_lbl.configure(text="● IDLE", text_color=TEXT_DIM)
        self.test_btn.configure(text="▶  START DRAIN TEST", fg_color=GREEN_DIM)
        self.cancel_btn.configure(state="disabled")
        try:
            os.remove(csv_path)
            self._log("info", f"Test cancelled — discarded {os.path.basename(csv_path)}")
        except OSError:
            self._log("warn", f"Test cancelled — could not delete {csv_path}")

    # -- "drain to empty": disable Windows low/critical battery actions so the
    #    pack rides down to the hardware cutoff instead of hibernating ~7%.

    _PWR_SUB = "e73a048d-bf27-4f12-9731-8b2076e8891f"   # SUB_BATTERY
    _PWR_ITEMS = {
        "8183ba9a-e910-48da-8769-14ae6dc1170a": 5,   # BATLEVELLOW  -> 5%
        "d8742dcb-3e6a-4b3c-b3fe-374623cdcf06": 0,   # BATACTIONLOW -> do nothing
        "9a66d8d7-4ff7-4ef9-b5a2-5a326ca2a469": 3,   # BATLEVELCRIT -> 3%
        "637ea02f-bbcb-4015-8e2c-a1c7b9c0b546": 0,   # BATACTIONCRIT-> do nothing
    }

    # -- "keep awake": DC display-off / sleep / hibernate -> never, so a long
    #    test is never napped off. subgroup -> {setting: DC index}
    _PWR_AWAKE = {
        "238c9fa8-0aad-41ed-83f4-97be242c8f20": {   # SUB_SLEEP
            "29f6c1db-86da-48c5-9fdb-f2b67b1f44da": 0,   # STANDBYIDLE -> never
            "9d7815a6-7ee4-497e-8888-515a05f02364": 0,   # HIBERNATEIDLE-> never
        },
        "7516b95f-f776-4464-8c53-06167f40cc99": {   # SUB_VIDEO
            "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e": 0,   # VIDEOIDLE -> never
        },
    }
    _PWR_NAMES = {
        "29f6c1db-86da-48c5-9fdb-f2b67b1f44da": "sleep",
        "9d7815a6-7ee4-497e-8888-515a05f02364": "hibernate",
        "3c0bc021-c8a8-4e07-a973-6b14cbcb2b7e": "display off",
    }

    def _powercfg(self, *args):
        """(ok, combined output)"""
        try:
            p = subprocess.run(
                ["powercfg", *args], capture_output=True, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return p.returncode == 0, (p.stdout + p.stderr).strip()
        except Exception as e:
            return False, str(e)

    def _query_dc_settings(self, sub: str) -> dict:
        """Current DC indexes for one power subgroup, keyed by GUID."""
        try:
            out = subprocess.run(
                ["powercfg", "/query", "SCHEME_CURRENT", sub],
                capture_output=True, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        except Exception:
            return {}
        vals, cur = {}, None
        for line in out.splitlines():
            m = re.search(r"Power Setting GUID:\s*([0-9a-f-]{36})", line, re.I)
            if m:
                cur = m.group(1).lower()
            m = re.search(r"Current DC Power Setting Index:\s*0x([0-9a-f]+)", line, re.I)
            if m and cur:
                vals[cur] = int(m.group(1), 16)
        return vals

    def _set_dc_plan(self, plan: dict):
        """Write DC indexes {subgroup: {guid: index}} and re-apply the
        scheme. Returns (ok, first_error_text)."""
        err, ok = "", True
        for sub, items in plan.items():
            for guid, val in items.items():
                good, out = self._powercfg("/setdcvalueindex", "SCHEME_CURRENT",
                                           sub, guid, str(val))
                if not good:
                    ok = False
                    err = err or (out.splitlines() or ["?"])[0]
        good, out = self._powercfg("/setactive", "SCHEME_CURRENT")
        if not good:
            ok = False
            err = err or (out.splitlines() or ["?"])[0]
        return ok, err

    def _toggle_drain(self):
        if self._drain_unlocked:
            ok, err = self._set_dc_plan({self._PWR_SUB: self._saved_power})
            self._drain_unlocked = False
            self.drain_btn.configure(text="🔋  DRAIN TO EMPTY: OFF", text_color=ORANGE)
            self._log("ok" if ok else "warn",
                      "Windows battery actions restored" if ok else
                      f"Restore failed ({err}) — check power settings manually")
            return

        self._saved_power = self._query_dc_settings(self._PWR_SUB)
        plan = {g: v for g, v in self._PWR_ITEMS.items()
                if g in self._saved_power}
        if not plan:
            self._log("fault", "No battery power settings found on this system")
            return
        ok, err = self._set_dc_plan({self._PWR_SUB: plan})
        if ok:
            self._drain_unlocked = True
            self.drain_btn.configure(text="🔋  DRAIN TO EMPTY: ON", text_color=GREEN)
            self._log("ok", "Low/critical battery actions disabled — will drain "
                            "to hardware cutoff (~0-3%). Re-enable after testing.")
        else:
            self._log("fault", f"Could not change power settings: {err} "
                               "(try running VoltCheck as Administrator)")

    def _toggle_awake(self):
        """KEEP AWAKE: stop Windows blanking the screen / sleeping /
        hibernating on battery so a long test is never napped off."""
        if self._awake_unlocked:
            ok, err = self._set_dc_plan(self._saved_awake)
            self._awake_unlocked = False
            self.awake_btn.configure(text="💤  KEEP AWAKE: OFF", text_color=ORANGE)
            self._log("ok" if ok else "warn",
                      "Sleep/display settings restored" if ok else
                      f"Restore failed ({err}) — check power settings manually")
            return

        # save current values, then write only the settings this system
        # actually has - Modern Standby machines may not expose hibernate
        # or sleep-idle at all
        self._saved_awake = {sub: self._query_dc_settings(sub)
                             for sub in self._PWR_AWAKE}
        plan, skipped = {}, []
        for sub, items in self._PWR_AWAKE.items():
            have = self._saved_awake.get(sub, {})
            write = {g: v for g, v in items.items() if g in have}
            if write:
                plan[sub] = write
            skipped += [self._PWR_NAMES.get(g, g) for g in items if g not in have]
        if not plan:
            self._log("fault", "No sleep/display power settings found on this system")
            return
        ok, err = self._set_dc_plan(plan)
        if ok:
            self._awake_unlocked = True
            self.awake_btn.configure(text="💤  KEEP AWAKE: ON", text_color=GREEN)
            msg = ("Screen-off, sleep and hibernate disabled on battery "
                   "— stays awake for the test. Restores on toggle-off/exit.")
            if skipped:
                msg += " (not present, skipped: " + ", ".join(skipped) + ")"
            self._log("ok", msg)
        else:
            self._log("fault", f"Could not change power settings: {err} "
                               "(try running VoltCheck as Administrator)")

    # -- open a saved log -------------------------------------------------

    def _open_log(self):
        if self.rec.recording:
            self._log("warn", "Stop the current test before opening a log")
            return
        path = filedialog.askopenfilename(
            parent=self, initialdir=LOG_DIR, title="Open drain log",
            filetypes=[("VoltCheck drain logs", "*.csv"), ("All files", "*.*")])
        if path:
            self._load_log(path)

    def _load_log(self, path: str):
        """Load a drain CSV for review — e.g. the partial log left behind when
        the machine died mid-test. Replays analysis so drops/stalls are
        refound, shows it on the graph, and enables report generation."""
        try:
            with open(path, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            samples = [Sample(
                ts=float(r["timestamp"]), percent=int(r["percent"]),
                remaining_mwh=int(r["remaining_mwh"] or 0),
                rate_mw=int(r["rate_mw"] or 0),
                voltage_mv=int(r["voltage_mv"] or 0),
                plugged=r["plugged"] == "1",
                charging=r["charging"] == "1",
                pack_pcts=tuple(int(v) for v in (r.get("pack_pcts") or "")
                                .split("|") if v.strip("-").isdigit()))
                for r in rows]
        except Exception as e:
            self._log("fault", f"Could not read {os.path.basename(path)}: {e}")
            return
        if not samples:
            self._log("warn", f"{os.path.basename(path)} has no samples")
            return

        self.rec.samples = samples          # replace wholesale (not recording)
        self.rec.events.clear()
        self._loaded_csv = path
        self._view_samples = self.rec.samples
        self.ax.set_title(f"Saved log — {os.path.basename(path)}",
                          color=TEXT_DIM, fontsize=10, loc="left")

        saved_last = self.last_sample       # replay without corrupting live state
        self.last_sample = None
        self.charge_stall_since = 0
        for s in samples:
            self._analyze(s)
            self.last_sample = s
        self.last_sample = saved_last
        self.charge_stall_since = 0

        faults = sum(1 for e in self.rec.events if e.level == "fault")
        dur = samples[-1].ts - samples[0].ts
        self._log("fault" if faults else "ok",
                  f"Loaded {os.path.basename(path)}: {len(samples)} samples, "
                  f"{fmt_dur(dur)}, {samples[0].percent}%→{samples[-1].percent}%, "
                  f"{faults} fault(s) — GENERATE REPORT for a full write-up, "
                  f"or START to continue the test")
        self._refresh_graph()

    def _toggle_sim(self):
        if self.sim.active:
            self.sim.stop()
            self.sim_btn.configure(text="👤  USER SIM: OFF", text_color=TEAL)
            self._log("info", "User simulation stopped")
        else:
            self.sim.start()
            self.sim_btn.configure(text="👤  USER SIM: ON", text_color=GREEN)
            self._log("ok", "User simulation running — wandering CPU load "
                           "(~25-50%, bursts & pauses)")

    # -- YouTube video load test ------------------------------------------

    def _load_cfg(self) -> str:
        try:
            for line in open(CFG_PATH, encoding="utf-8"):
                if line.startswith("yt_url="):
                    return line.split("=", 1)[1].strip()
        except OSError:
            pass
        return ""

    def _save_cfg(self, url: str):
        try:
            with open(CFG_PATH, "w", encoding="utf-8") as f:
                f.write(f"yt_url={url}\n")
        except OSError:
            pass

    def _yt_url_prompt(self):
        d = ctk.CTkInputDialog(text="YouTube URL for the video test\n"
                                  "(a long stream works best - it never ends):",
                               title="Video test URL")
        url = d.get_input()
        if url and url.strip():
            self._yt_url = url.strip()
            self._save_cfg(self._yt_url)
            self._log("ok", f"Video test URL saved: {self._yt_url}")

    def _yt_test(self):
        if not self._yt_url:
            self._yt_url_prompt()
            if not self._yt_url:
                self._yt_url = YT_DEFAULT
        url = self._yt_url
        # Edge flag forces autoplay-with-audio; falls back to default browser
        edge = next((p for p in (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe")
            if os.path.exists(p)), None)
        try:
            if edge:
                subprocess.Popen(
                    [edge, "--autoplay-policy=no-user-gesture-required",
                     "--start-maximized", url])
            else:
                webbrowser.open(url)
            self._log("ok", "Video test launched — leave it playing for the drain run")
        except Exception as e:
            self._log("fault", f"Could not open browser: {e}")

    def _on_close(self):
        self.sim.stop()
        if self._drain_unlocked:
            self._toggle_drain()          # restore power settings on exit
        if self._awake_unlocked:
            self._toggle_awake()          # restore sleep/display on exit
        self.destroy()

    def _summarize(self):
        ss = self.rec.samples
        if len(ss) < 2:
            self._log("info", "Test stopped — too few samples")
            return
        dur = ss[-1].ts - ss[0].ts
        dis = [s for s in ss if not s.plugged and s.rate_mw < 0]
        avg_w = sum(-s.rate_mw for s in dis) / len(dis) / 1000 if dis else 0
        drop = ss[0].percent - ss[-1].percent
        faults = sum(1 for e in self.rec.events if e.level == "fault")
        lvl = "fault" if faults else "ok"
        self._log(lvl, f"Test done: {fmt_dur(dur)}, {ss[0].percent}%→{ss[-1].percent}% "
                       f"({drop}%), avg {avg_w:.1f} W, {len(ss)} samples, "
                       f"{faults} fault(s). CSV: {os.path.basename(self.rec.csv_path)}")

    def _gen_report(self, open_browser: bool = True):
        if self._report_busy:
            return
        if not self.rec.samples:
            self._log("warn", "No samples yet — start a test first")
            return
        self._report_busy = True

        def work():
            try:
                path = generate_report(self.rec, self.static, self.demo)
                self._ui_queue.put(lambda: self._log("ok", f"Report saved: {path}"))
                if open_browser:
                    self._ui_queue.put(lambda: webbrowser.open(
                        f"file:///{path.replace(os.sep, '/')}"))
            except Exception as e:
                self._ui_queue.put(lambda e=e: self._log("fault", f"Report failed: {e}"))
            finally:
                self._ui_queue.put(lambda: setattr(self, "_report_busy", False))

        threading.Thread(target=work, daemon=True).start()

    def _windows_report(self):
        def work():
            path = os.path.join(REPORT_DIR,
                                f"windows_battery_{datetime.now():%Y%m%d_%H%M%S}.html")
            os.makedirs(REPORT_DIR, exist_ok=True)
            subprocess.run(["powercfg", "/batteryreport", "/output", path],
                           capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._ui_queue.put(lambda: self._log("ok", f"Windows report: {path}"))
            self._ui_queue.put(lambda: webbrowser.open(
                f"file:///{path.replace(os.sep, '/')}"))
        threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- entry

def main():
    demo = "--demo" in sys.argv
    app = App(demo=demo)
    app.mainloop()


if __name__ == "__main__":
    main()
