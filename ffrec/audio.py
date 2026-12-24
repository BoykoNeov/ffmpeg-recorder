"""Sound capture through Windows' own audio API (WASAPI), using only ctypes.

Speakers are captured in "loopback" mode, which records whatever they are playing.
Everything is delivered as 32-bit float stereo; Windows converts it for us.
"""
import ctypes
import threading
import time
import uuid
from collections import namedtuple
from ctypes import (POINTER, WINFUNCTYPE, Structure, byref, c_float, c_int, c_int64, c_long, c_uint16,
                    c_uint32, c_uint64, c_void_p, c_wchar_p)

FRAME_BYTES = 8  # stereo, 32-bit float
RENDER, CAPTURE = 0, 1
MAX_BUFFER_SECONDS = 120  # only reached if the disk or ffmpeg hangs

Device = namedtuple("Device", "id name loopback default")


class AudioError(Exception):
    pass


class GUID(Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]

    def __init__(self, text):
        super().__init__((ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le))


class WaveFormat(Structure):
    _pack_ = 1
    _fields_ = [("tag", c_uint16), ("channels", c_uint16), ("rate", c_uint32),
                ("bytes_per_second", c_uint32), ("block", c_uint16), ("bits", c_uint16),
                ("extra", c_uint16)]


class PropertyKey(Structure):
    _fields_ = [("guid", GUID), ("pid", c_uint32)]


class PropVariant(Structure):
    _fields_ = [("vt", c_uint16), ("reserved", c_uint16 * 3), ("text", c_void_p),
                ("more", c_void_p)]


CLSID_ENUMERATOR = GUID("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_ENUMERATOR = GUID("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_AUDIO_CLIENT = GUID("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
IID_VOLUME = GUID("5CDF2C82-841E-4546-9722-0CF74078229A")
IID_CAPTURE_CLIENT = GUID("C8ADBD64-E71E-48A0-A4DE-185C395CD317")
FRIENDLY_NAME = PropertyKey(GUID("A45C254E-DF1C-4EFD-8020-67D146A850E0"), 14)

ole32 = ctypes.WinDLL("ole32")
ole32.CoInitializeEx.argtypes = [c_void_p, c_uint32]
ole32.CoCreateInstance.argtypes = [c_void_p, c_void_p, c_uint32, c_void_p, c_void_p]
ole32.CoTaskMemFree.argtypes = [c_void_p]
ole32.CoTaskMemFree.restype = None
ole32.PropVariantClear.argtypes = [c_void_p]


ERRORS = {0x88890004: "The device was disconnected or changed.",
          0x8889000A: "The device is in use by another program.",
          0x80070490: "The device is not connected.",
          0x80070005: "Windows blocked access. Check Settings > Privacy > Microphone."}


def check(result, what):
    if result < 0:
        if result & 0xFFFFFFFF in ERRORS:
            raise AudioError(ERRORS[result & 0xFFFFFFFF])
        raise AudioError("%s failed (0x%08X)" % (what, result & 0xFFFFFFFF))


class Com:
    """A COM pointer whose methods are called by their position in the interface."""

    def __init__(self):
        self.ptr = c_void_p()

    def call(self, index, what, types, *args):
        table = ctypes.cast(self.ptr, POINTER(POINTER(c_void_p)))[0]
        method = WINFUNCTYPE(c_long, c_void_p, *types)(table[index])
        result = method(self.ptr, *args)
        check(result, what)
        return result

    def release(self):
        if self.ptr:
            table = ctypes.cast(self.ptr, POINTER(POINTER(c_void_p)))[0]
            WINFUNCTYPE(c_uint32, c_void_p)(table[2])(self.ptr)
            self.ptr = c_void_p()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class ComThread:
    """COM must be started and stopped on every thread that uses it."""

    def __enter__(self):
        self.ok = ole32.CoInitializeEx(None, 0) >= 0

    def __exit__(self, *exc):
        if self.ok:
            ole32.CoUninitialize()


def _enumerator():
    com = Com()
    check(ole32.CoCreateInstance(byref(CLSID_ENUMERATOR), None, 23, byref(IID_ENUMERATOR),
                                 byref(com.ptr)), "Opening Windows audio")
    return com


def _device_id(device):
    text = c_void_p()
    device.call(5, "GetId", [c_void_p], byref(text))
    value = ctypes.wstring_at(text)
    ole32.CoTaskMemFree(text)
    return value


def _device_name(device):
    with Com() as store:
        device.call(4, "OpenPropertyStore", [c_uint32, c_void_p], 0, byref(store.ptr))
        value = PropVariant()
        store.call(5, "GetValue", [c_void_p, c_void_p], byref(FRIENDLY_NAME), byref(value))
        name = ctypes.wstring_at(value.text) if value.vt == 31 and value.text else "Unknown device"
        ole32.PropVariantClear(byref(value))
        return name


def list_devices():
    """Speakers (recorded as loopback) first, then microphones and other inputs."""
    found = []
    with ComThread(), _enumerator() as enum:
        for flow in (RENDER, CAPTURE):
            default = None
            with Com() as device:
                try:
                    enum.call(4, "GetDefaultAudioEndpoint", [c_int, c_int, c_void_p],
                              flow, 0, byref(device.ptr))
                    default = _device_id(device)
                except AudioError:
                    pass  # no device of this kind
            with Com() as items:
                enum.call(3, "EnumAudioEndpoints", [c_int, c_uint32, c_void_p],
                          flow, 1, byref(items.ptr))
                count = c_uint32()
                items.call(3, "GetCount", [c_void_p], byref(count))
                for i in range(count.value):
                    with Com() as device:
                        items.call(4, "Item", [c_uint32, c_void_p], i, byref(device.ptr))
                        ident = _device_id(device)
                        found.append(Device(ident, _device_name(device), flow == RENDER,
                                            ident == default))
    return sorted(found, key=lambda d: (not d.loopback, not d.default, d.name))


def _open_client(enum, device_id):
    with Com() as device:
        enum.call(5, "GetDevice", [c_wchar_p, c_void_p], device_id, byref(device.ptr))
        client = Com()
        device.call(3, "Activate", [c_void_p, c_uint32, c_void_p, c_void_p],
                    byref(IID_AUDIO_CLIENT), 23, None, byref(client.ptr))
        return client


def native_format(device_id):
    """(sample rate, channels) the device is set to in Windows."""
    with ComThread(), _enumerator() as enum, _open_client(enum, device_id) as client:
        pointer = c_void_p()
        client.call(8, "GetMixFormat", [c_void_p], byref(pointer))
        fmt = ctypes.cast(pointer, POINTER(WaveFormat))[0]
        result = fmt.rate, fmt.channels
        ole32.CoTaskMemFree(pointer)
        return result


def volume(device_id):
    """The device's Windows volume in percent; 0 if muted."""
    with ComThread(), _enumerator() as enum, Com() as device, Com() as control:
        enum.call(5, "GetDevice", [c_wchar_p, c_void_p], device_id, byref(device.ptr))
        device.call(3, "Activate", [c_void_p, c_uint32, c_void_p, c_void_p], byref(IID_VOLUME),
                    23, None, byref(control.ptr))
        level, muted = c_float(), c_int()
        control.call(9, "GetMasterVolumeLevelScalar", [c_void_p], byref(level))
        control.call(15, "GetMute", [c_void_p], byref(muted))
        return 0 if muted.value else round(level.value * 100)


class Source(threading.Thread):
    """Captures one device into a buffer. Lost devices are retried; gaps become silence."""

    def __init__(self, device, rate):
        super().__init__(daemon=True)
        self.device, self.rate = device, rate
        self.buffer = bytearray()
        self.lock = threading.Lock()
        self.error = None
        self.opened = threading.Event()
        self.stopping = threading.Event()
        self.filled = None  # time up to which the buffer has been filled

    def available(self):
        return len(self.buffer) // FRAME_BYTES

    def take(self, frames):
        size = frames * FRAME_BYTES
        with self.lock:
            data = bytes(self.buffer[:size])
            del self.buffer[:size]
        return data

    def stop(self):
        self.stopping.set()

    def _add(self, data, now):
        with self.lock:
            self.buffer += data
            extra = len(self.buffer) - MAX_BUFFER_SECONDS * self.rate * FRAME_BYTES
            if extra > 0:
                del self.buffer[:extra - extra % FRAME_BYTES]
        self.filled = now

    def _received(self, data, now):
        """Add sound; first restore any silence that loopback skipped just before it."""
        if self.device.loopback:
            missing = now - self.filled - len(data) / FRAME_BYTES / self.rate
            if missing > 0.03:
                data = bytes(int(missing * self.rate) * FRAME_BYTES) + data
        self._add(data, now)

    def _fill_gap(self, now, limit):
        # Loopback delivers nothing at all while nothing plays. Only real gaps are filled, so
        # small differences between the device's clock and ours never cut into the sound.
        missing = now - self.filled
        if missing > limit:
            self._add(bytes(int(missing * self.rate) * FRAME_BYTES), now)

    def run(self):
        self.filled = time.perf_counter()
        with ComThread():
            while not self.stopping.is_set():
                try:
                    self._capture()
                except (AudioError, OSError) as e:
                    self.error = str(e)
                    retry = time.perf_counter() + 1
                    while time.perf_counter() < retry and not self.stopping.wait(0.05):
                        self._fill_gap(time.perf_counter(), 0.15)

    def _capture(self):
        with _enumerator() as enum, _open_client(enum, self.device.id) as client, \
                Com() as capture:
            fmt = WaveFormat(3, 2, self.rate, self.rate * FRAME_BYTES, FRAME_BYTES, 32, 0)
            # let Windows convert to our format; loopback for speakers
            flags = 0x80000000 | 0x08000000 | (0x00020000 if self.device.loopback else 0)
            client.call(3, "Initialize", [c_int, c_uint32, c_int64, c_int64, c_void_p, c_void_p],
                        0, flags, 10000000, 0, byref(fmt), None)
            client.call(14, "GetService", [c_void_p, c_void_p], byref(IID_CAPTURE_CLIENT),
                        byref(capture.ptr))
            client.call(10, "Start", [])
            self.error = None
            self.opened.set()
            # a microphone always delivers, so only a long pause means that it is stuck
            gap = 0.15 if self.device.loopback else 1.0
            data, frames, bits = c_void_p(), c_uint32(), c_uint32()
            pos, clock = c_uint64(), c_uint64()
            while not self.stopping.wait(0.01):
                packets = []
                while True:
                    capture.call(5, "GetNextPacketSize", [c_void_p], byref(frames))
                    if not frames.value:
                        break
                    capture.call(3, "GetBuffer", [c_void_p] * 5, byref(data), byref(frames),
                                 byref(bits), byref(pos), byref(clock))
                    size = frames.value * FRAME_BYTES
                    packets.append(bytes(size) if bits.value & 2
                                   else ctypes.string_at(data, size))
                    capture.call(4, "ReleaseBuffer", [c_uint32], frames.value)
                now = time.perf_counter()
                if packets:
                    self._received(b"".join(packets), now)
                else:
                    self._fill_gap(now, gap)
            client.call(11, "Stop", [])
