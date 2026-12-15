import logging
import queue
import re
import threading
import time

import numpy as np
import sounddevice as sd
import soxr

from codec import SAMPLE_RATE, FRAME_MS, FRAME_SAMPLES
from default_output import default_output_id

_log = logging.getLogger(__name__)

_SOFT_CLIP_THRESHOLD = 0.9  # fraction of full scale where saturation begins

# Capture -> encoder hand-off depth. The session loop drains this every few ms,
# so it only fills if encoding stalls; keep it short so a stall can't turn into
# permanently queued latency (80ms worst case).
_CAPTURE_QUEUE_FRAMES = 80 // FRAME_MS

_WDM_KS = "Windows WDM-KS"
_WASAPI = "Windows WASAPI"

try:
    import pyaudiowpatch as _pyaudio
    WASAPI_AVAILABLE = True
except ImportError:
    WASAPI_AVAILABLE = False


def hostapi_name(device_index: int | None) -> str:
    """PortAudio host API name ("MME", "Windows WASAPI", "Windows WDM-KS", ...) of a sounddevice index."""
    if device_index is None:
        return ""
    try:
        return sd.query_hostapis(sd.query_devices(device_index)["hostapi"])["name"]
    except Exception:
        return ""


def wasapi_default_output() -> int | None:
    """sounddevice index of the default output device's WASAPI entry. PortAudio's
    global default is usually the MME entry, which buffers tens of ms more."""
    try:
        for api in sd.query_hostapis():
            if api["name"] == _WASAPI and api["default_output_device"] >= 0:
                return int(api["default_output_device"])
    except Exception:
        pass
    return None


def hostapi_rank(device_index: int | None) -> int:
    """Sort key preferring the lowest-latency host API: WASAPI, then the rest."""
    return {_WASAPI: 0, "Windows DirectSound": 1, "MME": 2}.get(hostapi_name(device_index), 3)


def is_wdm_ks(device_index: int | None) -> bool:
    # WDM-KS opens the device in exclusive kernel-streaming mode, requiring an
    # exact native-format match — it fails outright for our fixed 48kHz mono
    # stream on many devices (PortAudioError -9999). The MME/DirectSound/WASAPI
    # entries for the same physical device convert formats automatically.
    return hostapi_name(device_index) == _WDM_KS


def _soft_clip(x: np.ndarray, threshold: float = _SOFT_CLIP_THRESHOLD) -> np.ndarray:
    """Smoothly saturate samples beyond `threshold` (on a +-1.0 scale) instead of
    hard-clipping them flat, so loud transients compress instead of squaring off
    into audible digital distortion. WASAPI loopback captures the post-volume mix
    bus, which legitimately exceeds +-1.0 when loud sources sum together.
    """
    mag = np.abs(x)
    over = mag > threshold
    if not np.any(over):
        return x
    excess = (mag - threshold) / (1.0 - threshold)
    saturated = threshold + (1.0 - threshold) * np.tanh(excess)
    return np.where(over, np.sign(x) * saturated, x)


_MINUS_3DB = 0.7071


def _to_stereo(pcm: np.ndarray) -> np.ndarray:
    """(frames, native_ch) -> (frames, 2). >2 channels use the usual ITU-style
    downmix: centre and surrounds folded in at -3dB, LFE (index 3) dropped. A
    plain mean over all 6/8 channels would make 5.1/7.1 loopback quiet and bury
    dialogue (which lives in the centre channel)."""
    n = pcm.shape[1]
    if n == 1:
        return np.repeat(pcm, 2, axis=1)
    if n == 2:
        return pcm
    left = pcm[:, 0].copy()
    right = pcm[:, 1].copy()
    centre = _MINUS_3DB * pcm[:, 2]
    left += centre
    right += centre
    for ch in range(4, n):  # BL, BR[, SL, SR] — even index left, odd right
        if ch % 2 == 0:
            left += _MINUS_3DB * pcm[:, ch]
        else:
            right += _MINUS_3DB * pcm[:, ch]
    return np.stack([left, right], axis=1)


def _downmix(pcm: np.ndarray, out_channels: int) -> np.ndarray:
    """(frames, native_ch) float32 -> (frames,) for mono or (frames, 2) for stereo."""
    if out_channels == 1:
        if pcm.shape[1] == 1:
            return pcm[:, 0]
        return _to_stereo(pcm).mean(axis=1)
    return _to_stereo(pcm)


def _put_drop_oldest(q: "queue.Queue[bytes]", item: bytes) -> None:
    """Enqueue, discarding the oldest frame if full — fresh audio is worth more
    than stale audio, and dropping the newest would keep the queue (and so the
    latency) pinned at maximum."""
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(item)
        except queue.Full:
            pass


class _FrameChunker:
    """Resample arbitrary-sized capture blocks to SAMPLE_RATE and cut them into
    exact FRAME_SAMPLES int16 frames.

    soxr.ResampleStream keeps filter state across calls, so consecutive capture
    blocks are resampled as one continuous signal — no per-block phase jumps,
    edge clicks or rate drift (all of which the old per-block np.interp + box
    filter had).
    """

    def __init__(self, native_sr: int, channels: int, q: "queue.Queue[bytes]"):
        self._channels = channels
        self._rs = (
            soxr.ResampleStream(native_sr, SAMPLE_RATE, channels, dtype="float32", quality="HQ")
            if native_sr != SAMPLE_RATE else None
        )
        self._frame_bytes = FRAME_SAMPLES * 2 * channels
        self._buf = bytearray()
        self._q = q

    def push(self, block: np.ndarray) -> None:
        x = np.ascontiguousarray(block, dtype=np.float32)
        if self._rs is not None:
            x = self._rs.resample_chunk(x)
            if x.size == 0:
                return
        pcm = np.clip(_soft_clip(x) * 32767.0, -32768, 32767).astype(np.int16)
        self._buf.extend(pcm.tobytes())
        fb = self._frame_bytes
        while len(self._buf) >= fb:
            chunk = bytes(self._buf[:fb])
            del self._buf[:fb]
            _put_drop_oldest(self._q, chunk)


class AudioCapture:
    """Captures audio from a sounddevice input device into a queue of raw PCM frames."""

    def __init__(self, device=None, channels: int = 1):
        self._device = device
        self._channels = channels
        self._q: queue.Queue[bytes] = queue.Queue(maxsize=_CAPTURE_QUEUE_FRAMES)
        self._stream: sd.InputStream | None = None

    def start(self) -> None:
        dev_info = sd.query_devices(self._device, "input")
        native_ch = max(1, int(dev_info["max_input_channels"]))
        native_sr = int(dev_info["default_samplerate"])

        # WDM-KS loopback at exactly the hardware clock rate (48000 Hz) phase-locks
        # capture to playback — force 44100 Hz there so PortAudio's ASRC decouples
        # the clocks. Every other host API captures at its native rate, avoiding a
        # pointless 48k -> 44.1k -> 48k double resample.
        capture_sr = native_sr
        if native_sr == SAMPLE_RATE and is_wdm_ks(dev_info.get("index", self._device)):
            capture_sr = 44100
        print(f"  Capture: {dev_info['name']!r}  {native_sr} Hz native → {capture_sr} Hz  {native_ch} ch")

        chunker = _FrameChunker(capture_sr, self._channels, self._q)
        out_ch = self._channels

        def _cb(indata, frames, time_info, status):
            chunker.push(_downmix(indata, out_ch))

        self._stream = sd.InputStream(
            samplerate=capture_sr,
            channels=native_ch,
            dtype='float32',
            blocksize=0,
            device=self._device,
            latency="low",
            callback=_cb,
        )
        self._stream.start()

    def stop(self) -> None:
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None

    def read(self, timeout: float = 0.05) -> bytes | None:
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None


# PyAudio() and terminate() share one device list per process; it is only read again
# once every instance is gone. Keep those steps from interleaving between threads.
_pa_lock = threading.Lock()

_WATCH_INTERVAL_S = 1.0


def _without_number(name: str) -> str:
    """"Speakers (2- USB Audio)" -> "Speakers (USB Audio)": Windows may renumber a replugged device."""
    return re.sub(r"\((\d+)- ", "(", name)


def find_by_name(name: str, names: list[str]) -> int | None:
    """Position of device `name` in `names`: the exact name, else the only one that
    differs just by the number Windows adds."""
    if name in names:
        return names.index(name)
    similar = [i for i, n in enumerate(names) if _without_number(n) == _without_number(name)]
    return similar[0] if len(similar) == 1 else None


class WasapiLoopbackCapture:
    """Captures system audio via WASAPI loopback (bypasses WDM-KS entirely).

    device is the loopback device's name, or its index, or None for whatever
    Windows' default output is: then capture moves along when the default changes.
    Either way a device that disappears is reopened when it is back. Meanwhile read()
    returns nothing, like when the PC is silent. on_change(text) reports such moves.
    """

    def __init__(self, device: str | int | None = None, channels: int = 1, on_change=lambda text: None):
        self._device = device
        self._channels = channels
        self._on_change = on_change
        self._q: queue.Queue[bytes] = queue.Queue(maxsize=_CAPTURE_QUEUE_FRAMES)
        self._pa = None
        self._stream = None
        self._output_id: str | None = None
        self._stop = threading.Event()
        self._watcher: threading.Thread | None = None

    def start(self) -> None:
        self._open()
        self._watcher = threading.Thread(target=self._watch, daemon=True, name="lantooth-loopback")
        self._watcher.start()

    def _find_device(self) -> dict:
        # PyAudioWPatch exposes loopback devices as regular input devices via
        # get_loopback_device_info_generator().
        if isinstance(self._device, int):
            return self._pa.get_device_info_by_index(self._device)
        loopbacks = list(self._pa.get_loopback_device_info_generator())
        if self._device is None:
            wasapi_info = self._pa.get_host_api_info_by_type(_pyaudio.paWASAPI)
            if wasapi_info["defaultOutputDevice"] < 0:
                raise RuntimeError("Windows has no output device")
            default_out = self._pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
            for lb in loopbacks:
                if default_out["name"] in lb["name"]:
                    return lb
            raise RuntimeError("No WASAPI loopback device found for default output")
        i = find_by_name(self._device, [lb["name"] for lb in loopbacks])
        if i is None:
            raise RuntimeError(f"“{_base_name(self._device)}” is not connected")
        return loopbacks[i]

    def _open(self) -> str | None:
        """Open the stream with a fresh device list; returns the device's name (None: stopped meanwhile)."""
        with _pa_lock:
            if self._stop.is_set():   # stop() gave up waiting for the watcher: nobody would close this
                return None
            self._output_id = default_output_id()
            try:
                self._pa = _pyaudio.PyAudio()
                dev_info = self._find_device()
                native_sr = int(dev_info["defaultSampleRate"])
                native_ch = max(1, int(dev_info["maxInputChannels"]))
                print(f"  Capture (WASAPI loopback): {dev_info['name']!r}  {native_sr} Hz  {native_ch} ch")

                chunker = _FrameChunker(native_sr, self._channels, self._q)
                out_ch = self._channels

                def _cb(in_data, frame_count, time_info, status):
                    pcm = np.frombuffer(in_data, dtype=np.float32).reshape(-1, native_ch)
                    chunker.push(_downmix(pcm, out_ch))
                    return (None, _pyaudio.paContinue)

                # No as_loopback= needed — loopback devices are regular input devices in
                # PyAudioWPatch. One Opus frame's worth of audio per callback at the
                # device's native rate.
                self._stream = self._pa.open(
                    format=_pyaudio.paFloat32,
                    channels=native_ch,
                    rate=native_sr,
                    frames_per_buffer=native_sr * FRAME_MS // 1000,
                    input=True,
                    input_device_index=int(dev_info["index"]),
                    stream_callback=_cb,
                )
                self._stream.start_stream()
            except Exception:
                self._close()
                raise
            if isinstance(self._device, int):
                self._device = dev_info["name"]   # the index may mean another device next time
            return _base_name(dev_info["name"])

    def _close(self) -> None:
        """Caller holds _pa_lock. A device that was unplugged may refuse any of these."""
        stream, self._stream = self._stream, None
        pa, self._pa = self._pa, None
        for step in (stream and stream.stop_stream, stream and stream.close, pa and pa.terminate):
            try:
                if step:
                    step()
            except Exception as e:
                _log.info("closing the loopback capture: %s", e)

    def _watch(self) -> None:
        waiting = False
        while not self._stop.wait(_WATCH_INTERVAL_S):
            try:
                if self._stream is not None:
                    moved = self._device is None and default_output_id() != self._output_id
                    if not moved and self._stream.is_active():
                        continue
                    with _pa_lock:
                        self._close()
                name = self._open()
                if name is None:
                    return
                waiting = False
                _log.info("capture moved to %s", name)
                self._on_change(f"Connected — now sending the sound of {name}")
            except Exception as e:
                if not waiting:      # say it once, keep trying
                    waiting = True
                    _log.warning("loopback capture lost: %s", e)
                    self._on_change(f"Connected, but no PC sound: {e}. Waiting for it…")

    def stop(self) -> None:
        self._stop.set()
        if self._watcher is not None:
            self._watcher.join(timeout=5.0)
            self._watcher = None
        with _pa_lock:
            self._close()

    def read(self, timeout: float = 0.05) -> bytes | None:
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None


class AudioPlayback:
    """Pulls one mono PCM frame from `pull_fn()` per audio-clock tick and plays it.

    Pull-based rather than queue-drain: the JitterBuffer (see jitter_buffer.py)
    owns loss concealment/pacing, and this class's job is just to ask it for
    a frame exactly when the output device's callback needs one.

    device=None plays on the default output's WASAPI entry rather than
    PortAudio's default (MME). On WASAPI devices the stream is opened in shared
    mode with automatic format conversion, or — with exclusive=True — in
    exclusive mode, which bypasses the Windows mixer for the lowest latency but
    locks the device for other apps; it falls back to shared if the device
    refuses. The mono signal is duplicated onto both channels of a stereo
    device (exclusive mode needs the device's native channel count).
    """

    def __init__(self, pull_fn, device=None, exclusive: bool = False):
        self._pull_fn = pull_fn
        self._device = device
        self._exclusive = exclusive
        self._stream: sd.OutputStream | None = None
        self._cb_error_logged = False

    @property
    def output_latency(self) -> float:
        """Seconds of buffering in the output stream (0 when not running)."""
        return float(self._stream.latency) if self._stream else 0.0

    def start(self) -> None:
        def _cb(outdata, frames, time_info, status):
            # An exception escaping a PortAudio callback aborts the stream for the
            # rest of the session with no visible error — output silence instead.
            try:
                pcm = np.frombuffer(self._pull_fn(), dtype=np.int16)
                if pcm.size == frames:
                    outdata[:] = pcm[:, None]
                else:
                    outdata.fill(0)
            except Exception:
                outdata.fill(0)
                if not self._cb_error_logged:
                    self._cb_error_logged = True
                    _log.exception("playback callback failed; outputting silence")

        device = self._device if self._device is not None else wasapi_default_output()
        attempts = []
        if hostapi_name(device) == _WASAPI:
            if self._exclusive:
                attempts.append((device, sd.WasapiSettings(exclusive=True), "WASAPI exclusive"))
            attempts.append((device, sd.WasapiSettings(auto_convert=True), "WASAPI shared"))
        else:
            attempts.append((device, None, hostapi_name(device) or "default"))
        if self._device is None:
            attempts.append((None, None, "system default"))

        last_error: Exception | None = None
        for dev, extra, label in attempts:
            try:
                channels = 1
                if dev is not None:
                    channels = max(1, min(2, int(sd.query_devices(dev)["max_output_channels"])))
                stream = sd.OutputStream(
                    samplerate=SAMPLE_RATE,
                    channels=channels,
                    dtype="int16",
                    blocksize=FRAME_SAMPLES,
                    device=dev,
                    latency="low",
                    extra_settings=extra,
                    callback=_cb,
                )
                stream.start()
            except Exception as e:
                _log.info("playback: %s open failed (%s)", label, e)
                last_error = e
                continue
            self._stream = stream
            print(f"  Playback: {label}, {stream.latency * 1000:.0f} ms output latency")
            return
        raise last_error or RuntimeError("no playback device")

    def stop(self) -> None:
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None


NO_PLAYBACK = -1   # playback device: take the mic audio but play it nowhere


class NullPlayback:
    """Stands in for AudioPlayback when the phone mic should not be played: keeps
    pulling at the real-time rate so the jitter buffer and its reports stay normal."""

    output_latency = 0.0

    def __init__(self, pull_fn):
        self._pull_fn = pull_fn
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="lantooth-null-out")
        self._thread.start()

    def _run(self) -> None:
        due = time.monotonic()
        while not self._stop.is_set():
            self._pull_fn()
            due += FRAME_MS / 1000.0
            wait = due - time.monotonic()
            if wait > 0:
                self._stop.wait(wait)
            elif wait < -1.0:      # the PC slept
                due = time.monotonic()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


def _base_name(name: str) -> str:
    for suffix in (" [WASAPI loopback]", " [Loopback]"):
        name = name.removesuffix(suffix)
    return name.strip()


def default_output_name() -> str:
    device = wasapi_default_output()
    return sd.query_devices(device)["name"] if device is not None else ""


def same_output(loopback_name: str, playback_name: str) -> bool:
    """Whether a loopback source records the output the phone mic plays on, which sends
    the user's voice back to the phone. MME cuts names at 31 characters."""
    a, b = _base_name(loopback_name), _base_name(playback_name)
    return bool(a and b) and (a == b or (min(len(a), len(b)) >= 31 and (a.startswith(b) or b.startswith(a))))


_LOOPBACK_TAG = " [WASAPI loopback]"


def capture_target(option: tuple[str, int | None, str, bool]) -> tuple[str, str | int | None]:
    """(backend, device) to capture an entry of list_capture_options(). Loopback sources go
    by name: their index changes whenever a device is added or removed."""
    backend, idx, label, _ = option
    return (backend, label.removesuffix(_LOOPBACK_TAG)) if backend == "wasapi" and idx is not None else (backend, idx)


def refresh_devices() -> None:
    """Make PortAudio look for devices again. Closes every sounddevice stream, so only
    while nothing is playing."""
    sd._terminate()
    sd._initialize()


_SYSAUDIO_HINTS = ("stereo mix", "what u hear", "wave out mix", "loopback")


def list_capture_options() -> list[tuple[str, int | None, str, bool]]:
    """Return capture sources as (backend, index, display_name, is_sysaudio).

    backend is "sd" (sounddevice) or "wasapi" (WASAPI loopback via PyAudioWPatch).
    For "wasapi" entries, index is the WASAPI *output* device to loop back.
    """
    options: list[tuple[str, int | None, str, bool]] = []

    for i, dev in enumerate(sd.query_devices()):
        if dev["max_input_channels"] > 0:
            is_sys = any(h in dev["name"].lower() for h in _SYSAUDIO_HINTS)
            label = f"{dev['name']} [system audio]" if is_sys else dev["name"]
            options.append(("sd", i, label, is_sys))

    if WASAPI_AVAILABLE:
        try:
            with _pa_lock:
                pa = _pyaudio.PyAudio()
                try:
                    for lb in pa.get_loopback_device_info_generator():
                        options.append(("wasapi", int(lb["index"]), f"{lb['name']}{_LOOPBACK_TAG}", True))
                finally:
                    pa.terminate()
        except Exception as e:
            print(f"  Warning: WASAPI loopback enumeration failed: {e}")

    return options


_VIRTUAL_CABLE_HINTS = ("cable input", "voicemeeter", "virtual cable", "vb-audio")


def list_playback_options() -> list[tuple[int, str, bool]]:
    """Return (index, name, is_virtual_cable) for devices with output channels —
    for playing back the Android mic audio.

    is_virtual_cable flags devices from virtual-audio-cable software (VB-CABLE,
    VoiceMeeter, ...): playing into one of these makes the phone's mic usable as
    a real Windows microphone in other apps (Discord/Zoom/games), by selecting
    the cable's matching *recording* device as the mic there. A real
    speaker/headphone device here only lets you monitor (hear) the phone's mic,
    it can't be picked as a mic by other applications — Windows doesn't let a
    plain application register itself as a new microphone.
    """
    options = []
    for i, dev in enumerate(sd.query_devices()):
        if dev["max_output_channels"] > 0:
            is_cable = any(h in dev["name"].lower() for h in _VIRTUAL_CABLE_HINTS)
            options.append((i, dev["name"], is_cable))
    return options


def list_devices() -> str:
    return str(sd.query_devices())
