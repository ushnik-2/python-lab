#!/usr/bin/env python3
"""
WiFi Radar - a radar-style view of nearby Wi-Fi networks.

* Distance from the centre = signal strength (stronger = closer).
* Angle is arbitrary (Wi-Fi scans give strength, not direction); it is derived
  from a hash of the BSSID so each network stays in the same place.
* Red blips = open (unsecured) networks.

Scanners:  Windows -> netsh      Linux -> nmcli
Use --demo (or the "Demo mode" checkbox) to run with fake data.

Only uses the standard library (tkinter).
"""

import argparse
import hashlib
import math
import platform
import random
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass

import tkinter as tk
from tkinter import ttk

# ----------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------


@dataclass
class Network:
    ssid: str
    bssid: str
    signal: int      # percent 0-100
    channel: int
    band: str        # "2.4 GHz" / "5 GHz" / "6 GHz"
    security: str

    @property
    def dbm(self) -> int:
        # Common approximation used by Windows: dBm = pct/2 - 100
        return int(self.signal / 2 - 100)

    @property
    def is_open(self) -> bool:
        return self.security.lower() in ("open", "none", "--", "")


def band_from_channel(ch: int) -> str:
    return "2.4 GHz" if 1 <= ch <= 14 else "5 GHz"


def band_from_freq(mhz: int) -> str:
    if mhz < 3000:
        return "2.4 GHz"
    if mhz < 5925:
        return "5 GHz"
    return "6 GHz"


# ----------------------------------------------------------------------------
# Scanners
# ----------------------------------------------------------------------------


def scan_windows() -> list[Network]:
    out = subprocess.run(
        ["netsh", "wlan", "show", "networks", "mode=bssid"],
        capture_output=True, text=True, timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout

    nets: list[Network] = []
    ssid, auth = "", "Open"
    cur = None  # dict for the BSSID being parsed

    def flush():
        nonlocal cur
        if cur and cur.get("bssid"):
            ch = cur.get("channel", 0)
            nets.append(Network(
                ssid=ssid or "<hidden>",
                bssid=cur["bssid"],
                signal=cur.get("signal", 0),
                channel=ch,
                band=cur.get("band") or band_from_channel(ch),
                security=auth,
            ))
        cur = None

    for raw in out.splitlines():
        line = raw.strip()
        if not line or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key, val = key.strip(), val.strip()

        if re.match(r"^SSID \d+$", key):
            flush()
            ssid, auth = val, "Open"
        elif key.lower().startswith("authentication"):
            auth = val.replace("-Personal", "-Personal")
        elif re.match(r"^BSSID \d+$", key):
            flush()
            cur = {"bssid": val}
        elif cur is not None:
            k = key.lower()
            if k == "signal":
                cur["signal"] = int(val.rstrip("%") or 0)
            elif k == "channel":
                cur["channel"] = int(val or 0)
            elif k == "band":
                cur["band"] = val if "GHz" in val else val + " GHz"
    flush()
    return nets


def scan_linux() -> list[Network]:
    out = subprocess.run(
        ["nmcli", "-t", "-f", "SSID,BSSID,CHAN,FREQ,SIGNAL,SECURITY",
         "dev", "wifi", "list", "--rescan", "yes"],
        capture_output=True, text=True, timeout=20,
    ).stdout

    nets: list[Network] = []
    for line in out.splitlines():
        parts = re.split(r"(?<!\\):", line)
        if len(parts) < 6:
            continue
        ssid, bssid, chan, freq, sig, sec = parts[:6]
        bssid = bssid.replace("\\:", ":")
        try:
            freq_mhz = int(re.sub(r"\D", "", freq) or 0)
            nets.append(Network(
                ssid=ssid.replace("\\:", ":") or "<hidden>",
                bssid=bssid,
                signal=int(sig or 0),
                channel=int(chan or 0),
                band=band_from_freq(freq_mhz),
                security=sec or "Open",
            ))
        except ValueError:
            continue
    return nets


_DEMO = [
    ("Techno Pop 9", 99, 11, "2.4 GHz", "WPA2-Personal"),
    ("Galaxy F133E6D", 94, 6, "2.4 GHz", "WPA2-Personal"),
    ("Galaxy A114843", 87, 1, "2.4 GHz", "WPA2-Personal"),
    ("CoffeeShop_Free", 62, 6, "2.4 GHz", "Open"),
    ("HomeNet_5G", 55, 36, "5 GHz", "WPA3-Personal"),
    ("Neighbour-2G", 41, 11, "2.4 GHz", "WPA2-Personal"),
    ("Office_AP", 33, 149, "5 GHz", "WPA2-Enterprise"),
    ("<hidden>", 24, 3, "2.4 GHz", "WPA2-Personal"),
]


def scan_demo() -> list[Network]:
    nets = []
    for ssid, sig, ch, band, sec in _DEMO:
        s = max(5, min(100, sig + random.randint(-4, 4)))
        bssid = hashlib.md5(ssid.encode()).hexdigest()[:12]
        bssid = ":".join(bssid[i:i + 2] for i in range(0, 12, 2))
        nets.append(Network(ssid, bssid, s, ch, band, sec))
    return nets


def pick_scanner():
    system = platform.system()
    if system == "Windows" and shutil.which("netsh"):
        return "netsh", scan_windows
    if system == "Linux" and shutil.which("nmcli"):
        return "nmcli", scan_linux
    return None, None


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------

BG = "#020a05"
GREEN = (0, 255, 120)
DIM = (0, 70, 35)
RED = "#ff4040"
FONT = ("Consolas", 9)


def blend(c1, c2, t):
    t = max(0.0, min(1.0, t))
    return "#%02x%02x%02x" % tuple(int(a + (b - a) * t) for a, b in zip(c1, c2))


class WifiRadar(tk.Tk):
    def __init__(self, demo=False, interval=4.0):
        super().__init__()
        self.title("WiFi Radar")
        self.configure(bg=BG)
        self.geometry("1100x720")
        self.minsize(800, 520)

        self.scanner_name, self.scanner = pick_scanner()
        self.networks: list[Network] = []
        self.selected: str | None = None  # bssid
        self.paused = False
        self.scanning = False
        self.last_scan = 0.0
        self.sweep = 0.0
        self.error = ""
        self.blip_pos: dict[str, tuple[float, float, float]] = {}

        self.demo_var = tk.BooleanVar(value=demo or self.scanner is None)
        self.interval_var = tk.DoubleVar(value=interval)
        self.band_var = tk.StringVar(value="All")

        self._build_ui()
        self.after(30, self._tick)

    # ---- UI ---------------------------------------------------------------
    def _build_ui(self):
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Treeview", background=BG, fieldbackground=BG,
                        foreground="#7dffb0", rowheight=22, font=FONT,
                        borderwidth=0)
        style.configure("Treeview.Heading", background="#06301a",
                        foreground="#7dffb0", font=FONT)
        style.map("Treeview", background=[("selected", "#0b5a30")])

        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=8, pady=8)

        def btn(text, cmd):
            return tk.Button(bar, text=text, command=cmd, bg="#06301a",
                             fg="#7dffb0", activebackground="#0b5a30",
                             activeforeground="#ffffff", relief="solid",
                             bd=1, font=FONT, padx=10)

        self.pause_btn = btn("Pause", self.toggle_pause)
        self.pause_btn.pack(side="left", padx=(0, 6))
        btn("Scan now", self.scan_now).pack(side="left", padx=(0, 10))

        tk.Checkbutton(bar, text="Demo mode", variable=self.demo_var,
                       command=self.scan_now, bg=BG, fg="#7dffb0",
                       selectcolor=BG, activebackground=BG,
                       activeforeground="#7dffb0", font=FONT
                       ).pack(side="left", padx=4)

        tk.Label(bar, text="Every", bg=BG, fg="#7dffb0", font=FONT).pack(side="left")
        tk.Spinbox(bar, from_=1, to=60, increment=0.5, width=5,
                   textvariable=self.interval_var, font=FONT, bg="#06301a",
                   fg="#7dffb0", buttonbackground="#06301a"
                   ).pack(side="left", padx=2)
        tk.Label(bar, text="s", bg=BG, fg="#7dffb0", font=FONT).pack(side="left")

        tk.Label(bar, text="Band", bg=BG, fg="#7dffb0", font=FONT
                 ).pack(side="left", padx=(12, 2))
        cb = ttk.Combobox(bar, textvariable=self.band_var, width=8,
                          values=["All", "2.4 GHz", "5 GHz", "6 GHz"],
                          state="readonly", font=FONT)
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self._refresh_table())

        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=8)

        self.canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Button-1>", self._on_canvas_click)

        side = tk.Frame(body, bg=BG, width=420)
        side.pack(side="right", fill="y", padx=(8, 0))
        side.pack_propagate(False)

        cols = ("ssid", "signal", "ch", "band", "security")
        self.tree = ttk.Treeview(side, columns=cols, show="headings",
                                 selectmode="browse")
        for c, w, t in (("ssid", 150, "SSID"), ("signal", 55, "Signal"),
                        ("ch", 35, "Ch"), ("band", 65, "Band"),
                        ("security", 110, "Security")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w" if c == "ssid" else "center")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self._on_row_select)

        self.details = tk.Label(side, text="Click a blip or a row for details.",
                                bg="#041a0c", fg="#7dffb0", font=FONT,
                                justify="left", anchor="nw", height=9,
                                padx=8, pady=8)
        self.details.pack(fill="x", pady=(8, 0))

        self.status = tk.Label(self, text="", bg=BG, fg="#2fbf6a", font=FONT,
                               anchor="w")
        self.status.pack(fill="x", padx=8, pady=(4, 6))

    # ---- scanning ---------------------------------------------------------
    def toggle_pause(self):
        self.paused = not self.paused
        self.pause_btn.config(text="Resume" if self.paused else "Pause")

    def scan_now(self):
        self.last_scan = 0.0  # force on next tick
        if self.paused:
            self._start_scan()

    def _start_scan(self):
        if self.scanning:
            return
        self.scanning = True
        self.last_scan = time.time()
        use_demo = self.demo_var.get() or self.scanner is None
        fn = scan_demo if use_demo else self.scanner
        threading.Thread(target=self._scan_worker, args=(fn,), daemon=True).start()

    def _scan_worker(self, fn):
        try:
            nets = fn()
            err = ""
        except Exception as exc:  # noqa: BLE001
            nets, err = [], f"scan failed: {exc}"
        self.after(0, self._scan_done, nets, err)

    def _scan_done(self, nets, err):
        self.scanning = False
        self.error = err
        if not err:
            # keep the strongest entry per BSSID
            best: dict[str, Network] = {}
            for n in nets:
                if n.bssid not in best or n.signal > best[n.bssid].signal:
                    best[n.bssid] = n
            self.networks = sorted(best.values(), key=lambda n: -n.signal)
        self._refresh_table()

    # ---- helpers ----------------------------------------------------------
    def _visible(self):
        band = self.band_var.get()
        return [n for n in self.networks if band == "All" or n.band == band]

    def _refresh_table(self):
        self.tree.delete(*self.tree.get_children())
        for n in self._visible():
            self.tree.insert("", "end", iid=n.bssid, values=(
                n.ssid, f"{n.signal}%", n.channel, n.band, n.security))
        if self.selected and self.tree.exists(self.selected):
            self.tree.selection_set(self.selected)

    def _show_details(self, bssid):
        self.selected = bssid
        n = next((x for x in self.networks if x.bssid == bssid), None)
        if not n:
            return
        self.details.config(text=(
            f"SSID      : {n.ssid}\n"
            f"BSSID     : {n.bssid}\n"
            f"Signal    : {n.signal}%  (~{n.dbm} dBm)\n"
            f"Channel   : {n.channel}\n"
            f"Band      : {n.band}\n"
            f"Security  : {n.security}"
            + ("\n\n!! OPEN NETWORK - traffic is not encrypted" if n.is_open else "")
        ))

    def _on_row_select(self, _e):
        sel = self.tree.selection()
        if sel:
            self._show_details(sel[0])

    def _on_canvas_click(self, e):
        best, best_d = None, 16
        for bssid, (x, y, _a) in self.blip_pos.items():
            d = math.hypot(x - e.x, y - e.y)
            if d < best_d:
                best, best_d = bssid, d
        if best:
            self._show_details(best)
            if self.tree.exists(best):
                self.tree.selection_set(best)
                self.tree.see(best)

    # ---- drawing ----------------------------------------------------------
    @staticmethod
    def _angle_for(bssid):
        return int(hashlib.md5(bssid.encode()).hexdigest()[:8], 16) % 360

    def _tick(self):
        now = time.time()
        if (not self.paused and not self.scanning
                and now - self.last_scan >= max(0.5, self._interval())):
            self._start_scan()
        self.sweep = (self.sweep + 2.0) % 360
        self._draw()
        self.after(33, self._tick)

    def _interval(self):
        try:
            return float(self.interval_var.get())
        except (tk.TclError, ValueError):
            return 4.0

    def _draw(self):
        c = self.canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if w < 50 or h < 50:
            return
        cx, cy = w / 2, h / 2
        R = min(w, h) / 2 - 20

        # rings + labels (signal % <-> approx dBm)
        for i in range(1, 6):
            r = R * i / 5
            c.create_oval(cx - r, cy - r, cx + r, cy + r,
                          outline=blend(DIM, GREEN, 0.35), width=1)
        for pct in (20, 40, 60, 80):
            r = R * (100 - pct) / 100
            dbm = int(pct / 2 - 100)
            c.create_text(cx + 4, cy - r + 8, text=f"{pct}% {dbm}dBm",
                          fill="#1d7a45", font=("Consolas", 7), anchor="w")
        c.create_line(cx - R, cy, cx + R, cy, fill=blend(DIM, GREEN, 0.25))
        c.create_line(cx, cy - R, cx, cy + R, fill=blend(DIM, GREEN, 0.25))
        for a in (45, 135):
            dx, dy = R * math.cos(math.radians(a)), R * math.sin(math.radians(a))
            c.create_line(cx - dx, cy - dy, cx + dx, cy + dy,
                          fill=blend(DIM, GREEN, 0.15))

        # sweep trail
        steps = 45
        for i in range(steps):
            a = math.radians(self.sweep - i * 1.2)
            t = (1 - i / steps) ** 2
            c.create_line(cx, cy, cx + R * math.cos(a), cy + R * math.sin(a),
                          fill=blend((2, 10, 5), GREEN, t * 0.85))

        # blips
        self.blip_pos.clear()
        for n in self._visible():
            ang = self._angle_for(n.bssid)
            r = R * (100 - n.signal) / 100
            r = max(r, 10)
            x = cx + r * math.cos(math.radians(ang))
            y = cy + r * math.sin(math.radians(ang))
            self.blip_pos[n.bssid] = (x, y, ang)

            since = (self.sweep - ang) % 360
            glow = max(0.35, 1 - since / 360)
            base = (255, 64, 64) if n.is_open else GREEN
            col = blend((10, 30, 15), base, glow)
            size = 6 + n.signal / 100 * 4
            selected = n.bssid == self.selected
            c.create_oval(x - size, y - size, x + size, y + size, fill=col,
                          outline="#ffffff" if selected else "")
            if glow > 0.6 or selected:
                c.create_text(x + size + 4, y, text=n.ssid, anchor="w",
                              fill=blend((20, 80, 45), (180, 255, 210), glow),
                              font=("Consolas", 8))

        # you
        c.create_oval(cx - 4, cy - 4, cx + 4, cy + 4, fill="#ffffff", outline="")
        c.create_text(cx - 8, cy + 12, text="YOU", fill="#7dffb0",
                      font=("Consolas", 7), anchor="e")

        # status
        src = "demo" if (self.demo_var.get() or self.scanner is None) else self.scanner_name
        msg = f"Scanner {src}: {len(self.networks)} found  |  shown: {len(self._visible())}"
        if self.scanning:
            msg += "  |  scanning..."
        if self.error:
            msg += f"  |  {self.error}"
        if self.scanner is None and not self.demo_var.get():
            msg += "  |  no supported scanner (need netsh or nmcli)"
        self.status.config(
            text=msg + "   |   Distance = signal strength. Angle is arbitrary. Red = open network.")


# ----------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser(description="WiFi Radar")
    ap.add_argument("--demo", action="store_true", help="start with fake data")
    ap.add_argument("--interval", type=float, default=4.0,
                    help="seconds between scans (default 4)")
    args = ap.parse_args()
    WifiRadar(demo=args.demo, interval=args.interval).mainloop()


if __name__ == "__main__":
    main()
