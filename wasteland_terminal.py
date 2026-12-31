"""Retro wasteland terminal. Runs on Windows, Linux and Raspberry Pi.

Run:  python wasteland_terminal.py
GPS needs:  pip install pyserial
Map data (c) OpenStreetMap contributors.

Keys: 1-5 switch tabs, F11 fullscreen, Esc quit
"""
import json
import math
import platform
import queue
import shutil
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from pathlib import Path

BG, FG, DIM = "#041006", "#4dff7c", "#1c6b34"
FONT = ("Courier", 14, "bold")
NOTES = Path.home() / "wasteland_notes.txt"
SETTINGS = Path.home() / "wasteland_settings.json"
MAP_FILE = Path.home() / "wasteland_map.json"
DEFAULTS = {"r": 77, "g": 255, "b": 124, "scanline": True,
            "lat": 35.4676, "lon": -97.5164, "port": "", "baud": 9600}


def load_json(path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


def parse_nmea(line):
    """Return (lat, lon) from a GGA or RMC sentence that has a fix, else None."""
    if not line.startswith("$") or "*" not in line:
        return None
    body, check = line[1:].split("*", 1)
    total = 0
    for ch in body:
        total ^= ord(ch)
    try:
        if total != int(check[:2], 16):
            return None
        f = body.split(",")
        if f[0].endswith("GGA") and f[6] not in ("", "0"):
            i = 2
        elif f[0].endswith("RMC") and f[2] == "A":
            i = 3
        else:
            return None

        def degrees(value, hemi):
            d, m = divmod(float(value), 100)
            return (d + m / 60) * (-1 if hemi in ("S", "W") else 1)

        return degrees(f[i], f[i + 1]), degrees(f[i + 2], f[i + 3])
    except (ValueError, IndexError):
        return None


def download_roads(lat, lon, radius=3000):
    query = (f'[out:json][timeout:60];way["highway"]'
             f'(around:{radius},{lat},{lon});out geom;')
    request = urllib.request.Request(
        "https://overpass-api.de/api/interpreter",
        data=urllib.parse.urlencode({"data": query}).encode(),
        headers={"User-Agent": "scrapline-terminal/0.2"})
    with urllib.request.urlopen(request, timeout=90) as response:
        data = json.load(response)
    roads = [[[p["lat"], p["lon"]] for p in way["geometry"]]
             for way in data["elements"] if "geometry" in way]
    if not roads:
        raise ValueError("no roads found there")
    MAP_FILE.write_text(json.dumps(roads), encoding="utf-8")
    return roads


def cpu_temp():
    """CPU temperature (Pi and most Linux); Windows doesn't expose it this way."""
    try:
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text()
        return f"{int(raw) / 1000:.1f} C"
    except (OSError, ValueError):
        return "NO SENSOR"


class Terminal(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SCRAPLINE TERMINAL")
        self.geometry("800x480")  # size of the official 7" Pi screen
        self.configure(bg=BG)
        self.cfg = {**DEFAULTS, **load_json(SETTINGS, {})}
        self.roads = load_json(MAP_FILE, [])
        self.messages = queue.Queue()
        self.position = None
        self.gps_status = "GPS OFF"
        self.gps_stop = threading.Event()
        self.zoom = 30000.0  # pixels per degree of latitude
        self.started = time.time()
        self.current = None

        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=10, pady=8)
        self.buttons = {}
        for i, name in enumerate(("STATUS", "MAP", "NOTES", "SETTINGS", "ABOUT"), 1):
            button = tk.Button(
                bar, text=f"[{i}] {name}", font=FONT, bg=BG, fg=FG,
                activebackground=DIM, activeforeground=FG, relief="flat",
                command=lambda n=name: self.show(n),
            )
            button.pack(side="left", padx=4)
            self.buttons[name] = button
            self.bind(str(i), lambda e, n=name: self.key_show(e, n))

        tk.Frame(self, bg=FG, height=2).pack(fill="x", padx=10)

        self.screen = tk.Text(
            self, font=FONT, bg=BG, fg=FG, insertbackground=FG,
            relief="flat", highlightthickness=0, padx=16, pady=12, wrap="word",
        )
        self.screen.pack(fill="both", expand=True, padx=10)

        self.map_page = tk.Frame(self, bg=BG)
        tools = tk.Frame(self.map_page, bg=BG)
        tools.pack(fill="x")
        for label, action in (("DOWNLOAD AREA", self.download),
                              ("ZOOM +", lambda: self.set_zoom(1.4)),
                              ("ZOOM -", lambda: self.set_zoom(1 / 1.4))):
            tk.Button(tools, text=label, font=FONT, command=action).pack(side="left", padx=2)
        self.map_info = tk.Label(self.map_page, font=("Courier", 11), anchor="w")
        self.map_info.pack(fill="x")
        self.canvas = tk.Canvas(self.map_page, highlightthickness=0, bg=BG)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self.draw_map())

        self.settings_page = tk.Frame(self, bg=BG)
        self.sliders = {}
        for key, label in (("r", "RED"), ("g", "GREEN"), ("b", "BLUE")):
            slider = tk.Scale(self.settings_page, label=label, from_=0, to=255,
                              orient="horizontal", font=("Courier", 11))
            slider.set(self.cfg[key])
            slider.configure(command=lambda v, k=key: self.set_colour(k, v))
            slider.pack(fill="x", padx=10)
            self.sliders[key] = slider
        self.scan_on = tk.BooleanVar(value=self.cfg["scanline"])
        tk.Checkbutton(self.settings_page, text="SCANLINE", font=FONT,
                       variable=self.scan_on).pack(anchor="w", padx=10)
        form = tk.Frame(self.settings_page)
        form.pack(anchor="w", padx=10, pady=6)
        self.entries = {}
        for row, (key, label) in enumerate((("lat", "HOME LATITUDE"), ("lon", "HOME LONGITUDE"),
                                            ("port", "GPS PORT"), ("baud", "GPS BAUD"))):
            tk.Label(form, text=label, font=FONT).grid(row=row, column=0, sticky="w")
            entry = tk.Entry(form, font=FONT, width=16)
            entry.insert(0, str(self.cfg[key]))
            entry.grid(row=row, column=1)
            self.entries[key] = entry
        tk.Button(self.settings_page, text="SAVE / CONNECT GPS", font=FONT,
                  command=self.apply_settings).pack(anchor="w", padx=10)
        self.note = tk.Label(self.settings_page, font=FONT)
        self.note.pack(anchor="w", padx=10)

        self.scanline = tk.Frame(self, bg=DIM, height=1)

        self.footer = tk.Label(self, font=FONT, bg=BG, fg=DIM, anchor="w")
        self.footer.pack(fill="x", padx=16, pady=6)

        self.bind("<F11>", lambda e: self.attributes(
            "-fullscreen", not self.attributes("-fullscreen")))
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.apply_colour()
        self.show("STATUS")
        self.start_gps()
        self.poll()
        self.tick()
        self.sweep(0)

    def key_show(self, event, name):
        # Don't switch tabs while the user is typing numbers into a note
        typing = isinstance(event.widget, tk.Entry) or (
            event.widget is self.screen and self.current == "NOTES")
        if not typing:
            self.show(name)

    def save_notes(self):
        if self.current == "NOTES":
            NOTES.write_text(self.screen.get("1.0", "end-1c"), encoding="utf-8")

    def status_text(self):
        disk = shutil.disk_usage(Path.home())
        used = disk.used / disk.total
        meter = "#" * int(used * 20)
        up = int(time.time() - self.started)
        return (
            "> UNIT STATUS\n\n"
            f"HOST     : {platform.node()}\n"
            f"SYSTEM   : {platform.system()} {platform.machine()}\n"
            f"CPU TEMP : {cpu_temp()}\n"
            f"STORAGE  : [{meter:<20}] {used:.0%}\n"
            f"SESSION  : {up // 60:02d}:{up % 60:02d}\n"
        )

    def show(self, name):
        self.save_notes()
        self.current = name
        for key, button in self.buttons.items():
            button.configure(bg=self.dim if key == name else BG)
        for page in (self.screen, self.map_page, self.settings_page):
            page.pack_forget()
        page = {"MAP": self.map_page, "SETTINGS": self.settings_page}.get(name, self.screen)
        page.pack(fill="both", expand=True, padx=10, before=self.footer)
        if page is not self.screen:
            self.focus_set()
            self.draw_map()
            return
        self.screen.configure(state="normal")
        self.screen.delete("1.0", "end")
        if name == "STATUS":
            self.screen.insert("end", self.status_text())
        elif name == "NOTES":
            if NOTES.exists():
                self.screen.insert("end", NOTES.read_text(encoding="utf-8"))
            self.screen.focus_set()
            return
        else:
            self.screen.insert("end", "> SCRAPLINE TERMINAL v0.2\n\n"
                                      "Salvaged and rebuilt. Still ticking.\n\n"
                                      "Map data (c) OpenStreetMap contributors")
        self.screen.configure(state="disabled")
        self.focus_set()

    def tick(self):
        self.footer.configure(text=time.strftime("%H:%M:%S   %Y-%m-%d"))
        if self.current == "STATUS":
            self.screen.configure(state="normal")
            self.screen.delete("1.0", "end")
            self.screen.insert("end", self.status_text())
            self.screen.configure(state="disabled")
        self.after(1000, self.tick)

    def sweep(self, y):
        if not self.scan_on.get():
            self.scanline.place_forget()
            self.after(200, self.sweep, y)
            return
        height = max(self.winfo_height(), 1)
        self.scanline.place(x=0, y=y, relwidth=1)
        self.after(30, self.sweep, (y + 4) % height)

    def apply_colour(self):
        r, g, b = (self.cfg[k] for k in "rgb")
        self.fg = f"#{r:02x}{g:02x}{b:02x}"
        self.dim = f"#{r * 2 // 5:02x}{g * 2 // 5:02x}{b * 2 // 5:02x}"

        def paint(widget):
            options = widget.keys()
            colours = {"bg": BG, "fg": self.fg, "activebackground": self.dim,
                       "activeforeground": self.fg, "insertbackground": self.fg,
                       "troughcolor": self.dim, "selectcolor": BG,
                       "highlightbackground": BG}
            widget.configure(**{k: v for k, v in colours.items() if k in options})
            for child in widget.winfo_children():
                paint(child)

        paint(self)
        for child in self.winfo_children():
            if isinstance(child, tk.Frame) and int(child.cget("height")) == 2:
                child.configure(bg=self.fg)
        self.scanline.configure(bg=self.dim)
        self.footer.configure(fg=self.dim)
        for key, button in self.buttons.items():
            button.configure(bg=self.dim if key == self.current else BG)
        self.draw_map()

    def set_colour(self, key, value):
        self.cfg[key] = int(float(value))
        self.apply_colour()

    def apply_settings(self):
        try:
            lat = float(self.entries["lat"].get())
            lon = float(self.entries["lon"].get())
            baud = int(self.entries["baud"].get())
            if not (-85 <= lat <= 85 and -180 <= lon <= 180):
                raise ValueError
        except ValueError:
            self.note.configure(text="CHECK YOUR NUMBERS")
            return
        self.cfg.update(lat=lat, lon=lon, baud=baud, port=self.entries["port"].get().strip())
        self.save_settings()
        self.start_gps()
        self.note.configure(text="SAVED")

    def save_settings(self):
        self.cfg["scanline"] = self.scan_on.get()
        SETTINGS.write_text(json.dumps(self.cfg), encoding="utf-8")

    def start_gps(self):
        self.gps_stop.set()
        self.gps_stop = threading.Event()
        self.position = None
        self.gps_status = "GPS OFF"
        if self.cfg["port"]:
            self.gps_status = "GPS SEARCHING"
            threading.Thread(target=self.read_gps, daemon=True,
                             args=(self.cfg["port"], self.cfg["baud"], self.gps_stop)).start()

    def read_gps(self, port, baud, stop):
        try:
            import serial
            with serial.Serial(port, baud, timeout=1) as link:
                while not stop.is_set():
                    fix = parse_nmea(link.readline().decode("ascii", "ignore").strip())
                    if fix:
                        self.messages.put(("fix", stop, fix))
        except Exception as error:
            self.messages.put(("gps_error", stop, str(error)))

    def download(self):
        lat, lon = self.position or (self.cfg["lat"], self.cfg["lon"])
        self.map_info.configure(text="DOWNLOADING...")

        def work():
            try:
                self.messages.put(("roads", None, download_roads(lat, lon)))
            except Exception as error:
                self.messages.put(("error", None, str(error)))

        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        """Apply results from background threads (only this thread touches Tk)."""
        while not self.messages.empty():
            kind, source, value = self.messages.get()
            if source is not None and source is not self.gps_stop:
                continue  # left over from an old GPS connection
            if kind == "fix":
                self.position, self.gps_status = value, "GPS FIX"
            elif kind == "gps_error":
                self.gps_status = f"GPS ERROR: {value}"
            elif kind == "roads":
                self.roads = value
            self.draw_map()
            if kind == "error":
                self.map_info.configure(text=f"DOWNLOAD FAILED: {value}")
        self.after(500, self.poll)

    def set_zoom(self, factor):
        self.zoom = min(max(self.zoom * factor, 3000), 600000)
        self.draw_map()

    def draw_map(self):
        if self.current != "MAP":
            return
        c = self.canvas
        c.delete("all")
        lat, lon = self.position or (self.cfg["lat"], self.cfg["lon"])
        w, h = c.winfo_width(), c.winfo_height()
        squeeze = math.cos(math.radians(lat))
        for road in self.roads:
            points = []
            for a, o in road:
                points += [w / 2 + (o - lon) * self.zoom * squeeze,
                           h / 2 - (a - lat) * self.zoom]
            if len(points) >= 4:
                c.create_line(points, fill=self.fg)
        c.create_polygon(w / 2, h / 2 - 10, w / 2 + 7, h / 2 + 8, w / 2 - 7, h / 2 + 8,
                         fill=BG, outline=self.fg, width=3)
        hint = "" if self.roads else "  (NO MAP YET: PRESS DOWNLOAD)"
        self.map_info.configure(text=f"{self.gps_status}  {lat:.5f}, {lon:.5f}{hint}")

    def close(self):
        self.gps_stop.set()
        self.save_settings()
        self.save_notes()
        self.destroy()


if __name__ == "__main__":
    Terminal().mainloop()
