"""FFmpeg Recorder - record a sound device (or convert a file) straight to an audio file.

Needs only Python 3.8+ (Tkinter) and ffmpeg.
"""
import ctypes
import glob
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP = "FFmpeg Recorder"
SETTINGS = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                        "FFmpegRecorder", "settings.json")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SILENCE_DB = -60.0
SILENCE_WARN_SECONDS = 10

# format -> (extension, [(quality label, ffmpeg args)])
FORMATS = {
    "MP3": (".mp3", [
        ("Best - 320 kbps", ["-c:a", "libmp3lame", "-b:a", "320k"]),
        ("High - 192 kbps", ["-c:a", "libmp3lame", "-b:a", "192k"]),
        ("Medium - 128 kbps", ["-c:a", "libmp3lame", "-b:a", "128k"]),
        ("Speech - 64 kbps", ["-c:a", "libmp3lame", "-b:a", "64k"]),
    ]),
    "Opus (small files)": (".opus", [
        ("High - 160 kbps", ["-c:a", "libopus", "-b:a", "160k"]),
        ("Medium - 96 kbps", ["-c:a", "libopus", "-b:a", "96k"]),
        ("Speech - 32 kbps", ["-c:a", "libopus", "-b:a", "32k"]),
    ]),
    "FLAC (lossless)": (".flac", [
        ("16-bit", ["-c:a", "flac", "-sample_fmt", "s16"]),
        ("24-bit", ["-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"]),
    ]),
    # rf64 auto: files over 4 GB switch to RF64 instead of becoming corrupt
    "WAV (uncompressed)": (".wav", [
        ("16-bit", ["-c:a", "pcm_s16le", "-rf64", "auto"]),
        ("24-bit", ["-c:a", "pcm_s24le", "-rf64", "auto"]),
        ("32-bit float", ["-c:a", "pcm_f32le", "-rf64", "auto"]),
    ]),
}
# rematrix_maxval=1 stops the mono mix from getting louder (and clipping) with float audio
CHANNELS = {"Same as source": "",
            "Mono": "aresample=out_chlayout=mono:rematrix_maxval=1,",
            "Stereo": "aresample=out_chlayout=stereo:rematrix_maxval=1,"}
RATES = {"Same as source": [], "44100 Hz": ["-ar", "44100"], "48000 Hz": ["-ar", "48000"]}


def find_ffmpeg():
    """PATH first, then the places winget installs to (PATH may be stale after installing)."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet")
    for pattern in (os.path.join(base, "Links", "ffmpeg.exe"),
                    os.path.join(base, "Packages", "Gyan.FFmpeg*", "**", "ffmpeg.exe")):
        hits = glob.glob(pattern, recursive=True)
        if hits:
            return hits[0]
    return None


def parse_devices(text):
    """Return [(friendly name, name to hand to ffmpeg)] for the audio devices in the listing."""
    devices = []
    is_audio = False
    for line in text.splitlines():
        alt = re.search(r'Alternative name "(.+)"', line)
        if alt:
            # ':' separates video from audio in dshow input names, so use the alternative there
            if is_audio and devices and ":" in devices[-1][0]:
                devices[-1] = (devices[-1][0], alt.group(1))
            continue
        match = re.search(r'"(.+)" \(([^)]*)\)\s*$', line)
        is_audio = bool(match and "audio" in match.group(2))
        if is_audio:
            devices.append((match.group(1), match.group(1)))
    return devices


def list_devices(ffmpeg):
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=NO_WINDOW, timeout=20)
    return parse_devices(result.stdout.decode("utf-8", "replace"))


def build_command(ffmpeg, source, is_device, output, fmt, quality, channels, rate, seconds=None):
    cmd = [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "warning",
           "-progress", "pipe:2", "-y"]
    if is_device:
        cmd += ["-f", "dshow", "-rtbufsize", "64M", "-audio_buffer_size", "100",
                "-i", "audio=" + source]
    else:
        cmd += ["-i", source]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-vn", "-af", CHANNELS[channels] +
            "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=Peak_level,"
            "ametadata=mode=print:key=lavfi.astats.Overall.Peak_level:file=-:direct=1"]
    if not fmt.startswith("Opus"):  # Opus always works at 48 kHz and rejects 44100
        cmd += RATES[rate]
    cmd += dict(FORMATS[fmt][1])[quality]
    return cmd + ["-flush_packets", "1", output]  # write continuously: a crash loses little


def parse_limit(text):
    """'' -> None, '90' -> 90 minutes, '1:30' -> 1 h 30 min, '1:30:00' -> the same. Seconds."""
    text = text.strip()
    if not text:
        return None
    if not re.match(r"^\d+(:[0-5]?\d){0,2}$", text):
        raise ValueError("Use minutes (90), h:mm (1:30) or h:mm:ss.")
    parts = [int(p) for p in text.split(":")]
    if len(parts) == 1:
        seconds = parts[0] * 60
    else:
        parts += [0] * (3 - len(parts))
        seconds = parts[0] * 3600 + parts[1] * 60 + parts[2]
    if not seconds:
        raise ValueError("The time limit must be more than zero.")
    return seconds


def human_size(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return "%.0f %s" % (n, unit) if unit != "MB" else "%.1f MB" % n
        n /= 1024.0
    return "%.2f GB" % n


def human_time(seconds):
    seconds = int(seconds)
    return "%d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60)


def keep_awake(on):
    """Stop automatic sleep while recording. Windows drops this if the app exits."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(
            ctypes.c_uint(0x80000001 if on else 0x80000000))
    except AttributeError:
        pass


def kill_with_app(proc):
    """Put ffmpeg in a Windows job object, so it cannot keep recording unseen if this app dies.

    Returns the job handle. It is left open on purpose: Windows closes it when the app exits.
    """
    class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("times", ctypes.c_int64 * 2), ("flags", ctypes.c_uint32),
                    ("working_set", ctypes.c_size_t * 2), ("processes", ctypes.c_uint32),
                    ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32 * 2),
                    ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                          ctypes.c_uint32]
    k.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    limits = Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    job = k.CreateJobObjectW(None, None)
    if job and k.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) \
            and k.AssignProcessToJobObject(job, int(proc._handle)):
        return job
    if job:
        k.CloseHandle(job)
    return None


class Job:
    """A running ffmpeg process. Reader threads only store values; the GUI polls them."""

    def __init__(self, cmd):
        self.peak = None
        self.seconds = 0.0
        self.size = 0
        self.errors = []
        self.stopping = False
        self.killed = False
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        self.handle = kill_with_app(self.proc)
        self.threads = [threading.Thread(target=t, daemon=True)
                        for t in (self._read_levels, self._read_progress)]
        for t in self.threads:
            t.start()

    def _read_levels(self):
        for raw in self.proc.stdout:
            if b"Peak_level=" in raw:
                try:
                    value = float(raw.split(b"=", 1)[1])
                except ValueError:
                    continue
                # keep the loudest value until the GUI collects it
                self.peak = value if self.peak is None else max(self.peak, value)

    def _read_progress(self):
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            key, _, value = line.partition("=")
            if key == "out_time_us" and value.lstrip("-").isdigit():
                self.seconds = max(0.0, int(value) / 1e6)
            elif key == "total_size" and value.isdigit():
                self.size = int(value)
            elif line and "Guessed Channel Layout" not in line and not re.match(r"^[a-z0-9_]+=\s*\S*$", line):
                self.errors = (self.errors + [line])[-20:]

    def take_peak(self):
        peak, self.peak = self.peak, None
        return peak

    def stop(self):
        """Ask ffmpeg to finish the file properly; force it only if it hangs."""
        if self.stopping:
            return
        self.stopping = True

        def work():
            try:
                self.proc.stdin.write(b"q")
                self.proc.stdin.flush()
            except OSError:
                pass
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.killed = True
                self.proc.kill()
        threading.Thread(target=work, daemon=True).start()

    def finished(self):
        return self.proc.poll() is not None and not any(t.is_alive() for t in self.threads)


class App:
    def __init__(self, root):
        self.root = root
        self.ffmpeg = find_ffmpeg()
        self.job = None
        self.devices = {}
        self.messages = queue.Queue()
        self.closing = False
        self.auto_name = None
        self.last_output = None
        self.quiet_since = None
        self.level = -90.0
        self.saved = self.load_settings()

        root.title(APP)
        root.resizable(True, False)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.build()
        self.on_mode()
        self.on_format()
        if not self.saved.get("output_dir"):
            self.saved["output_dir"] = self.default_dir()
        self.new_auto_name()
        self.refresh_devices()
        self.root.after(100, self.tick)

    # ---- layout -------------------------------------------------------------
    def build(self):
        s = self.saved
        self.mode = tk.StringVar(value="device")
        self.device = tk.StringVar(value=s.get("device", ""))
        self.infile = tk.StringVar()
        self.output = tk.StringVar()
        self.fmt = tk.StringVar(value=s.get("format") if s.get("format") in FORMATS else "MP3")
        self.quality = tk.StringVar(value=s.get("quality", "High - 192 kbps"))
        self.channels = tk.StringVar(
            value=s.get("channels") if s.get("channels") in CHANNELS else "Same as source")
        self.rate = tk.StringVar(value=s.get("rate") if s.get("rate") in RATES else "Same as source")
        self.limit = tk.StringVar()
        self.awake = tk.BooleanVar(value=bool(s.get("awake", True)))
        self.status = tk.StringVar(value="Ready")
        self.stats = tk.StringVar()

        main = ttk.Frame(self.root, padding=12)
        main.grid(sticky="nsew")
        self.root.columnconfigure(0, weight=1)
        main.columnconfigure(0, weight=1)
        self.inputs = []  # everything locked while recording

        src = ttk.LabelFrame(main, text="Source", padding=8)
        src.grid(sticky="ew")
        src.columnconfigure(1, weight=1)
        r1 = ttk.Radiobutton(src, text="Sound device", variable=self.mode, value="device",
                             command=self.on_mode)
        r1.grid(row=0, column=0, sticky="w")
        self.device_box = ttk.Combobox(src, textvariable=self.device, state="readonly", width=48)
        self.device_box.grid(row=0, column=1, sticky="ew", padx=6, pady=2)
        self.refresh_btn = ttk.Button(src, text="Refresh", command=self.refresh_devices)
        self.refresh_btn.grid(row=0, column=2)
        r2 = ttk.Radiobutton(src, text="File (convert)", variable=self.mode, value="file",
                             command=self.on_mode)
        r2.grid(row=1, column=0, sticky="w")
        self.infile_box = ttk.Entry(src, textvariable=self.infile)
        self.infile_box.grid(row=1, column=1, sticky="ew", padx=6, pady=2)
        self.infile_btn = ttk.Button(src, text="Browse...", command=self.browse_input)
        self.infile_btn.grid(row=1, column=2)

        out = ttk.LabelFrame(main, text="Output file", padding=8)
        out.grid(sticky="ew", pady=8)
        out.columnconfigure(0, weight=1)
        out_entry = ttk.Entry(out, textvariable=self.output)
        out_entry.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        out_btn = ttk.Button(out, text="Browse...", command=self.browse_output)
        out_btn.grid(row=0, column=1)

        q = ttk.LabelFrame(main, text="Quality", padding=8)
        q.grid(sticky="ew")
        for col in (1, 3):
            q.columnconfigure(col, weight=1)
        self.combos = {}
        for i, (label, var, values) in enumerate((
                ("Format", self.fmt, list(FORMATS)), ("Quality", self.quality, []),
                ("Channels", self.channels, list(CHANNELS)),
                ("Sample rate", self.rate, list(RATES)))):
            ttk.Label(q, text=label).grid(row=i // 2, column=i % 2 * 2, sticky="w", padx=(0, 6))
            box = ttk.Combobox(q, textvariable=var, values=values, state="readonly", width=22)
            box.grid(row=i // 2, column=i % 2 * 2 + 1, sticky="ew", padx=(0, 10), pady=2)
            self.combos[label] = box
        self.combos["Format"].bind("<<ComboboxSelected>>", lambda e: self.on_format())

        opt = ttk.Frame(main)
        opt.grid(sticky="ew", pady=8)
        ttk.Label(opt, text="Stop after").grid(row=0, column=0)
        limit = ttk.Entry(opt, textvariable=self.limit, width=9)
        limit.grid(row=0, column=1, padx=6)
        ttk.Label(opt, text="minutes or h:mm (empty = no limit)").grid(row=0, column=2)
        awake = ttk.Checkbutton(opt, text="Keep PC awake", variable=self.awake)
        awake.grid(row=0, column=3, padx=(20, 0))

        self.meter = tk.Canvas(main, height=16, background="#222222", highlightthickness=0)
        self.meter.grid(sticky="ew")
        self.bar = self.meter.create_rectangle(0, 0, 0, 16, width=0, fill="#3fb950")
        ttk.Label(main, textvariable=self.stats, font=("Segoe UI", 11)).grid(sticky="w", pady=(6, 0))
        self.status_label = ttk.Label(main, textvariable=self.status, wraplength=560)
        self.status_label.grid(sticky="w", pady=(2, 8))

        buttons = ttk.Frame(main)
        buttons.grid(sticky="ew")
        self.start_btn = ttk.Button(buttons, text="Record", command=self.start)
        self.start_btn.grid(row=0, column=0, ipadx=12)
        self.stop_btn = ttk.Button(buttons, text="Stop", command=self.stop, state="disabled")
        self.stop_btn.grid(row=0, column=1, padx=6, ipadx=12)
        ttk.Button(buttons, text="Open folder", command=self.open_folder).grid(row=0, column=2)

        self.inputs = [r1, r2, out_entry, out_btn, limit, awake]

    # ---- settings and names -------------------------------------------------
    @staticmethod
    def load_settings():
        try:
            with open(SETTINGS, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_settings(self):
        self.saved.update(device=self.device.get(), format=self.fmt.get(),
                          quality=self.quality.get(), channels=self.channels.get(),
                          rate=self.rate.get(), awake=self.awake.get())
        try:
            os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
            with open(SETTINGS, "w", encoding="utf-8") as f:
                json.dump(self.saved, f, indent=2)
        except OSError:
            pass

    @staticmethod
    def default_dir():
        music = os.path.join(os.path.expanduser("~"), "Music")
        return music if os.path.isdir(music) else os.path.expanduser("~")

    def extension(self):
        return FORMATS[self.fmt.get()][0]

    def new_auto_name(self):
        """Suggest a fresh name, unless the user typed their own."""
        if self.output.get() and self.output.get() != self.auto_name:
            return
        if self.mode.get() == "file" and self.infile.get():
            stem = os.path.splitext(os.path.basename(self.infile.get()))[0] + " converted"
        else:
            stem = time.strftime("Recording %Y-%m-%d %H-%M-%S")
        base = os.path.join(self.saved["output_dir"], stem)
        path, n = base + self.extension(), 2
        while os.path.exists(path):
            path, n = "%s (%d)%s" % (base, n, self.extension()), n + 1
        self.auto_name = os.path.normpath(path)
        self.output.set(self.auto_name)

    # ---- events -------------------------------------------------------------
    def on_mode(self):
        device = self.mode.get() == "device"
        self.device_box.configure(state="readonly" if device else "disabled")
        self.refresh_btn.configure(state="normal" if device else "disabled")
        for w in (self.infile_box, self.infile_btn):
            w.configure(state="disabled" if device else "normal")
        self.start_btn.configure(text="Record" if device else "Convert")
        if self.auto_name:
            self.new_auto_name()

    def on_format(self):
        names = [name for name, _ in FORMATS[self.fmt.get()][1]]
        self.combos["Quality"].configure(values=names)
        if self.quality.get() not in names:
            self.quality.set(names[min(1, len(names) - 1)] if self.fmt.get() == "MP3" else names[0])
        self.combos["Sample rate"].configure(
            state="disabled" if self.fmt.get().startswith("Opus") else "readonly")
        path = self.output.get()
        if path:
            stem, ext = os.path.splitext(path)
            known = {f[0] for f in FORMATS.values()}
            was_auto = path == self.auto_name
            self.output.set((stem if ext.lower() in known else path) + self.extension())
            if was_auto:
                self.auto_name = self.output.get()

    def refresh_devices(self):
        if not self.ffmpeg:
            self.ffmpeg = find_ffmpeg()
        if not self.ffmpeg:
            self.status.set("ffmpeg was not found. Install it with: winget install Gyan.FFmpeg "
                            "- then press Refresh.")
            return
        self.status.set("Looking for sound devices...")
        self.refresh_btn.configure(state="disabled")

        def work():
            try:
                self.messages.put(("devices", list_devices(self.ffmpeg)))
            except (OSError, subprocess.SubprocessError) as e:
                self.messages.put(("device_error", str(e)))
        threading.Thread(target=work, daemon=True).start()

    def show_devices(self, devices):
        self.devices = dict(devices)
        names = list(self.devices)
        self.device_box.configure(values=names)
        if self.device.get() not in names:
            cable = [n for n in names if n.startswith("CABLE Output")]
            self.device.set((cable or names or [""])[0])
        self.status.set("Ready" if names else "No recording devices found.")

    def browse_input(self):
        path = filedialog.askopenfilename(title="Choose an audio or video file")
        if path:
            self.infile.set(os.path.normpath(path))
            self.new_auto_name()

    def browse_output(self):
        ext = self.extension()
        current = self.output.get()
        path = filedialog.asksaveasfilename(
            title="Save as", defaultextension=ext, filetypes=[(self.fmt.get(), "*" + ext)],
            initialdir=os.path.dirname(current) or self.saved["output_dir"],
            initialfile=os.path.basename(current), confirmoverwrite=False)
        if path:
            self.output.set(os.path.normpath(path))

    def open_folder(self):
        target = self.last_output
        if target and os.path.exists(target):
            subprocess.Popen('explorer /select,"%s"' % target)
        else:
            folder = os.path.dirname(self.output.get())
            if os.path.isdir(folder):
                os.startfile(folder)

    # ---- recording ----------------------------------------------------------
    def start(self):
        if self.job:
            return
        if not self.ffmpeg:
            self.refresh_devices()
            if not self.ffmpeg:
                return
        is_device = self.mode.get() == "device"
        if is_device:
            self.new_auto_name()  # timestamp = when Record was pressed
            source = self.devices.get(self.device.get())
            if not source:
                return self.complain("Choose a sound device first.")
        else:
            source = self.infile.get().strip()
            if not os.path.isfile(source):
                return self.complain("Choose a source file that exists.")
        output = self.output.get().strip()
        if not output:
            return self.complain("Choose an output file.")
        output = os.path.abspath(output)
        if os.path.splitext(output)[1].lower() != self.extension():
            output += self.extension()
        if not os.path.isdir(os.path.dirname(output)):
            return self.complain("The output folder does not exist:\n" + os.path.dirname(output))
        if not is_device and os.path.exists(output) and os.path.samefile(source, output):
            return self.complain("The output must be a different file from the source.")
        try:
            seconds = parse_limit(self.limit.get())
        except ValueError as e:
            return self.complain(str(e))
        if os.path.exists(output) and not messagebox.askyesno(
                APP, "This file already exists. Replace it?\n\n" + output, default="no"):
            return
        self.output.set(output)
        cmd = build_command(self.ffmpeg, source, is_device, output, self.fmt.get(),
                            self.quality.get(), self.channels.get(), self.rate.get(), seconds)
        try:
            self.job = Job(cmd)
        except OSError as e:
            return self.complain("Could not start ffmpeg:\n%s" % e)
        self.last_output = output
        self.saved["output_dir"] = os.path.dirname(output)
        self.save_settings()
        self.quiet_since = None
        keep_awake(self.awake.get())
        self.lock(True)
        self.status.set(("Recording to " if is_device else "Converting to ") + output)

    @staticmethod
    def complain(text):
        messagebox.showwarning(APP, text)

    def stop(self):
        if self.job:
            self.stop_btn.configure(state="disabled")
            self.status.set("Finishing the file...")
            self.job.stop()

    def lock(self, busy):
        for w in self.inputs + [self.infile_box, self.infile_btn, self.refresh_btn,
                                self.device_box] + list(self.combos.values()):
            w.configure(state="disabled" if busy else "normal")
        self.start_btn.configure(state="disabled" if busy else "normal")
        self.stop_btn.configure(state="normal" if busy else "disabled")
        if not busy:
            for box in self.combos.values():
                box.configure(state="readonly")
            self.on_mode()
            self.on_format()

    def tick(self):
        try:
            while True:
                kind, value = self.messages.get_nowait()
                if not self.job:
                    self.refresh_btn.configure(
                        state="normal" if self.mode.get() == "device" else "disabled")
                    if kind == "devices":
                        self.show_devices(value)
                    else:
                        self.status.set("Could not list devices: " + value)
        except queue.Empty:
            pass
        if self.job:
            self.update_job()
        self.root.after(100, self.tick)

    def update_job(self):
        job = self.job
        peak = job.take_peak()
        now = time.monotonic()
        self.level = max(peak if peak is not None else -90.0, self.level - 3, -90.0)
        self.draw_level(self.level)
        text = "%s     %s" % (human_time(job.seconds), human_size(job.size))
        try:
            free = shutil.disk_usage(os.path.dirname(self.last_output)).free
            if job.seconds > 5 and job.size:
                text += "     room for about %s more" % self.rough_time(
                    free / (job.size / job.seconds))
        except OSError:
            pass
        self.stats.set(text)
        if self.mode.get() == "device" and not job.stopping and peak is not None:
            if peak > SILENCE_DB:
                if self.quiet_since is not None and self.status.get().startswith("No sound"):
                    self.status.set("Recording to " + self.last_output)
                self.quiet_since = None
            elif self.quiet_since is None:
                self.quiet_since = now
            elif now - self.quiet_since > SILENCE_WARN_SECONDS:
                self.status.set("No sound is coming from this device. Still recording - "
                                "check the source if you expected audio.")
        if job.finished():
            self.finish()

    @staticmethod
    def rough_time(seconds):
        hours = seconds / 3600
        if hours >= 48:
            return "%d days" % (hours / 24)
        return "%d hours" % hours if hours >= 2 else "%d minutes" % (seconds / 60)

    def draw_level(self, db):
        width = self.meter.winfo_width() * max(0.0, min(1.0, (db + 60) / 60))
        self.meter.coords(self.bar, 0, 0, width, 16)
        self.meter.itemconfigure(
            self.bar, fill="#f85149" if db > -1 else "#d29922" if db > -9 else "#3fb950")

    def finish(self):
        job, self.job = self.job, None
        keep_awake(False)
        self.level = -90.0
        self.draw_level(self.level)
        self.lock(False)
        exists = os.path.exists(self.last_output)
        size = os.path.getsize(self.last_output) if exists else 0
        detail = "\n".join(job.errors[-4:])
        if job.killed:
            self.status.set("ffmpeg did not respond and was stopped. The end of the file may be "
                            "damaged: " + self.last_output)
        elif job.proc.returncode == 0 and size:
            self.stats.set("%s     %s" % (human_time(job.seconds), human_size(size)))
            self.status.set("Saved: " + self.last_output)
        else:
            self.status.set("ffmpeg stopped with an error. " + (
                "What was written so far is in " + self.last_output if size
                else "Nothing was saved."))
            if not self.closing:
                messagebox.showerror(APP, "ffmpeg stopped with an error:\n\n" +
                                     (detail or "exit code %s" % job.proc.returncode))
        if self.closing:
            self.root.destroy()

    def on_close(self):
        if self.job:
            if self.closing or not messagebox.askyesno(
                    APP, "Still working. Stop, save the file and close?"):
                return
            if self.job:  # it may have finished while the question was open
                self.closing = True
                self.stop()
                return
        self.save_settings()
        self.root.destroy()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    window = tk.Tk()
    App(window)
    window.mainloop()
