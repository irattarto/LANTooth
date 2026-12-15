"""
Connect handshake for LANTooth PC (client role) — Bluetooth-style numeric
comparison on first pairing, automatic afterwards (protocol v6).

Both devices have a persistent X25519 identity key. PC is the initiator:

  CONNECT_REQ:     identity_pub(32) + commitment(32) + pc_audio_port(2) +
                   pc_stream_id(4) + protocol_version(1) + name_len(1) + name +
                   media_channels(1) + dscp(1)    commitment = SHA256(tag || pc_ephemeral_pub)
  CONNECT_PENDING: phone_identity_pub(32) + phone_ephemeral_pub(32)
                   (phone is waiting for its user to accept an unknown PC)
  CONNECT_REVEAL:  pc_ephemeral_pub(32)  (sent after PENDING; opens the commitment)
  CONNECT_ACCEPT:  phone_ephemeral_pub(32) + phone_audio_port(2) +
                   phone_stream_id(4) + phone_identity_pub(32)
  CONNECT_REJECT:  reason(1B) + phone_protocol_version(1B)
                   [+ phone_ephemeral_pub(32) + HMAC(confirm_key, transcript)  for a user reject]
  CONNECT_CONFIRM: pc_ephemeral_pub(32) + HMAC(confirm_key, transcript)  (several copies)
  CONNECT_READY:   phone_ephemeral_pub(32) + HMAC(confirm_key, transcript)  (phone's proof)
  CONNECT_UNKNOWN: pc_ephemeral_pub(32) + HMAC(confirm_key, transcript)  (phone must re-pair)
  CONNECT_CANCEL:  pc_ephemeral_pub(32) + HMAC(confirm_key, transcript)  (user declined the code)

The PC commits to its ephemeral key before it sees the phone's and reveals it
only afterwards. Without that, a man-in-the-middle could pick its keys after
seeing the honest side's and grind ~10^8 candidates until both devices show the
same 8-digit code; with it, each pairing attempt is a single 1-in-10^8 guess.

If the phone's identity is not pinned on this PC yet, an 8-digit code derived
from all four public keys is shown here and on the phone; the user confirms they
match and the PC pins the phone's identity. From then on the phone is
recognised automatically, and anyone else answering at its IP is refused.

Session keys come from four DH results (see crypto.derive_session_keys), so only
the real phone and the real PC can derive them. Each side starts the session only
after a valid proof from the other (CONFIRM to the phone, READY to the PC), so
neither a replayed CONNECT_REQ nor a spoofed CONNECT_ACCEPT can occupy a peer.
Cancel and user-reject are authenticated the same way, so nobody else on the LAN
can abort a pairing; a version-mismatch reject (which can't be) only ends the
attempt if the phone gives no other answer within MISMATCH_GRACE_S.
The handshake itself carries nothing secret, so it travels as plaintext UDP.
"""


import hmac
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable

from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey, X25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from crypto import (derive_session_keys, confirm_mac, ready_mac, unknown_mac, cancel_mac, reject_mac,
                    commitment, pairing_code, format_code, SessionKeys)
from phones import PhoneTrustStore
from protocol import (
    CONNECT_REQ, CONNECT_PENDING, CONNECT_REVEAL, CONNECT_ACCEPT, CONNECT_REJECT,
    CONNECT_CONFIRM, CONNECT_READY, CONNECT_UNKNOWN, CONNECT_CANCEL,
    PROTOCOL_VERSION, REJECT_REASON_USER, REJECT_REASON_VERSION_MISMATCH, DEFAULT_DSCP,
    is_oversized,
)

RESEND_INTERVAL_S = 2.0
CONFIRM_COPIES = 5          # UDP: a few copies so one lost datagram can't stall the session
CONFIRM_SPACING_S = 0.05
MAX_PENDING_SESSIONS = 8    # offers answered with CONFIRM that still await the phone's READY
MISMATCH_GRACE_S = 5.0      # an unauthenticated version-mismatch reject counts only if nothing else answers
_POLL_S = 0.25  # how quickly a stop request is noticed


class ConnectCancelled(Exception):
    """connect() was aborted via its stop_event."""


class PairingRejected(RuntimeError):
    """A person said no, on either device. Callers must not retry by themselves: each
    retry would put a new pairing request on the phone's screen."""


@dataclass
class SessionResult:
    send_key: bytes        # PC -> phone
    recv_key: bytes        # phone -> PC
    android_audio_port: int
    android_stream_id: int


def _raw(pub) -> bytes:
    return pub.public_bytes(Encoding.Raw, PublicFormat.Raw)


def _derive(identity_priv, eph_priv, pc_id: bytes, pc_eph: bytes, ph_id: bytes, ph_eph: bytes) -> SessionKeys | None:
    """Session keys with the phone keys (ph_id, ph_eph), or None for an invalid / low-order key."""
    try:
        ph_eph_key = X25519PublicKey.from_public_bytes(ph_eph)
        ph_id_key = X25519PublicKey.from_public_bytes(ph_id)
        return derive_session_keys(
            eph_priv.exchange(ph_eph_key), identity_priv.exchange(ph_eph_key),
            eph_priv.exchange(ph_id_key), identity_priv.exchange(ph_id_key),
            pc_id, pc_eph, ph_id, ph_eph,
        )
    except ValueError:
        return None


class ConnectClient:
    """Handles the client-side connect handshake (PC → Android).

    `confirm(code)` is called (from the connecting thread) when an unpinned phone
    must be verified; it returns True if the user says the code matches the one
    on the phone. It may raise ConnectCancelled.
    """

    def __init__(self, trust: PhoneTrustStore | None = None,
                 confirm: Callable[[str], bool] | None = None):
        self._trust = trust if trust is not None else PhoneTrustStore()
        self._confirm = confirm

    def forget_all_phones(self) -> None:
        """Un-pin every phone: each must be paired again with the code on both devices."""
        self._trust.forget_all()

    def _ensure_pinned(self, sock, addr, keys, pc_id, pc_eph, ph_id, ph_eph, force: bool = False) -> None:
        # `force`: the phone answered PENDING, i.e. it does not know this PC and is
        # showing a code — compare it even if we still have the phone pinned (it was
        # re-paired or "forgot" us), otherwise the phone shows a code we never ask about.
        if self._trust.is_pinned(ph_id) and not force:
            return
        code = pairing_code(pc_id, pc_eph, ph_id, ph_eph)
        if self._confirm is None or not self._confirm(format_code(code)):
            try:
                sock.sendto(CONNECT_CANCEL + pc_eph + cancel_mac(keys, pc_id, pc_eph, ph_id, ph_eph), addr)
            except OSError:
                pass
            raise PairingRejected("Pairing declined — the codes did not match")
        self._trust.pin(ph_id)

    def connect(
        self,
        host: str,
        port: int,
        identity_priv: X25519PrivateKey,
        our_audio_port: int,
        our_stream_id: int,
        display_name: str,
        media_channels: int = 2,
        timeout: float = 60.0,
        stop_event: threading.Event | None = None,
        dscp: int = DEFAULT_DSCP,
    ) -> SessionResult:
        """
        Send CONNECT_REQ, resending every ~2s, until Android accepts, rejects,
        `timeout` seconds elapse, or stop_event is set. Raises RuntimeError on
        reject/timeout/declined pairing and ConnectCancelled on stop.
        """
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(_POLL_S)
        try:
            addr = (host, port)

            pc_id = _raw(identity_priv.public_key())
            eph_priv = X25519PrivateKey.generate()
            pc_eph = _raw(eph_priv.public_key())

            name_bytes = display_name.encode("utf-8")[:64]
            req = (
                CONNECT_REQ
                + pc_id
                + commitment(pc_eph)
                + struct.pack("!HIBB", our_audio_port, our_stream_id, PROTOCOL_VERSION, len(name_bytes))
                + name_bytes
                + struct.pack("!BB", media_channels, dscp)
            )

            # ph_eph -> (keys, ph_id, android port, android stream id) for every offer we
            # answered with CONFIRM; a READY proof from the real phone completes one.
            offers: dict[bytes, tuple] = {}
            confirmed: set[bytes] = set()   # (phone id || phone eph) pairs whose code the user already approved
            # phone eph -> (keys, phone id) from PENDING: what an authenticated user reject is checked against
            prompted: dict[bytes, tuple[SessionKeys, bytes]] = {}
            mismatch: tuple[int, float] | None = None   # (phone's version, when it said so)

            def mismatch_error(their_version: int) -> RuntimeError:
                return RuntimeError(
                    f"Version mismatch: this PC speaks protocol v{PROTOCOL_VERSION}, "
                    f"phone speaks v{their_version} — rebuild/reinstall both PC and "
                    f"Android from the same version and try again."
                )

            deadline = time.monotonic() + timeout
            next_send = 0.0
            while (now := time.monotonic()) < deadline:
                if stop_event is not None and stop_event.is_set():
                    raise ConnectCancelled()
                if mismatch is not None and now - mismatch[1] >= MISMATCH_GRACE_S:
                    raise mismatch_error(mismatch[0])
                if now >= next_send:
                    sock.sendto(req, addr)
                    next_send = now + RESEND_INTERVAL_S
                try:
                    data, src = sock.recvfrom(256)
                except socket.timeout:
                    continue
                except ConnectionResetError:
                    # Windows reports an ICMP port-unreachable (app not running
                    # yet) as a reset on the next recv — just keep resending.
                    continue
                except OSError as e:
                    if is_oversized(e):
                        continue
                    raise
                if src[0] != host:
                    continue

                if data.startswith(CONNECT_REJECT):
                    body = data[len(CONNECT_REJECT):]
                    if len(body) >= 2 and body[0] == REJECT_REASON_VERSION_MISMATCH:
                        # Unauthenticated: believed only if the phone says nothing else.
                        if mismatch is None:
                            mismatch = (body[1], now)
                        continue
                    if len(body) >= 66 and body[0] == REJECT_REASON_USER:
                        entry = prompted.get(body[2:34])
                        if entry is not None and hmac.compare_digest(
                                body[34:66], reject_mac(entry[0], pc_id, pc_eph, entry[1], body[2:34])):
                            raise PairingRejected("Connection rejected on the phone")
                    continue  # unauthenticated: anyone on the LAN could have sent it

                if data.startswith((CONNECT_PENDING, CONNECT_ACCEPT, CONNECT_READY)):
                    mismatch = None   # the phone speaks our version after all

                if data.startswith(CONNECT_PENDING):
                    body = data[len(CONNECT_PENDING):]
                    if len(body) < 64:
                        continue
                    ph_id, ph_eph_raw = body[:32], body[32:64]
                    keys = _derive(identity_priv, eph_priv, pc_id, pc_eph, ph_id, ph_eph_raw)
                    if keys is None:
                        continue  # bad / low-order key from a spoofed packet
                    # Open the commitment now that the phone's keys are known.
                    sock.sendto(CONNECT_REVEAL + pc_eph, addr)
                    if body[:64] not in confirmed:     # the phone resends PENDING with every REQ
                        if len(prompted) >= MAX_PENDING_SESSIONS:
                            prompted.pop(next(iter(prompted)))
                        prompted[ph_eph_raw] = (keys, ph_id)
                        self._ensure_pinned(sock, addr, keys, pc_id, pc_eph, ph_id, ph_eph_raw, force=True)
                        confirmed.add(body[:64])
                    # The user may have taken a while over the code dialog.
                    deadline = max(deadline, time.monotonic() + timeout)
                    continue

                if data.startswith(CONNECT_ACCEPT):
                    body = data[len(CONNECT_ACCEPT):]
                    if len(body) < 70:
                        continue
                    ph_eph_raw = body[:32]
                    android_audio_port, android_stream_id = struct.unpack_from("!HI", body, 32)
                    ph_id = body[38:70]
                    keys = _derive(identity_priv, eph_priv, pc_id, pc_eph, ph_id, ph_eph_raw)
                    if keys is None:
                        continue  # bad / low-order key from a spoofed packet
                    if not self._trust.is_pinned(ph_id):
                        # The phone is auto-accepting us but we don't know it (we forgot it, or
                        # it was paired elsewhere). There is no code on the phone to compare, so
                        # tell it, authenticated, to forget us and re-pair; its PENDING reply
                        # then brings up the code on both sides.
                        sock.sendto(CONNECT_UNKNOWN + pc_eph + unknown_mac(keys, pc_id, pc_eph, ph_id, ph_eph_raw), addr)
                        continue

                    # Not a session yet: only the phone's READY proof makes it one, so a
                    # spoofed ACCEPT just adds an offer that never completes.
                    repeat = ph_eph_raw in offers
                    if not repeat:
                        if len(offers) >= MAX_PENDING_SESSIONS:
                            offers.pop(next(iter(offers)))
                        offers[ph_eph_raw] = (keys, ph_id, android_audio_port, android_stream_id)
                    confirm = CONNECT_CONFIRM + pc_eph + confirm_mac(keys, pc_id, pc_eph, ph_id, ph_eph_raw)
                    for _ in range(1 if repeat else CONFIRM_COPIES):
                        sock.sendto(confirm, addr)
                        time.sleep(CONFIRM_SPACING_S)
                    continue

                if data.startswith(CONNECT_READY):
                    body = data[len(CONNECT_READY):]
                    if len(body) < 64:
                        continue
                    offer = offers.get(body[:32])
                    if offer is None:
                        continue
                    keys, ph_id, android_audio_port, android_stream_id = offer
                    if not hmac.compare_digest(body[32:64], ready_mac(keys, pc_id, pc_eph, ph_id, body[:32])):
                        continue
                    return SessionResult(keys.pc_to_phone, keys.phone_to_pc,
                                         android_audio_port, android_stream_id)

            if mismatch is not None:
                raise mismatch_error(mismatch[0])
            raise RuntimeError("Timed out waiting for you to accept the connection on Android")
        finally:
            sock.close()
