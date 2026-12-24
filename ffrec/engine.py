"""The recording engine: sources -> mix -> pause and silence gate -> encoder(s).

It counts audio frames instead of watching the clock, so limits and splits are exact.
"""
import math
import operator
import threading
import time
from array import array
from collections import deque

from .audio import FRAME_BYTES

QUIET = -120.0


def peak_db(samples):
    peak = max(max(samples), -min(samples)) if samples else 0
    return 20 * math.log10(peak) if peak > 1e-6 else QUIET


class Recorder(threading.Thread):
    """Records until stopped. Without open_encoder it only measures the level."""

    HOLD = 2.0      # seconds of silence kept before skipping starts
    PRE_ROLL = 0.5  # seconds kept from before the sound returned
    BACKLOG = 0.3   # how far two sources may drift apart before being nudged together

    def __init__(self, sources, rate, open_encoder=None, limit=None, split=None,
                 wait_for_sound=False, skip_silence=False, threshold=-50.0):
        super().__init__(daemon=True)
        self.sources, self.rate, self.open_encoder = sources, rate, open_encoder
        self.limit = int(limit * rate) if limit else None
        self.split = int(split * rate) if split else None
        self.skip_silence, self.threshold = skip_silence, threshold
        self.gate_open = not wait_for_sound
        self.pre_roll = deque()
        self.pre_frames = 0
        self.quiet_frames = 0
        self.paused = False
        self.peak = None
        self.frames = 0        # frames written in total
        self.part_frames = 0   # frames written to the current file
        self.encoder = None
        self.encoders = []
        self.error = None
        self.full = False
        self.stopping = threading.Event()
        self.done = threading.Event()

    # ---- control, called from the window ------------------------------------
    def open_sources(self, timeout=4):
        """Start capturing; raise if a device cannot be opened, instead of recording silence."""
        for source in self.sources:
            source.start()
        end = time.monotonic() + timeout
        for source in self.sources:
            while not source.opened.wait(0.02):
                if source.error or time.monotonic() > end:
                    for s in self.sources:
                        s.stop()
                    raise OSError("%s: %s" % (source.device.name,
                                              source.error or "the device did not respond."))

    def stop(self):
        self.stopping.set()

    def take_peak(self):
        peak, self.peak = self.peak, None
        return peak

    @property
    def seconds(self):
        return self.frames / self.rate

    @property
    def size(self):
        return sum(e.size for e in self.encoders)

    @property
    def device_error(self):
        return next((s.error for s in self.sources if s.error), None)

    # ---- the work -----------------------------------------------------------
    def run(self):
        try:
            while not self.stopping.is_set() and not self.full:
                if not self.step():
                    self.stopping.wait(0.03)
            for source in self.sources:
                source.stop()
            for source in self.sources:
                source.join(2)
            while not self.full and self.step():
                pass
        except Exception as e:  # whatever happens, finish the file and tell the user
            self.error = str(e) or type(e).__name__
        finally:
            for source in self.sources:
                source.stop()
            if self.encoder:
                self.encoder.close()
            for encoder in self.encoders:
                encoder.wait()
                if encoder.error and not self.error:
                    self.error = encoder.error
            self.done.set()

    def step(self):
        """Process up to 0.1 s of sound. Returns False when there is nothing to do yet."""
        waiting = [s.available() for s in self.sources]
        count = min(min(waiting), self.rate // 10)
        if not count:
            return False
        mixed = None
        for source, ready in zip(self.sources, waiting):
            excess = ready - min(waiting)
            if excess > self.rate:
                source.take(excess)  # far behind, e.g. after a device was reconnected
            elif excess > self.BACKLOG * self.rate:
                # clocks drift: drop single samples (0.05%), which is inaudible
                source.take(max(1, count // 2000))
            samples = array("f", source.take(count))
            mixed = samples if mixed is None else array("f", map(operator.add, mixed, samples))
        level = peak_db(mixed)
        self.peak = level if self.peak is None else max(self.peak, level)
        if self.open_encoder and not self.paused:
            self._gate(mixed.tobytes(), count, level > self.threshold)
        return True

    def _gate(self, data, count, loud):
        if self.gate_open:
            self._write(data)
            self.quiet_frames = 0 if loud else self.quiet_frames + count
            if self.skip_silence and self.quiet_frames > self.HOLD * self.rate:
                self.gate_open = False
            return
        self.pre_roll.append(data)
        self.pre_frames += count
        if loud:
            self.gate_open, self.quiet_frames = True, 0
            for block in self.pre_roll:
                self._write(block)
            self.pre_roll.clear()
            self.pre_frames = 0
            return
        while self.pre_frames - len(self.pre_roll[0]) // FRAME_BYTES >= self.PRE_ROLL * self.rate:
            self.pre_frames -= len(self.pre_roll.popleft()) // FRAME_BYTES

    def _write(self, data):
        while data and not self.full:
            room = len(data) // FRAME_BYTES
            if self.limit:
                room = min(room, self.limit - self.frames)
            if self.split:
                room = min(room, self.split - self.part_frames)
            if not self.encoder:
                self.encoder = self.open_encoder(len(self.encoders) + 1)
                self.encoders.append(self.encoder)
            self.encoder.write(data[:room * FRAME_BYTES])
            data = data[room * FRAME_BYTES:]
            self.frames += room
            self.part_frames += room
            if self.split and self.part_frames >= self.split:
                self.encoder.close()
                self.encoder, self.part_frames = None, 0
            if self.limit and self.frames >= self.limit:
                self.full = True
