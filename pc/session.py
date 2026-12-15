"""
Shared PC-side streaming session, used by both the CLI (main.py) and the GUI (gui.py)
so protocol/session-loop changes only have to be made in one place.

Covers: the connect-handshake + ephemeral audio socket setup, UDPStream + JitterBuffer
wiring, the capture -> Opus encode -> send loop, control-command handling (media
keys, keepalive, bye), link reports in both directions and the send adaptation
they drive (link_quality.py), liveness-timeout detection, and periodic stats.
Callers (main.py/gui.py) supply on_status/on_stats callbacks so each can present that
information however it likes (print vs. a Tk status label) without duplicating the
loop itself.
"""

import collections
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

import codec
from audio_engine import NO_PLAYBACK, AudioCapture, WasapiLoopbackCapture, AudioPlayback, NullPlayback
from jitter_buffer import JitterBuffer
from latency_probe import LatencyProbe
from link_quality import MONO_BITRATES, STEREO_BITRATES, SendAdapter
from media_control import handle_control
from media_state import MediaPauser
from mic_agc import MicAgc
from pairing import ConnectClient, SessionResult
from priority import audio_thread
from protocol import (
    pack_control, unpack_control, pack_audio, unpack_audio, pack_report, unpack_report, LinkReport,
    CMD_KEEPALIVE, CMD_BYE, CMD_MEDIA, CMD_REPORT, DEFAULT_DSCP, MAX_REDUNDANCY, REPORT_INTERVAL_S,
)
from stream import UDPStream

_log = logging.getLogger(__name__)

# Neither audio direction is guaranteed continuous (push-to-talk, silent loopback),
# so liveness is tracked via a dedicated keepalive control packet sent
# independently of audio content — losing that for LIVENESS_TIMEOUT_S means the
# phone is gone.
KEEPALIVE_INTERVAL_S = 1.0
LIVENESS_TIMEOUT_S = 6.0
STATS_INTERVAL_S = 2.0

# When the link drops, whatever is playing on the PC is paused (media_state.py)
# instead of playing to nobody. If a session comes back within RESUME_WINDOW_S it is
# resumed; after that the pause is left alone (the user has likely moved on).
RESUME_WINDOW_S = 30.0
_link_paused_at: float | None = None
_media = MediaPauser()

# Only pause if PC audio was actually reaching the phone. "Playing" means
# the captured PCM had a sample above ACTIVE_PEAK within the last ACTIVE_WINDOW_S.
ACTIVE_PEAK = 100          # int16 units, about -50 dBFS
ACTIVE_WINDOW_S = 5.0

MEDIA_BITRATES = {1: MONO_BITRATES, 2: STEREO_BITRATES}   # PC -> phone, by channel count

# A gap this long between captured frames means capture stopped delivering (WASAPI
# loopback goes quiet while nothing plays): advance seq by the time that passed,
# so the phone sees a pause instead of a burst of network delay. Shorter gaps are
# ordinary callback jitter. The capture queue holds at most 80ms, so no capture
# path legitimately delivers in chunks this large.
SEQ_GAP_S = 0.1
_FRAME_S = codec.FRAME_MS / 1000.0

# Why stream_session() returned
END_STOPPED = "stopped"   # should_stop() became true (user disconnected on the PC)
END_BYE = "bye"           # the phone hung up deliberately
END_TIMEOUT = "timeout"   # link lost
END_ERROR = "error"       # audio device could not be opened


@dataclass
class SessionStats:
    sent: int            # PC -> phone frames
    phone_loss: float    #   loss the phone reports for them
    bitrate: int         #   current PC -> phone bitrate
    redundancy: int      #   earlier frames carried per packet
    received: int        # phone -> PC frames, and how they were played:
    recovered: int       #   restored from the redundant copy
    concealed: int       #   lost, concealed
    underruns: int
    late: int
    trimmed: int         # frames cut / inserted against clock drift
    stretched: int
    target_depth: int    # jitter buffer target, frames (x codec.FRAME_MS)
    decode_errors: int
    mic_loss: float      # phone -> PC packet loss we measure
    stalls: int          # phone -> PC underruns caused by the network


def _quietly(fn: Callable[[], None]) -> None:
    try:
        fn()
    except Exception as e:
        _log.warning("cleanup: %s failed: %s", getattr(fn, "__qualname__", fn), e)


def connect_once(
    client: ConnectClient,
    android_ip: str,
    pairing_port: int,
    identity_priv,
    display_name: str,
    media_channels: int = 2,
    timeout: float = 60.0,
    stop_event: threading.Event | None = None,
    dscp: int = DEFAULT_DSCP,
) -> tuple[SessionResult, int, socket.socket]:
    """Bind a fresh ephemeral audio socket and run the connect handshake.

    The audio socket is bound before the handshake so the port advertised to Android
    matches what UDPStream will actually listen on. Returns (session, our_stream_id,
    audio_sock) on success; closes audio_sock and re-raises on failure.

    dscp is the Wi-Fi priority for the audio packets, also sent to the phone. On
    Windows the mark set here is ignored unless a QoS policy marks the app's
    traffic (qos.py), whose value then applies; harmless otherwise.
    """
    our_stream_id = int.from_bytes(os.urandom(4), "big")
    audio_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        audio_sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, dscp << 2)
    except OSError:
        pass
    audio_sock.bind(("", 0))
    our_audio_port = audio_sock.getsockname()[1]
    try:
        session = client.connect(
            android_ip, pairing_port, identity_priv, our_audio_port, our_stream_id,
            display_name, media_channels=media_channels, timeout=timeout, stop_event=stop_event,
            dscp=dscp,
        )
    except BaseException:
        audio_sock.close()
        raise
    return session, our_stream_id, audio_sock


def stream_session(*args, **kwargs) -> str:
    """_stream_session() with the calling thread at audio priority while it runs."""
    with audio_thread():
        return _stream_session(*args, **kwargs)


def _stream_session(
    android_ip: str,
    session: SessionResult,
    our_stream_id: int,
    capture_backend: str,
    capture_device,
    playback_device,
    audio_sock: socket.socket,
    should_stop: Callable[[], bool],
    on_status: Callable[[str], None],
    on_stats: Callable[[SessionStats], None],
    media_channels: int = 2,
    mic_agc: bool = True,
    exclusive_playback: bool = False,
    latency_test: threading.Event | None = None,
) -> str:
    """Run one connected streaming session until should_stop(), a BYE from the
    phone, or the link drops. Returns one of the END_* reasons.

    mic_agc levels the phone's mic audio (mic_agc.py); exclusive_playback opens a
    WASAPI playback device in exclusive mode; setting latency_test (from any
    thread) runs one acoustic round-trip test (latency_probe.py).

    audio_sock ownership transfers to the UDPStream created here; stream.stop() (in
    the finally block) closes it.
    """
    last_recv = time.monotonic()
    bye_received = False
    media_wanted = True    # False while the phone is in Mic-only mode (CMD_MEDIA)
    adapter = SendAdapter(MEDIA_BITRATES[media_channels])
    reports: "collections.deque[LinkReport]" = collections.deque(maxlen=8)  # recv thread -> session loop

    try:
        encoder = codec.Encoder(channels=media_channels, bitrate=adapter.bitrate)
        jitter = JitterBuffer(codec.Decoder(channels=codec.MIC_CHANNELS))
    except Exception as e:
        on_status(f"Opus error: {e}")
        audio_sock.close()
        return END_ERROR

    def on_audio(payload: bytes) -> None:
        nonlocal last_recv
        parsed = unpack_audio(payload)
        if parsed is None:
            return
        last_recv = time.monotonic()
        seq, frames = parsed
        jitter.push(seq, frames[0], frames[1:])

    def on_control(ctrl_bytes: bytes) -> None:
        nonlocal last_recv, bye_received, media_wanted
        last_recv = time.monotonic()
        cmd, val = unpack_control(ctrl_bytes)
        if cmd == CMD_BYE:
            bye_received = True
        elif cmd == CMD_MEDIA:
            media_wanted = val != 0
        elif cmd == CMD_REPORT:
            # Applied on the session loop: the encoder isn't safe to reconfigure mid-encode.
            report = unpack_report(ctrl_bytes)
            if report is not None:
                reports.append(report)
        elif cmd != CMD_KEEPALIVE:
            handle_control(cmd, val)

    stream = UDPStream(
        send_key=session.send_key,
        recv_key=session.recv_key,
        our_stream_id=our_stream_id,
        their_stream_id=session.android_stream_id,
        on_audio=on_audio,
        on_control=on_control,
        sock=audio_sock,
    )
    stream.set_peer(android_ip, session.android_audio_port)

    if capture_backend == "wasapi":
        capture = WasapiLoopbackCapture(device=capture_device, channels=media_channels, on_change=on_status)
    else:
        capture = AudioCapture(device=capture_device, channels=media_channels)
    probe = LatencyProbe(media_channels, time.monotonic)
    agc = MicAgc() if mic_agc else None

    def pull_mic() -> bytes:
        pcm = jitter.pop_pcm()
        probe.incoming(pcm)
        return agc.process(pcm) if agc else pcm

    if playback_device == NO_PLAYBACK:
        playback = NullPlayback(pull_mic)
    else:
        playback = AudioPlayback(pull_fn=pull_mic, device=playback_device, exclusive=exclusive_playback)

    try:
        stream.start()
        capture.start()
        playback.start()
    except Exception as e:
        on_status(f"Audio device error: {e}")
        _quietly(capture.stop)
        _quietly(playback.stop)
        stream.send_control(pack_control(CMD_BYE))
        _quietly(stream.stop)
        encoder.close()
        return END_ERROR

    # Link restored shortly after we paused the PC's media: resume it.
    global _link_paused_at
    paused_at, _link_paused_at = _link_paused_at, None
    if paused_at is not None and time.monotonic() - paused_at <= RESUME_WINDOW_S:
        _media.resume()
    else:
        _media.forget()

    sent_count = 0
    seq = 0
    history: "collections.deque[bytes]" = collections.deque(maxlen=MAX_REDUNDANCY)  # frames seq-1, seq-2, ...
    last_frame_at: float | None = None
    captured_at = float("-inf")     # last time capture delivered a frame
    silence_due = 0.0
    silence = bytes(codec.frame_bytes(media_channels))
    last_stats = time.monotonic()
    last_keepalive = time.monotonic()
    last_report = time.monotonic()
    reported = (0, 0, 0)          # jitter late / concealed / stalls at the previous report
    mic_loss = 0.0
    last_active = float("-inf")   # last time the captured PC audio was non-silent
    reason = END_STOPPED

    def stats() -> SessionStats:
        return SessionStats(
            sent=sent_count, phone_loss=adapter.peer_loss, bitrate=adapter.bitrate,
            redundancy=adapter.redundancy, received=jitter.received, recovered=jitter.recovered,
            concealed=jitter.concealed, underruns=jitter.underruns, late=jitter.late,
            trimmed=jitter.trimmed, stretched=jitter.stretched, target_depth=jitter.target_depth,
            decode_errors=jitter.decode_errors, mic_loss=mic_loss, stalls=jitter.stalls,
        )

    try:
        while not should_stop():
            pcm = capture.read(timeout=0.005 if probe.active else 0.02)
            if pcm:
                captured_at = time.monotonic()
            elif probe.active and media_wanted:
                # The PC is playing nothing, so loopback delivers nothing: carry the
                # latency test's clicks on silence, at the real-time rate.
                idle = time.monotonic()
                if idle - captured_at > SEQ_GAP_S and idle >= silence_due:
                    pcm = silence
                    silence_due = max(silence_due + _FRAME_S, idle - SEQ_GAP_S)
            if pcm and not media_wanted:
                # The phone isn't playing: send nothing, but count the frame slot, so this
                # looks like a pause (a seq jump) when it wants audio again.
                seq += 1
                last_frame_at = captured_at
                history.clear()
            elif pcm:
                got_at = time.monotonic()
                if np.abs(np.frombuffer(pcm, dtype=np.int16)).max(initial=0) > ACTIVE_PEAK:
                    last_active = got_at
                if last_frame_at is not None and got_at - last_frame_at > SEQ_GAP_S:
                    # Capture paused: those frame slots passed with nothing sent.
                    seq += round((got_at - last_frame_at) / _FRAME_S) - 1
                    history.clear()   # the frames before this one were never sent
                last_frame_at = got_at
                pcm = probe.outgoing(pcm)
                try:
                    opus = encoder.encode(pcm)
                    stream.send_audio(pack_audio(seq, [opus, *list(history)[:adapter.redundancy]]))
                    history.appendleft(opus)
                    sent_count += 1
                except Exception as e:
                    history.clear()
                    on_status(f"Encode error: {e}")
                seq += 1

            while reports:
                bitrate, hint = adapter.bitrate, adapter.loss_hint
                adapter.on_report(reports.popleft())
                if adapter.bitrate != bitrate:
                    encoder.set_bitrate(adapter.bitrate)
                    _log.info("PC -> phone bitrate %d kbps (phone reports %.1f%% loss)",
                              adapter.bitrate // 1000, adapter.peer_loss * 100)
                if adapter.loss_hint != hint:
                    encoder.set_loss_hint(adapter.loss_hint)

            now = time.monotonic()

            if now - last_report >= REPORT_INTERVAL_S:
                last_report = now
                mic_loss, burst = stream.meter.snapshot()
                late, concealed, stalls = jitter.late, jitter.concealed, jitter.stalls
                stream.send_control(pack_report(LinkReport(
                    loss_permille=round(mic_loss * 1000), max_burst=burst,
                    stalls=stalls - reported[2], late=late - reported[0],
                    concealed=concealed - reported[1], target_ms=jitter.target_depth * codec.FRAME_MS,
                )))
                reported = (late, concealed, stalls)

            if latency_test is not None and latency_test.is_set() and not probe.active:
                latency_test.clear()
                if media_wanted:
                    probe.start()
                    on_status("Latency test running — phone on loudspeaker, hold Talk…")
                else:
                    on_status("Latency test: switch the phone to Headset mode first")
            result = probe.poll()
            if result:
                if probe.last_ms is not None:
                    result += (f" (incl. {jitter.target_depth * codec.FRAME_MS} ms PC jitter buffer); "
                               f"PC output adds {playback.output_latency * 1000:.0f} ms")
                _log.info(result)
                on_status(result)

            if bye_received:
                reason = END_BYE
                on_status("Phone disconnected")
                break

            # Sent regardless of audio activity — this is what lets a silent-but-alive
            # peer be told apart from one that actually dropped off.
            if now - last_keepalive >= KEEPALIVE_INTERVAL_S:
                last_keepalive = now
                stream.send_control(pack_control(CMD_KEEPALIVE))

            if now - last_recv > LIVENESS_TIMEOUT_S:
                reason = END_TIMEOUT
                on_status("Connection lost — reconnecting…")
                if now - last_active <= ACTIVE_WINDOW_S:
                    _media.pause()
                    _link_paused_at = now
                break

            if now - last_stats >= STATS_INTERVAL_S:
                last_stats = now
                on_stats(stats())
    finally:
        if reason == END_STOPPED:
            # First, as a device that was unplugged may take seconds to stop. UDP: send a
            # few copies so a single lost packet doesn't leave the phone waiting out its
            # liveness timeout.
            for _ in range(3):
                stream.send_control(pack_control(CMD_BYE))
        # Each step on its own: a device may fail to stop, which must not keep the socket open.
        _quietly(capture.stop)
        _quietly(playback.stop)
        _quietly(stream.stop)
        encoder.close()
        s = stats()
        _log.info("session ended (%s): %s", reason, s)
        if reason != END_BYE:  # "Phone disconnected" already reported, keep it visible
            on_status(
                f"Disconnected. (sent={s.sent} received={s.received} recovered={s.recovered} "
                f"concealed={s.concealed} underruns={s.underruns} late={s.late})"
            )
    return reason
