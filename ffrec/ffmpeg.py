"""Everything that runs ffmpeg: encoding, converting, trimming and waveform pictures."""
import ctypes
import glob
import os
import re
import shutil
import subprocess
import sys
import threading

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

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
CHANNELS = {"Same as source": None, "Mono": "mono", "Stereo": "stereo"}
RATES = {"Same as source": None, "44100 Hz": 44100, "48000 Hz": 48000}
BOOSTS = {"None": 0, "+3 dB": 3, "+6 dB": 6, "+10 dB": 10, "+20 dB": 20}


def find_ffmpeg():
    """Next to the app, then PATH, then where winget puts it (PATH may be stale)."""
    here = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False)
                                           else os.path.dirname(__file__)))
    beside = os.path.join(here, "ffmpeg.exe")
    if os.path.isfile(beside):
        return beside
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


def unique_path(path, taken=()):
    """The path itself, or 'name (2).ext' and so on if it exists or is in taken."""
    stem, ext = os.path.splitext(path)
    used = {os.path.normcase(t) for t in taken}
    n = 2
    while os.path.exists(path) or os.path.normcase(path) in used:
        path, n = "%s (%d)%s" % (stem, n, ext), n + 1
    return path


class Quality:
    """The chosen format and sound improvements, as ffmpeg arguments."""

    def __init__(self, fmt="MP3", quality="High - 192 kbps", channels="Same as source",
                 rate="Same as source", boost="None", normalize=False, denoise=False):
        self.fmt, self.quality, self.channels, self.rate = fmt, quality, channels, rate
        self.boost, self.normalize, self.denoise = boost, normalize, denoise

    @property
    def extension(self):
        return FORMATS[self.fmt][0]

    def args(self, mixed=False, mono=False):
        filters = []
        layout = CHANNELS[self.channels] or ("mono" if mono else None)
        if layout:
            # rematrix_maxval=1 stops the mono mix from getting louder and clipping
            filters.append("aresample=out_chlayout=%s:rematrix_maxval=1" % layout)
        if self.denoise:
            filters.append("afftdn=nr=20:nf=-40")
        if BOOSTS[self.boost]:
            filters.append("volume=%ddB" % BOOSTS[self.boost])
        if self.normalize:
            filters.append("dynaudnorm=f=500:g=15:p=0.9:m=10:b=1")
        if mixed or self.normalize or BOOSTS[self.boost]:
            filters.append("alimiter=limit=0.95:level=0")
        args = ["-af", ",".join(filters)] if filters else []
        # Opus always works at 48 kHz and rejects 44100
        if RATES[self.rate] and not self.fmt.startswith("Opus"):
            args += ["-ar", str(RATES[self.rate])]
        # flush_packets: write continuously, so a crash loses little
        return args + dict(FORMATS[self.fmt][1])[self.quality] + ["-flush_packets", "1"]


def tag_args(title="", artist=""):
    args = []
    for key, value in (("title", title), ("artist", artist)):
        if value.strip():
            args += ["-metadata", "%s=%s" % (key, value.strip())]
    return args


class Process:
    """ffmpeg with its progress and error messages collected in the background."""

    def __init__(self, ffmpeg, args, output):
        self.output = output
        self.seconds, self.size, self.messages = 0.0, 0, []
        self.error = None
        self.proc = subprocess.Popen(
            [ffmpeg, "-hide_banner", "-nostats", "-loglevel", "warning", "-progress", "pipe:1",
             "-y"] + args + [output],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=NO_WINDOW)
        self.threads = [threading.Thread(target=t, daemon=True)
                        for t in (self._read_progress, self._read_messages)]
        for t in self.threads:
            t.start()

    def _read_progress(self):
        for raw in self.proc.stdout:
            key, _, value = raw.decode("ascii", "replace").strip().partition("=")
            if key == "out_time_us" and value.lstrip("-").isdigit():
                self.seconds = max(0.0, int(value) / 1e6)
            elif key == "total_size" and value.isdigit():
                self.size = int(value)

    def _read_messages(self):
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line and "Guessed Channel Layout" not in line:
                self.messages = (self.messages + [line])[-20:]

    def _finish(self):
        for t in self.threads:
            t.join(5)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass
        if self.proc.returncode and not self.error:
            self.error = "\n".join(self.messages[-4:]) or \
                "ffmpeg stopped with code %s." % self.proc.returncode


class Encoder(Process):
    """Takes raw sound on its input. If this app dies, the input ends and ffmpeg still
    completes the file, so it is deliberately not tied to the app."""

    def __init__(self, ffmpeg, rate, args, output):
        super().__init__(ffmpeg, ["-f", "f32le", "-ar", str(rate), "-ac", "2", "-i", "pipe:0"]
                         + args, output)

    def write(self, data):
        try:
            self.proc.stdin.write(data)
        except OSError:
            self.wait()
            raise OSError(self.error or "ffmpeg stopped unexpectedly.")

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def wait(self, timeout=60):
        self.close()
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            self.error = "ffmpeg did not respond, so the end of the file may be damaged."
        self._finish()


class Conversion(Process):
    """Converts a file. It is stopped if the app exits."""

    def __init__(self, ffmpeg, source, args, output):
        super().__init__(ffmpeg, ["-i", source, "-vn"] + args, output)
        self.handle = kill_with_app(self.proc)
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        self.proc.kill()

    def finished(self):
        if self.proc.poll() is None:
            return False
        self._finish()
        return True


def kill_with_app(proc):
    """Put ffmpeg in a Windows job object that ends it when this app exits.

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


def run(ffmpeg, args, timeout=None):
    """Run ffmpeg to the end; returns (exit code, output, messages)."""
    result = subprocess.run([ffmpeg, "-hide_banner", "-nostats"] + args,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, creationflags=NO_WINDOW, timeout=timeout)
    return result.returncode, result.stdout, result.stderr.decode("utf-8", "replace")


def duration(ffmpeg, path):
    """Length in seconds, or None if ffmpeg cannot tell."""
    match = re.search(r"Duration: (\d+):(\d+):(\d+\.?\d*)", run(ffmpeg, ["-i", path], 30)[2])
    if not match:
        return None
    return int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))


def waveform(ffmpeg, path, width, height):
    """A PNG picture of the sound, as bytes."""
    code, data, text = run(ffmpeg, [
        "-loglevel", "error", "-i", path, "-filter_complex",
        "[0:a:0]aresample=8000,showwavespic=s=%dx%d:split_channels=0:colors=0x3fb950"
        % (width, height), "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1"])
    if code or not data:
        raise OSError(text.strip()[-300:] or "The file could not be read.")
    return data


def trim(ffmpeg, source, start, end, output):
    """Save part of a file as a new file, without losing quality."""
    lossless = os.path.splitext(source)[1].lower() == ".flac"
    code, _, text = run(ffmpeg, [
        "-loglevel", "error", "-n", "-ss", "%.3f" % start, "-i", source,
        "-t", "%.3f" % (end - start), "-map", "0:a:0", "-c:a", "flac" if lossless else "copy",
        output])
    if code:
        raise OSError(text.strip()[-300:] or "ffmpeg stopped with code %s." % code)
