"""The window."""
import base64
import ctypes
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime, timedelta
from tkinter import filedialog, messagebox, ttk

from . import __version__, audio, ffmpeg
from .engine import Recorder
from .winshell import Tray, asset, keep_awake

APP = "FFmpeg Recorder"
SETTINGS = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                        "FFmpegRecorder", "settings.json")
NOTHING = "(nothing)"
NEED_FFMPEG = "ffmpeg is needed but was not found."


# ---- small helpers -----------------------------------------------------------
def parse_length(text):
    """'' -> None, '90' -> 90 minutes, '1:30' -> 1 h 30 min, '0:00:30' -> 30 s. In seconds."""
    text = text.strip()
    if not text:
        return None
    if not re.match(r"^\d+(:[0-5]?\d){0,2}$", text):
        raise ValueError("Use minutes (90), h:mm (1:30) or h:mm:ss (0:00:30).")
    parts = [int(p) for p in text.split(":")]
    if len(parts) == 1:
        seconds = parts[0] * 60
    else:
        parts += [0] * (3 - len(parts))
        seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
    if not seconds:
        raise ValueError("The time must be more than zero.")
    return seconds


def parse_start(text, now=None):
    """'20:00' -> the next time it is 20:00."""
    if not text.strip():
        return None
    match = re.match(r"^\s*(\d{1,2}):(\d\d)\s*$", text)
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise ValueError("Start time: use a 24-hour time such as 20:00.")
    now = now or datetime.now()
    start = now.replace(hour=int(match.group(1)), minute=int(match.group(2)), second=0,
                        microsecond=0)
    return start if start > now else start + timedelta(days=1)


def parse_position(text):
    """A position in a file: '75.5', '1:15.5' or '1:02:03'. In seconds."""
    if not re.match(r"^\s*(\d+:){0,2}\d+(\.\d+)?\s*$", text):
        raise ValueError("Use seconds (75), m:ss (1:15) or h:mm:ss.")
    seconds = 0.0
    for part in text.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def show_position(seconds):
    minutes, rest = divmod(max(0.0, seconds), 60)
    hours, minutes = divmod(int(minutes), 60)
    return "%d:%02d:%04.1f" % (hours, minutes, min(rest, 59.9))


def human_time(seconds):
    seconds = int(seconds)
    return "%d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60)


def human_size(n):
    for unit in ("B", "KB"):
        if n < 1024:
            return "%.0f %s" % (n, unit)
        n /= 1024.0
    return "%.1f MB" % n if n < 1024 else "%.2f GB" % (n / 1024)


def rough_time(seconds):
    hours = seconds / 3600
    if hours >= 48:
        return "%d days" % (hours / 24)
    return "%d hours" % hours if hours >= 2 else "%d minutes" % (seconds / 60)


def device_label(device):
    return ("Computer sound: " if device.loopback else "Input: ") + device.name


class QualityFrame(ttk.LabelFrame):
    """Format, quality and sound improvements; used for recording and converting."""

    def __init__(self, parent, saved, on_change):
        super().__init__(parent, text="Quality", padding=8)
        self.on_change = on_change
        choices = (("fmt", "Format", list(ffmpeg.FORMATS)), ("quality", "Quality", []),
                   ("channels", "Channels", list(ffmpeg.CHANNELS)),
                   ("rate", "Sample rate", list(ffmpeg.RATES)),
                   ("boost", "Volume boost", list(ffmpeg.BOOSTS)))
        self.vars, self.boxes = {}, {}
        for col in (1, 3):
            self.columnconfigure(col, weight=1)
        for i, (key, label, values) in enumerate(choices):
            default = values[0] if values else "High - 192 kbps"
            value = saved.get(key, default)
            var = self.vars[key] = tk.StringVar(
                value=value if value in values or not values else default)
            ttk.Label(self, text=label).grid(row=i // 2, column=i % 2 * 2, sticky="w", padx=(0, 6))
            box = self.boxes[key] = ttk.Combobox(self, textvariable=var, values=values,
                                                 state="readonly", width=22)
            box.grid(row=i // 2, column=i % 2 * 2 + 1, sticky="ew", padx=(0, 10), pady=2)
        checks = ttk.Frame(self)
        checks.grid(row=2, column=2, columnspan=2, sticky="w")
        self.checks = []
        for key, label in (("normalize", "Even out volume"), ("denoise", "Reduce noise")):
            self.vars[key] = tk.BooleanVar(value=bool(saved.get(key)))
            check = ttk.Checkbutton(checks, text=label, variable=self.vars[key])
            check.pack(side="left", padx=(0, 12))
            self.checks.append(check)
        self.boxes["fmt"].bind("<<ComboboxSelected>>", lambda e: self.format_changed())
        self.format_changed()

    def format_changed(self):
        fmt = self.vars["fmt"].get()
        names = [name for name, _ in ffmpeg.FORMATS[fmt][1]]
        self.boxes["quality"].configure(values=names)
        if self.vars["quality"].get() not in names:
            self.vars["quality"].set(names[1] if fmt == "MP3" else names[0])
        self.lock(False)
        self.on_change()

    def lock(self, busy):
        for key, box in self.boxes.items():
            fixed = key == "rate" and self.vars["fmt"].get().startswith("Opus")
            box.configure(state="disabled" if busy or fixed else "readonly")
        for check in self.checks:
            check.configure(state="disabled" if busy else "normal")

    def values(self):
        return {key: var.get() for key, var in self.vars.items()}

    def get(self):
        return ffmpeg.Quality(**self.values())


class App:
    def __init__(self, root):
        self.root = root
        self.ffmpeg = ffmpeg.find_ffmpeg()
        self.saved = self.load_settings()
        self.messages = queue.Queue()  # (function, argument) from worker threads
        self.devices = {}
        self.rec = None        # the running recording
        self.monitor = None    # the running level check
        self.armed = None      # (start time, output path) of a scheduled recording
        self.parts = []
        self.auto_name = None
        self.quiet_since = None
        self.volume_hint = ""
        self.level = -90.0
        self.closing = False
        self.awake = False
        self.tray_text = None
        self.batch = None
        self.trim_duration = None
        self.trim_token = 0

        root.title(APP)
        root.resizable(True, False)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Unmap>", self.on_minimize)
        try:
            root.iconbitmap(default=asset("app.ico"))
        except tk.TclError:
            pass
        self.build()
        self.new_auto_name()
        self.refresh_devices()
        if not self.ffmpeg:
            self.missing.grid()
        self.tray = Tray(APP)
        self.tray.start()
        self.tray.ready.wait(3)
        self.hotkeys_changed()
        root.after(100, self.tick)

    # ---- layout --------------------------------------------------------------
    def build(self):
        self.root.columnconfigure(0, weight=1)
        self.missing = ttk.Frame(self.root, padding=(12, 10, 12, 0))
        self.missing.grid(row=0, sticky="ew")
        ttk.Label(self.missing, text=NEED_FFMPEG).pack(side="left")
        ttk.Button(self.missing, text="Install it", command=self.install_ffmpeg).pack(
            side="left", padx=8)
        ttk.Button(self.missing, text="Check again", command=self.check_ffmpeg).pack(side="left")
        self.missing.grid_remove()
        self.tabs = ttk.Notebook(self.root)
        self.tabs.grid(row=1, sticky="nsew", padx=8, pady=8)
        self.build_record()
        self.build_convert()
        self.build_trim()

    def tab(self, name):
        frame = ttk.Frame(self.tabs, padding=10)
        frame.columnconfigure(0, weight=1)
        self.tabs.add(frame, text=name)
        return frame

    def build_record(self):
        s = self.saved
        page = self.tab("Record")
        self.device = tk.StringVar(value=s.get("device", ""))
        self.device2 = tk.StringVar(value=s.get("device2", NOTHING))
        self.output, self.title, self.artist = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.artist.set(s.get("artist", ""))
        self.start_at, self.limit = tk.StringVar(), tk.StringVar()
        self.split = tk.StringVar(value=s.get("split", ""))
        self.wait_sound = tk.BooleanVar(value=bool(s.get("wait_sound")))
        self.skip = tk.BooleanVar(value=bool(s.get("skip")))
        self.threshold = tk.StringVar(value=s.get("threshold", "-50 dB"))
        self.awake_var = tk.BooleanVar(value=bool(s.get("awake", True)))
        self.to_tray = tk.BooleanVar(value=bool(s.get("to_tray")))
        self.hotkeys = tk.BooleanVar(value=bool(s.get("hotkeys")))
        self.status, self.stats = tk.StringVar(value="Ready"), tk.StringVar()

        src = ttk.LabelFrame(page, text="Source", padding=8)
        src.grid(sticky="ew")
        src.columnconfigure(1, weight=1)
        ttk.Label(src, text="Record").grid(row=0, column=0, sticky="w")
        self.box1 = ttk.Combobox(src, textvariable=self.device, state="readonly", width=52)
        self.box1.grid(row=0, column=1, sticky="ew", padx=6, pady=2)
        self.refresh_btn = ttk.Button(src, text="Refresh", command=self.refresh_devices)
        self.refresh_btn.grid(row=0, column=2, sticky="ew")
        ttk.Label(src, text="Mixed with").grid(row=1, column=0, sticky="w")
        self.box2 = ttk.Combobox(src, textvariable=self.device2, state="readonly")
        self.box2.grid(row=1, column=1, sticky="ew", padx=6, pady=2)
        self.check_btn = ttk.Button(src, text="Check level", command=self.toggle_monitor)
        self.check_btn.grid(row=1, column=2, sticky="ew")
        for box in (self.box1, self.box2):
            box.bind("<<ComboboxSelected>>", lambda e: self.stop_monitor())

        out = ttk.LabelFrame(page, text="Output file", padding=8)
        out.grid(sticky="ew", pady=8)
        out.columnconfigure((1, 3), weight=1)
        out_entry = ttk.Entry(out, textvariable=self.output)
        out_entry.grid(row=0, column=0, columnspan=4, sticky="ew", padx=(0, 6), pady=2)
        out_btn = ttk.Button(out, text="Browse...", command=self.browse_output)
        out_btn.grid(row=0, column=4)
        self.locked = [out_entry, out_btn]
        for i, (label, var) in enumerate((("Title", self.title), ("Artist", self.artist))):
            ttk.Label(out, text=label).grid(row=1, column=i * 2, sticky="w")
            entry = ttk.Entry(out, textvariable=var)
            entry.grid(row=1, column=i * 2 + 1, sticky="ew", padx=6, pady=2)
            self.locked.append(entry)

        self.quality = QualityFrame(page, s.get("record_quality", {}), self.extension_changed)
        self.quality.grid(sticky="ew")

        timing = ttk.LabelFrame(page, text="Timing", padding=8)
        timing.grid(sticky="ew", pady=8)
        for row, (label, var, hint) in enumerate((
                ("Start at", self.start_at, "24-hour time, e.g. 20:00 (empty = when you press Record)"),
                ("Stop after", self.limit, "minutes or h:mm of recorded sound (empty = no limit)"),
                ("New file every", self.split, "minutes or h:mm (empty = one file)"))):
            ttk.Label(timing, text=label).grid(row=row, column=0, sticky="w")
            entry = ttk.Entry(timing, textvariable=var, width=9)
            entry.grid(row=row, column=1, padx=6, pady=2)
            ttk.Label(timing, text=hint).grid(row=row, column=2, sticky="w")
            self.locked.append(entry)
        silence = ttk.Frame(timing)
        silence.grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))
        for text, var in (("Wait for sound", self.wait_sound), ("Skip silence", self.skip)):
            check = ttk.Checkbutton(silence, text=text, variable=var)
            check.pack(side="left", padx=(0, 12))
            self.locked.append(check)
        ttk.Label(silence, text="Silence is below").pack(side="left", padx=(6, 6))
        self.threshold_box = ttk.Combobox(silence, textvariable=self.threshold, state="readonly",
                                          width=8, values=["-%d dB" % n for n in (30, 40, 50, 60)])
        self.threshold_box.pack(side="left")

        self.meter = tk.Canvas(page, height=16, background="#222222", highlightthickness=0)
        self.meter.grid(sticky="ew")
        self.bar = self.meter.create_rectangle(0, 0, 0, 16, width=0, fill="#3fb950")
        ttk.Label(page, textvariable=self.stats, font=("Segoe UI", 11)).grid(sticky="w", pady=(6, 0))
        self.wrapping(ttk.Label(page, textvariable=self.status)).grid(sticky="ew", pady=(2, 8))

        buttons = ttk.Frame(page)
        buttons.grid(sticky="ew")
        self.start_btn = ttk.Button(buttons, text="Record", command=self.start)
        self.pause_btn = ttk.Button(buttons, text="Pause", command=self.pause, state="disabled")
        self.stop_btn = ttk.Button(buttons, text="Stop", command=self.stop, state="disabled")
        for button in (self.start_btn, self.pause_btn, self.stop_btn,
                       ttk.Button(buttons, text="Open folder", command=self.open_folder),
                       ttk.Button(buttons, text="Trim...", command=self.trim_last)):
            button.pack(side="left", padx=(0, 6))
        options = ttk.Frame(page)
        options.grid(sticky="w", pady=(10, 0))
        ttk.Checkbutton(options, text="Keep PC awake", variable=self.awake_var).pack(side="left")
        ttk.Checkbutton(options, text="Minimize to tray", variable=self.to_tray).pack(
            side="left", padx=12)
        ttk.Checkbutton(options, text="Hotkeys: Ctrl+Alt+R record/stop, Ctrl+Alt+P pause",
                        variable=self.hotkeys, command=self.hotkeys_changed).pack(side="left")

    def build_convert(self):
        page = self.tab("Convert files")
        frame = ttk.Frame(page)
        frame.grid(sticky="nsew")
        frame.columnconfigure(0, weight=1)
        self.files = ttk.Treeview(frame, columns=("state",), height=11, selectmode="extended")
        self.files.heading("#0", text="File", anchor="w")
        self.files.heading("state", text="Status", anchor="w")
        self.files.column("#0", width=380)
        self.files.column("state", width=200)
        self.files.grid(row=0, column=0, rowspan=4, sticky="nsew")
        bar = ttk.Scrollbar(frame, command=self.files.yview)
        bar.grid(row=0, column=1, rowspan=4, sticky="ns")
        self.files.configure(yscrollcommand=bar.set)
        self.file_btns = [ttk.Button(frame, text=t, command=c) for t, c in (
            ("Add files...", self.add_files), ("Remove", self.remove_files),
            ("Clear", lambda: self.files.delete(*self.files.get_children())))]
        for row, button in enumerate(self.file_btns):
            button.grid(row=row, column=2, sticky="new", padx=(8, 0), pady=2)
        out = ttk.LabelFrame(page, text="Output folder", padding=8)
        out.grid(sticky="ew", pady=8)
        out.columnconfigure(0, weight=1)
        self.convert_dir = tk.StringVar(value=self.saved.get("convert_dir", ""))
        entry = ttk.Entry(out, textvariable=self.convert_dir)
        entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        button = ttk.Button(out, text="Browse...", command=self.browse_convert_dir)
        button.grid(row=0, column=1)
        ttk.Label(out, text="Empty = next to each original. Existing files are never replaced.").grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        self.file_btns += [entry, button]
        self.convert_quality = QualityFrame(page, self.saved.get("convert_quality", {}),
                                            lambda: None)
        self.convert_quality.grid(sticky="ew")
        self.convert_status = tk.StringVar(value="Add audio or video files. Only the sound is kept.")
        self.wrapping(ttk.Label(page, textvariable=self.convert_status)).grid(sticky="ew", pady=8)
        buttons = ttk.Frame(page)
        buttons.grid(sticky="w")
        self.convert_btn = ttk.Button(buttons, text="Convert all", command=self.convert)
        self.convert_btn.pack(side="left")
        self.cancel_btn = ttk.Button(buttons, text="Stop", command=self.cancel_convert,
                                     state="disabled")
        self.cancel_btn.pack(side="left", padx=6)

    def build_trim(self):
        page = self.tab("Trim")
        src = ttk.LabelFrame(page, text="File to trim", padding=8)
        src.grid(sticky="ew")
        src.columnconfigure(0, weight=1)
        self.trim_file = tk.StringVar()
        ttk.Entry(src, textvariable=self.trim_file, state="readonly").grid(
            row=0, column=0, sticky="ew", padx=(0, 6))
        ttk.Button(src, text="Browse...", command=self.browse_trim).grid(row=0, column=1)
        ttk.Button(src, text="Play", command=self.play_trim).grid(row=0, column=2, padx=(6, 0))
        self.wave = tk.Canvas(page, height=160, width=620, background="#222222",
                              highlightthickness=0, cursor="crosshair")
        self.wave.grid(sticky="ew", pady=8)
        self.wave_image = None
        self.wave.bind("<Button-1>", lambda e: self.wave_drag(e, True))
        self.wave.bind("<B1-Motion>", lambda e: self.wave_drag(e, False))
        self.wave.bind("<Configure>", lambda e: self.draw_selection())
        row = ttk.Frame(page)
        row.grid(sticky="w")
        self.trim_from, self.trim_to = tk.StringVar(), tk.StringVar()
        for label, var in (("Keep from", self.trim_from), ("to", self.trim_to)):
            ttk.Label(row, text=label).pack(side="left")
            ttk.Entry(row, textvariable=var, width=12).pack(side="left", padx=6)
            var.trace_add("write", lambda *a: self.draw_selection())
        ttk.Label(row, text="h:mm:ss").pack(side="left")
        self.trim_btn = ttk.Button(row, text="Save trimmed copy", command=self.trim)
        self.trim_btn.pack(side="left", padx=12)
        self.trim_status = tk.StringVar(
            value="Choose a file, then drag across the picture to mark the part to keep. "
                  "The original is never changed.")
        self.wrapping(ttk.Label(page, textvariable=self.trim_status)).grid(sticky="ew", pady=8)

    @staticmethod
    def wrapping(label):
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(200, e.width - 4)))
        return label

    # ---- settings, names, ffmpeg ---------------------------------------------
    @staticmethod
    def load_settings():
        try:
            with open(SETTINGS, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_settings(self):
        self.saved.update(
            device=self.device.get(), device2=self.device2.get(), artist=self.artist.get(),
            split=self.split.get(), wait_sound=self.wait_sound.get(), skip=self.skip.get(),
            threshold=self.threshold.get(), awake=self.awake_var.get(),
            to_tray=self.to_tray.get(), hotkeys=self.hotkeys.get(),
            convert_dir=self.convert_dir.get(), record_quality=self.quality.values(),
            convert_quality=self.convert_quality.values())
        try:
            os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
            with open(SETTINGS, "w", encoding="utf-8") as f:
                json.dump(self.saved, f, indent=2)
        except OSError:
            pass

    def output_dir(self):
        folder = self.saved.get("output_dir")
        if folder and os.path.isdir(folder):
            return folder
        music = os.path.join(os.path.expanduser("~"), "Music")
        return music if os.path.isdir(music) else os.path.expanduser("~")

    def new_auto_name(self):
        """Suggest a fresh name, unless the user typed their own."""
        if self.output.get() and self.output.get() != self.auto_name:
            return
        name = time.strftime("Recording %Y-%m-%d %H-%M-%S") + self.quality.get().extension
        self.auto_name = ffmpeg.unique_path(os.path.normpath(os.path.join(self.output_dir(), name)))
        self.output.set(self.auto_name)

    def extension_changed(self):
        path = self.output.get()
        if not path:
            return
        stem, ext = os.path.splitext(path)
        known = {f[0] for f in ffmpeg.FORMATS.values()}
        automatic = path == self.auto_name
        self.output.set((stem if ext.lower() in known else path) + self.quality.get().extension)
        if automatic:
            self.auto_name = self.output.get()

    def install_ffmpeg(self):
        try:
            subprocess.Popen(["cmd", "/k", "winget install --id Gyan.FFmpeg -e && echo. && echo "
                              "Done. Close this window and press Check again."],
                             creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError as e:
            self.complain("Could not start the installer:\n%s" % e)

    def check_ffmpeg(self):
        self.ffmpeg = ffmpeg.find_ffmpeg()
        if self.ffmpeg:
            self.missing.grid_remove()
        return bool(self.ffmpeg)

    def ready(self):
        if self.ffmpeg or self.check_ffmpeg():
            return True
        self.missing.grid()
        self.complain(NEED_FFMPEG + " Use the Install button at the top of the window.")
        return False

    def complain(self, text):
        messagebox.showwarning(APP, text, parent=self.root)

    def in_background(self, work, then):
        """Run work() on a thread, then then(result, error) in the window's thread."""
        def target():
            try:
                result, error = work(), None
            except Exception as e:
                result, error = None, str(e) or type(e).__name__
            self.messages.put(lambda: then(result, error))
        threading.Thread(target=target, daemon=True).start()

    # ---- devices and level check ----------------------------------------------
    def refresh_devices(self):
        self.in_background(audio.list_devices, self.show_devices)

    def show_devices(self, devices, error):
        if error:
            self.status.set("Could not list sound devices: " + error)
            return
        self.devices = {device_label(d): d for d in devices}
        names = list(self.devices)
        self.box1.configure(values=names)
        self.box2.configure(values=[NOTHING] + names)
        old = "Input: " + self.device.get()  # version 1 saved the plain name
        if old in names:
            self.device.set(old)
        if self.device.get() not in names and not self.rec:
            self.device.set(names[0] if names else "")
        if self.device2.get() not in names and not self.rec:
            self.device2.set(NOTHING)
        if not names:
            self.status.set("Windows has no active sound devices.")

    def make_recorder(self, encoder=None, **options):
        """Open the chosen devices. Raises OSError if that fails."""
        chosen = [self.devices.get(self.device.get())]
        if chosen[0] is None:
            raise OSError("Choose a sound device first.")
        second = self.devices.get(self.device2.get())
        if second and second != chosen[0]:
            chosen.append(second)
        rate, channels = audio.native_format(chosen[0].id)
        mono = len(chosen) == 1 and channels == 1
        rec = Recorder([audio.Source(d, rate) for d in chosen], rate,
                       encoder and (lambda part: encoder(part, rate, len(chosen) > 1, mono)),
                       **options)
        rec.open_sources()
        # With many sound cards the Windows volume also changes what is recorded. Others ignore
        # it, and there is no way to ask, so this can only be a hint.
        self.volume_hint = ""
        for device in chosen:
            if device.loopback:
                try:
                    percent = audio.volume(device.id)
                except audio.AudioError:
                    continue
                if percent < 50:
                    self.volume_hint = "\nThe volume of %s is %s, so the recording may be " \
                        "quiet. Watch the level." % (
                            device.name, "%d%%" % percent if percent else "muted or 0")
        return rec

    def toggle_monitor(self):
        if self.monitor:
            return self.stop_monitor()
        if self.rec:
            return
        try:
            self.monitor = self.make_recorder()
        except (OSError, audio.AudioError) as e:
            return self.complain(str(e))
        self.monitor.start()
        self.check_btn.configure(text="Stop check")
        self.status.set("Checking the level only. Nothing is being saved." + self.volume_hint)

    def stop_monitor(self):
        if self.monitor:
            self.monitor.stop()
            self.monitor = None
            self.check_btn.configure(text="Check level")
            self.status.set("Ready")
            self.level = -90.0
            self.draw_level()

    # ---- recording -------------------------------------------------------------
    def browse_output(self):
        ext = self.quality.get().extension
        current = self.output.get()
        path = filedialog.asksaveasfilename(
            parent=self.root, title="Save as", defaultextension=ext,
            filetypes=[(self.quality.vars["fmt"].get(), "*" + ext)],
            initialdir=os.path.dirname(current) or self.output_dir(),
            initialfile=os.path.basename(current), confirmoverwrite=False)
        if path:
            self.output.set(os.path.normpath(path))

    def start(self):
        """The Record button: check everything and ask questions now, never at a later start."""
        if self.rec or self.armed or not self.ready():
            return
        try:
            limit, split = parse_length(self.limit.get()), parse_length(self.split.get())
            begin = parse_start(self.start_at.get())
        except ValueError as e:
            return self.complain(str(e))
        if split and split < 10:
            return self.complain("A new file every %d seconds is too often." % split)
        if self.device.get() not in self.devices:
            return self.complain("Choose a sound device first.")
        self.new_auto_name()  # the time in the name is when Record was pressed
        output = self.output.get().strip()
        if not output:
            return self.complain("Choose an output file.")
        output = os.path.abspath(output)
        if os.path.splitext(output)[1].lower() != self.quality.get().extension:
            output += self.quality.get().extension
        if not os.path.isdir(os.path.dirname(output)):
            return self.complain("The output folder does not exist:\n" + os.path.dirname(output))
        if not split and os.path.exists(output) and not messagebox.askyesno(
                APP, "This file already exists. Replace it?\n\n" + output, default="no",
                parent=self.root):
            return
        self.output.set(output)
        self.saved["output_dir"] = os.path.dirname(output)
        self.save_settings()
        job = dict(output=output, limit=limit, split=split)
        self.lock(True)
        if begin:
            self.armed = begin, job
            self.stats.set("")
        elif not self.begin(job):
            self.lock(False)

    def begin(self, job, quiet=False):
        self.stop_monitor()
        quality, tags = self.quality.get(), ffmpeg.tag_args(self.title.get(), self.artist.get())
        output, exe, parts = job["output"], self.ffmpeg, []
        stem, ext = os.path.splitext(output)

        def encoder(part, rate, mixed, mono):  # runs on the recording thread
            path = output
            if job["split"]:
                path = ffmpeg.unique_path("%s - part %03d%s" % (stem, part, ext))
            parts.append(path)
            return ffmpeg.Encoder(exe, rate, quality.args(mixed, mono) + tags, path)
        try:
            self.rec = self.make_recorder(
                encoder, limit=job["limit"], split=job["split"],
                wait_for_sound=self.wait_sound.get(), skip_silence=self.skip.get(),
                threshold=float(self.threshold.get().split()[0]))
        except (OSError, audio.AudioError) as e:
            if not quiet:
                self.complain(str(e))
            self.status.set("Not recording: %s" % e)
            return False
        self.parts, self.quiet_since = parts, None
        self.rec.start()
        self.pause_btn.configure(state="normal", text="Pause")
        return True

    def pause(self):
        if self.rec and not self.rec.stopping.is_set():
            self.rec.paused = not self.rec.paused
            self.quiet_since = None
            self.pause_btn.configure(text="Resume" if self.rec.paused else "Pause")

    def stop(self):
        if self.armed:
            self.armed = None
            self.lock(False)
            self.status.set("Scheduled recording cancelled.")
        elif self.rec:
            self.rec.stop()
            self.stop_btn.configure(state="disabled")
            self.pause_btn.configure(state="disabled")

    def lock(self, busy):
        for widget in self.locked + [self.refresh_btn, self.check_btn, self.start_btn]:
            widget.configure(state="disabled" if busy else "normal")
        for box in (self.box1, self.box2, self.threshold_box):
            box.configure(state="disabled" if busy else "readonly")
        self.quality.lock(busy)
        self.stop_btn.configure(state="normal" if busy else "disabled")
        if not busy:
            self.pause_btn.configure(state="disabled", text="Pause")

    def finish(self):
        rec, self.rec = self.rec, None
        self.level = -90.0
        self.draw_level()
        self.lock(False)
        self.parts = [p for p in self.parts if os.path.exists(p) and os.path.getsize(p)]
        size = sum(os.path.getsize(p) for p in self.parts)
        saved = self.parts[0] if len(self.parts) == 1 else "%d files in %s" % (
            len(self.parts), os.path.dirname(self.parts[0])) if self.parts else ""
        self.stats.set("%s     %s" % (human_time(rec.seconds), human_size(size)) if size else "")
        if rec.error:
            self.status.set("Recording stopped because of an error. " + (
                "What was recorded is in " + saved if saved else "Nothing was saved."))
            if not self.closing:
                # not a modal box inside the timer: other work must keep running
                self.root.after_idle(lambda: messagebox.showerror(
                    APP, "Recording stopped because of an error:\n\n" + rec.error,
                    parent=self.root))
        elif saved:
            self.status.set("Saved: " + saved)
            self.title.set("")
        else:
            self.status.set("Nothing was saved, because no sound was heard."
                            if self.wait_sound.get() else "Nothing was recorded.")
        self.output.set(self.auto_name or "")
        self.new_auto_name()

    def open_folder(self):
        if self.parts and os.path.exists(self.parts[-1]):
            subprocess.Popen('explorer /select,"%s"' % self.parts[-1])
        elif os.path.isdir(os.path.dirname(self.output.get())):
            os.startfile(os.path.dirname(self.output.get()))

    # ---- the timer ---------------------------------------------------------------
    def tick(self):
        try:
            self.update()
        finally:
            if not self.closing or self.rec:
                self.root.after(100, self.tick)
            else:
                self.close()

    def update(self):
        while not self.messages.empty():
            self.messages.get()()
        while not self.tray.events.empty():
            self.tray_event(self.tray.events.get())
        if self.armed:
            begin, job = self.armed
            if datetime.now() >= begin:
                self.armed = None
                if not self.begin(job, quiet=True):
                    # a device may be briefly unavailable: keep trying for ten minutes
                    if datetime.now() < begin + timedelta(minutes=10):
                        self.armed = begin, job
                    else:
                        self.lock(False)
            else:
                left = (begin - datetime.now()).total_seconds()
                self.status.set("Recording starts at %s, in %s. Leave this app open." % (
                    begin.strftime("%H:%M"), human_time(left + 1)))
        if self.rec:
            self.update_recording()
        elif self.monitor:
            self.meter_level(self.monitor.take_peak())
            if self.monitor.device_error:
                self.status.set("Problem with the device: " + self.monitor.device_error)
        if self.batch:
            self.update_batch()
        self.update_shell()

    def update_shell(self):
        awake = bool(self.awake_var.get() and (self.rec or self.armed or self.batch))
        if awake != self.awake:
            self.awake = awake
            keep_awake(awake)
        text = APP
        if self.rec:
            text = "%s - %s %s" % (APP, "paused" if self.rec.paused else "recording",
                                   human_time(self.rec.seconds))
        elif self.armed:
            text = "%s - starts at %s" % (APP, self.armed[0].strftime("%H:%M"))
        if text != self.tray_text:
            self.tray_text = text
            self.root.title(text)
            self.tray.update(bool(self.rec), bool(self.rec and self.rec.paused), text)

    def meter_level(self, peak):
        self.level = max(peak if peak is not None else -90.0, self.level - 3, -90.0)
        self.draw_level()

    def draw_level(self):
        db = self.level
        width = self.meter.winfo_width() * max(0.0, min(1.0, (db + 60) / 60))
        self.meter.coords(self.bar, 0, 0, width, 16)
        self.meter.itemconfigure(
            self.bar, fill="#f85149" if db > -1 else "#d29922" if db > -9 else "#3fb950")

    def update_recording(self):
        rec = self.rec
        peak = rec.take_peak()
        self.meter_level(peak)
        size = rec.size
        text = "%s     %s" % (human_time(rec.seconds), human_size(size))
        try:
            if rec.seconds > 10 and size:
                free = shutil.disk_usage(os.path.dirname(self.parts[-1])).free
                text += "     room for about %s more" % rough_time(free / (size / rec.seconds))
        except (OSError, IndexError):
            pass
        self.stats.set(text)
        now = time.monotonic()
        if peak is not None:
            if peak > -60:
                self.quiet_since = None
            elif self.quiet_since is None:
                self.quiet_since = now
        if rec.stopping.is_set() or rec.full:
            message = "Finishing the file..."
        elif rec.device_error:
            message = "Problem with the device, trying again: " + rec.device_error
        elif rec.paused:
            message = "Paused"
        elif not rec.gate_open:
            message = "Skipping silence..." if rec.frames else "Waiting for sound..."
        elif self.quiet_since and now - self.quiet_since > 10:
            message = "No sound is coming in. Still recording - check the source if you " \
                      "expected audio."
        else:
            message = "Recording to " + (self.parts[-1] if self.parts else self.output.get()) \
                + self.volume_hint
        self.status.set(message)
        if rec.done.is_set():
            self.finish()

    # ---- converting ----------------------------------------------------------------
    def add_files(self):
        for path in filedialog.askopenfilenames(parent=self.root,
                                                title="Choose audio or video files"):
            path = os.path.normpath(path)
            if not self.files.exists(path):
                self.files.insert("", "end", iid=path, text=os.path.basename(path),
                                  values=("Waiting",))

    def remove_files(self):
        self.files.delete(*self.files.selection())

    def browse_convert_dir(self):
        folder = filedialog.askdirectory(parent=self.root, title="Output folder")
        if folder:
            self.convert_dir.set(os.path.normpath(folder))

    def convert(self):
        folder = self.convert_dir.get().strip()
        files = [f for f in self.files.get_children()
                 if not self.files.set(f, "state").startswith("Saved")]
        if self.batch or not self.ready():
            return
        if not files:
            return self.complain("Add some files first.")
        if folder and not os.path.isdir(folder):
            return self.complain("The output folder does not exist:\n" + folder)
        self.save_settings()
        self.batch = dict(files=files, folder=folder, quality=self.convert_quality.get(),
                          job=None, length=None, done=0, failed=0, total=len(files))
        self.lock_convert(True)

    def lock_convert(self, busy):
        for widget in self.file_btns + [self.convert_btn]:
            widget.configure(state="disabled" if busy else "normal")
        self.convert_quality.lock(busy)
        self.cancel_btn.configure(state="normal" if busy else "disabled")

    def update_batch(self):
        batch, job = self.batch, self.batch["job"]
        if job:
            if not job.finished():
                part = " %d%%" % min(99, 100 * job.seconds / batch["length"]) \
                    if batch["length"] else " " + human_time(job.seconds)
                self.files.set(batch["current"], "state", "Converting" + part)
                return
            if job.cancelled or job.error:
                try:
                    os.remove(job.output)  # the incomplete file that this conversion made
                except OSError:
                    pass
            if job.cancelled:
                self.files.set(batch["current"], "state", "Stopped")
                return self.end_batch("Stopped.")
            batch["failed" if job.error else "done"] += 1
            self.files.set(batch["current"], "state",
                           "Failed: " + job.error.splitlines()[-1] if job.error
                           else "Saved as " + os.path.basename(job.output))
            batch["job"] = None
        if not batch["files"]:
            return self.end_batch("Finished.")
        source = batch["current"] = batch["files"].pop(0)
        self.files.see(source)
        quality = batch["quality"]
        name = os.path.splitext(os.path.basename(source))[0] + quality.extension
        output = ffmpeg.unique_path(os.path.join(batch["folder"] or os.path.dirname(source), name))
        self.convert_status.set("Converting %d of %d..." % (
            batch["total"] - len(batch["files"]), batch["total"]))
        batch["length"] = None
        try:
            batch["job"] = ffmpeg.Conversion(self.ffmpeg, source, quality.args(), output)
        except OSError as e:
            batch["failed"] += 1
            self.files.set(source, "state", "Failed: %s" % e)
            return

        def got_length(length, error):
            if self.batch is batch and batch["current"] == source:
                batch["length"] = length
        exe = self.ffmpeg
        self.in_background(lambda: ffmpeg.duration(exe, source), got_length)

    def end_batch(self, text):
        batch, self.batch = self.batch, None
        self.lock_convert(False)
        self.convert_status.set("%s %d converted%s." % (
            text, batch["done"], ", %d failed" % batch["failed"] if batch["failed"] else ""))

    def cancel_convert(self):
        if self.batch and self.batch["job"]:
            self.batch["job"].cancel()
        elif self.batch:
            self.end_batch("Stopped.")

    # ---- trimming --------------------------------------------------------------------
    def trim_last(self):
        self.tabs.select(2)
        if self.parts and not self.rec:
            self.load_trim(self.parts[-1])

    def browse_trim(self):
        path = filedialog.askopenfilename(parent=self.root, title="Choose an audio file")
        if path:
            self.load_trim(os.path.normpath(path))

    def play_trim(self):
        if os.path.isfile(self.trim_file.get()):
            os.startfile(self.trim_file.get())

    def load_trim(self, path):
        if not self.ready():
            return
        self.tabs.select(2)
        self.root.update_idletasks()  # the picture's size is only known once the tab is shown
        self.trim_file.set(path)
        self.trim_duration, self.wave_image = None, None
        self.wave.delete("all")
        self.trim_status.set("Reading the file...")
        self.trim_token += 1
        token, exe = self.trim_token, self.ffmpeg
        width, height = max(200, self.wave.winfo_width()), self.wave.winfo_height()

        def loaded(length, error):
            if token != self.trim_token:
                return
            if not length:
                self.trim_status.set("This file cannot be read as sound.")
                return
            self.trim_duration = length
            self.trim_from.set(show_position(0))
            self.trim_to.set(show_position(length))
            self.trim_status.set("Drawing the sound. You can already type times.")
            self.in_background(lambda: ffmpeg.waveform(exe, path, width, height), drawn)

        def drawn(png, error):
            if token != self.trim_token:
                return
            if error:
                self.trim_status.set("The picture could not be made, but you can type times.")
                return
            self.wave_image = tk.PhotoImage(data=base64.b64encode(png))
            self.wave.create_image(0, 0, image=self.wave_image, anchor="nw")
            self.draw_selection()
            self.trim_status.set("Drag across the picture to mark the part to keep.")
        self.in_background(lambda: ffmpeg.duration(exe, path), loaded)

    def wave_drag(self, event, first):
        if not self.trim_duration:
            return
        width = self.wave_image.width() if self.wave_image else self.wave.winfo_width()
        at = max(0.0, min(1.0, event.x / width)) * self.trim_duration
        if first:
            self.anchor = at
        self.trim_from.set(show_position(min(self.anchor, at)))
        self.trim_to.set(show_position(max(self.anchor, at)))

    def draw_selection(self):
        self.wave.delete("mark")
        if not self.trim_duration:
            return
        try:
            start, end = parse_position(self.trim_from.get()), parse_position(self.trim_to.get())
        except ValueError:
            return
        width = self.wave_image.width() if self.wave_image else self.wave.winfo_width()
        height = self.wave.winfo_height()
        a, b = (min(1.0, t / self.trim_duration) * width for t in (start, end))
        for left, right in ((0, a), (b, width)):
            if right > left:
                self.wave.create_rectangle(left, 0, right, height, fill="#000000", width=0,
                                           stipple="gray50", tags="mark")
        for x in (a, b):
            self.wave.create_line(x, 0, x, height, fill="#d29922", width=2, tags="mark")

    def trim(self):
        source = self.trim_file.get()
        if not self.trim_duration:
            return self.complain("Choose a file first.")
        if self.rec and source in self.parts:
            return self.complain("This file is still being recorded.")
        try:
            start, end = parse_position(self.trim_from.get()), parse_position(self.trim_to.get())
        except ValueError as e:
            return self.complain(str(e))
        end = min(end, self.trim_duration)
        if end - start < 0.1:
            return self.complain("Mark a part to keep first.")
        stem, ext = os.path.splitext(source)
        output, exe = ffmpeg.unique_path(stem + " (trimmed)" + ext), self.ffmpeg
        self.trim_btn.configure(state="disabled")
        self.trim_status.set("Saving...")

        def saved(_, error):
            self.trim_btn.configure(state="normal")
            self.trim_status.set("Could not save: " + error if error else "Saved: " + output)
        self.in_background(lambda: ffmpeg.trim(exe, source, start, end, output), saved)

    # ---- tray, hotkeys, closing --------------------------------------------------------
    def hotkeys_changed(self):
        self.tray.set_hotkeys(self.hotkeys.get())

    def on_minimize(self, event):
        if event.widget is self.root and self.to_tray.get() and self.tray.visible \
                and self.root.state() == "iconic":
            self.root.after_idle(self.root.withdraw)

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def tray_event(self, event):
        if event == "show":
            self.show()
        elif event == "toggle":
            self.stop() if self.rec or self.armed else self.start()
        elif event == "pause":
            self.pause()
        elif event == "exit":
            self.show()
            self.on_close()
        elif event.startswith("hotkeys taken"):
            self.hotkeys.set(False)
            self.tray.set_hotkeys(False)
            self.status.set("Another program already uses %s, so hotkeys are off."
                            % event.split(": ")[1])

    def on_close(self):
        if self.closing:
            return
        busy = "Still recording. Stop, save the file and close?" if self.rec else \
            "A recording is scheduled. Cancel it and close?" if self.armed else \
            "Still converting. Stop and close?" if self.batch else None
        if busy and not messagebox.askyesno(APP, busy, parent=self.root):
            return
        self.armed = None
        if self.batch and self.batch["job"]:
            job = self.batch["job"]
            job.cancel()
            job.proc.wait(5)
            self.update_batch()
        self.closing = True  # the timer closes the window once the recording is saved
        self.stop_monitor()
        if self.rec:
            self.stop()

    def close(self):
        self.save_settings()
        keep_awake(False)
        self.tray.close()
        self.root.destroy()


def self_test(folder):
    """Record 3 seconds from every device and write report.txt. Helps with problem reports."""
    os.makedirs(folder, exist_ok=True)
    exe = ffmpeg.find_ffmpeg()
    lines = ["%s %s, %d-bit" % (APP, __version__, ctypes.sizeof(ctypes.c_void_p) * 8),
             "ffmpeg: %s" % ("found" if exe else "not found")]
    tray = Tray(APP)
    tray.start()
    tray.ready.wait(5)
    lines.append("tray: %s" % tray.visible)
    for n, device in enumerate(audio.list_devices(), 1):
        try:
            rate, channels = audio.native_format(device.id)
            path = os.path.join(folder, "test %d.mp3" % n)
            rec = Recorder([audio.Source(device, rate)], rate, limit=3, open_encoder=lambda part:
                           ffmpeg.Encoder(exe, rate, ffmpeg.Quality().args(), path))
            rec.open_sources()
            rec.start()
            rec.done.wait(15)
            result = rec.error or "ok, %.2f s, level %.0f dB" % (
                ffmpeg.duration(exe, path) or 0, rec.take_peak() or 0)
        except Exception as e:
            result = "failed: %s" % e
        lines.append("%s: %s" % (device_label(device), result))
    tray.close()
    with open(os.path.join(folder, "report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        return self_test(sys.argv[2])
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("FFmpegRecorder")
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    App(root)
    root.mainloop()
