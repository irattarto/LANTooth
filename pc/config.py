"""Persisted settings (shared by GUI and CLI) — remembered phone IPs, audio
devices and stream options."""

import json
import logging
import os
import tempfile

from appdata import app_data_dir
from protocol import DEFAULT_DSCP, DSCP_VALUES

_log = logging.getLogger(__name__)

CONFIG_PATH = os.path.join(app_data_dir(), "gui_config.json")

MAX_REMEMBERED_IPS = 10

_DEFAULTS = {
    "android_ip": "",       # last phone connected to (auto-connect target on GUI start)
    "recent_ips": [],       # phones successfully connected to, most recent first
    "capture_device_name": "",
    "playback_device_name": "",
    "stereo": True,
    "mic_agc": True,            # level the phone mic (mic_agc.py)
    "wasapi_exclusive": False,  # exclusive-mode WASAPI playback of the phone mic
    "dscp": DEFAULT_DSCP,       # Wi-Fi priority mark of the audio packets (protocol.DSCP_VALUES)
}


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except OSError:
        data = {}
    except ValueError as e:   # bad JSON, bad UTF-8, wrong structure
        backup = CONFIG_PATH + ".damaged"
        _log.warning("settings unreadable (%s); using defaults, old file kept as %s", e, backup)
        try:
            os.replace(CONFIG_PATH, backup)
        except OSError:
            pass
        data = {}
    # A value of the wrong type falls back to its default.
    cfg = {k: data[k] if type(data.get(k)) is type(v) else v for k, v in _DEFAULTS.items()}
    cfg["recent_ips"] = [x for x in cfg["recent_ips"] if isinstance(x, str)]  # also: never the shared default list
    if cfg["dscp"] not in DSCP_VALUES:
        cfg["dscp"] = DEFAULT_DSCP
    return cfg


def remember_ip(cfg: dict, ip: str) -> None:
    """Record a successful connection to `ip` (moves it to the front) and save."""
    recent = [x for x in cfg.get("recent_ips", []) if x != ip]
    cfg["recent_ips"] = [ip] + recent[:MAX_REMEMBERED_IPS - 1]
    cfg["android_ip"] = ip
    save_config(cfg)


def forget_ip(cfg: dict, ip: str) -> None:
    cfg["recent_ips"] = [x for x in cfg.get("recent_ips", []) if x != ip]
    if cfg.get("android_ip") == ip:
        cfg["android_ip"] = cfg["recent_ips"][0] if cfg["recent_ips"] else ""
    save_config(cfg)


def save_config(cfg: dict) -> None:
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(CONFIG_PATH))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        pass
