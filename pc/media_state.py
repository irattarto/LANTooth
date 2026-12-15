"""Pause the PC's media when the link drops and resume it when it comes back.

Uses the Windows media controls (the same source as the volume flyout), which know
whether something is playing: only a player that was playing is paused, and only
that player is resumed, if it is still paused. If the API is unavailable, falls
back to the play/pause media key, a blind toggle.
"""

import logging
import threading

from media_control import handle_control
from protocol import CMD_PLAY_PAUSE

_log = logging.getLogger(__name__)

try:
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as _Manager,
        GlobalSystemMediaTransportControlsSessionPlaybackStatus as _Status,
    )
    AVAILABLE = True
except ImportError:
    AVAILABLE = False

_TIMEOUT_S = 2.0   # a hung player must not hold up the session


def _sessions():
    return list(_Manager.request_async().get().get_sessions())


class MediaPauser:
    def __init__(self, sessions=_sessions, toggle=lambda: handle_control(CMD_PLAY_PAUSE), available=AVAILABLE):
        self._sessions = sessions
        self._toggle = toggle
        self._available = available
        self._paused: list[str] = []     # app ids we paused
        self._toggled = False

    def _run(self, fn) -> None:
        def guarded():
            try:
                fn()
            except Exception as e:     # WinRT errors are OSErrors, but players misbehave in many ways
                _log.warning("media control failed: %s", e)
        t = threading.Thread(target=guarded, daemon=True, name="lantooth-media")
        t.start()
        t.join(_TIMEOUT_S)

    def pause(self) -> None:
        """Pause whatever is playing, remembering it for resume()."""
        self._paused, self._toggled = [], False
        if not self._available:
            self._toggle()
            self._toggled = True
            return
        paused = self._paused

        def work():
            for s in self._sessions():
                if s.get_playback_info().playback_status == _Status.PLAYING and s.try_pause_async().get():
                    paused.append(s.source_app_user_model_id)
        self._run(work)
        _log.info("link lost; paused %s", paused or "nothing")

    def resume(self) -> None:
        """Resume what pause() paused, unless the user already did."""
        paused, self._paused = self._paused, []
        if self._toggled:
            self._toggled = False
            self._toggle()
        if not paused:
            return

        def work():
            for s in self._sessions():
                if (s.source_app_user_model_id in paused
                        and s.get_playback_info().playback_status == _Status.PAUSED):
                    s.try_play_async().get()
        self._run(work)
        _log.info("link restored; resumed %s", paused)

    def forget(self) -> None:
        self._paused, self._toggled = [], False
