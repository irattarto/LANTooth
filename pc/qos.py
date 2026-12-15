"""
Windows policy-based QoS for the audio packets (the GUI's "Wi-Fi priority" button).

Windows ignores the DSCP an application sets on its own sockets; only a QoS
policy can mark its traffic. With one in place the PC -> phone packets carry the
mark through the wired LAN to the Wi-Fi access point, which then sends them in
its voice (WMM) queue instead of queueing them behind other traffic. Creating
the policy needs admin rights once (UAC prompt); it then applies to every new
socket of LANTooth.exe / lantooth-cli.exe.

"Do not use NLA" makes Windows apply local QoS policies on computers that are
not joined to a domain.
"""

import base64
import os
import subprocess
import sys

_POLICIES = (("LANTooth", "LANTooth.exe"), ("LANTooth-CLI", "lantooth-cli.exe"))
_QOS_KEY = r"HKLM:\SYSTEM\CurrentControlSet\Services\Tcpip\QoS"
# Where enable() keeps the "Do not use NLA" value it found ("" = there was none), so disable() can restore it.
_SAVED_KEY = r"HKLM:\SOFTWARE\LANTooth"
_POWERSHELL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                           r"System32\WindowsPowerShell\v1.0\powershell.exe")


class QosError(Exception):
    pass


def available() -> bool:
    """Policies match the executable name, so they only make sense for the built exe
    (from source the process is python.exe — marking every Python app's UDP)."""
    return bool(getattr(sys, "frozen", False))


def _run_elevated(script: str) -> None:
    encoded = base64.b64encode(("$ErrorActionPreference = 'Stop'\n" + script).encode("utf-16-le")).decode()
    outer = (
        f"$p = Start-Process '{_POWERSHELL}' -Verb RunAs -Wait -PassThru -WindowStyle Hidden "
        f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-EncodedCommand','{encoded}'; "
        "exit $p.ExitCode"
    )
    try:
        r = subprocess.run([_POWERSHELL, "-NoProfile", "-Command", outer],
                           capture_output=True, text=True, timeout=120,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise QosError(str(e)) from e
    if r.returncode != 0:
        detail = (r.stderr or "").strip().splitlines()
        raise QosError(detail[-1] if detail else "cancelled or failed (administrator rights are needed)")


def _remove_script() -> str:
    return "".join(
        f"Remove-NetQosPolicy -Name '{name}' -Confirm:$false -ErrorAction SilentlyContinue\n"
        for name, _ in _POLICIES
    )


def _set_nla_script(qos_key: str = _QOS_KEY, saved_key: str = _SAVED_KEY) -> str:
    """Set "Do not use NLA", keeping every other value in the key (New-Item -Force on an
    existing registry key would empty it) and remembering the previous one."""
    return (
        f"if (-not (Test-Path '{qos_key}')) {{ New-Item -Path '{qos_key}' | Out-Null }}\n"
        f"if (-not (Test-Path '{saved_key}')) {{\n"
        f"  $old = (Get-Item '{qos_key}').GetValue('Do not use NLA', '')\n"
        f"  New-Item -Path '{saved_key}' | Out-Null\n"
        f"  Set-ItemProperty -Path '{saved_key}' -Name 'PreviousDoNotUseNla' -Value ([string]$old) -Type String\n"
        "}\n"
        f"Set-ItemProperty -Path '{qos_key}' -Name 'Do not use NLA' -Value '1' -Type String\n"
    )


def _restore_nla_script(qos_key: str = _QOS_KEY, saved_key: str = _SAVED_KEY) -> str:
    """Undo _set_nla_script(). Without a saved value (set up by an older LANTooth) it is left alone."""
    return (
        f"if (Test-Path '{saved_key}') {{\n"
        f"  $old = (Get-Item '{saved_key}').GetValue('PreviousDoNotUseNla', '')\n"
        f"  if ($old -ne '') {{ Set-ItemProperty -Path '{qos_key}' -Name 'Do not use NLA' -Value $old -Type String }}\n"
        f"  else {{ Remove-ItemProperty -Path '{qos_key}' -Name 'Do not use NLA' -ErrorAction SilentlyContinue }}\n"
        f"  Remove-Item -Path '{saved_key}' -Recurse\n"
        "}\n"
    )


def enable(dscp: int) -> None:
    """Create (or replace) the QoS policies marking LANTooth's UDP traffic with `dscp`."""
    if not 0 <= dscp <= 63:
        raise ValueError(dscp)
    script = _remove_script() + "".join(
        f"New-NetQosPolicy -Name '{name}' -AppPathNameMatchCondition '{exe}' "
        f"-IPProtocolMatchCondition UDP -DSCPAction {dscp} -NetworkProfile All | Out-Null\n"
        for name, exe in _POLICIES
    ) + _set_nla_script()
    _run_elevated(script)


def disable() -> None:
    _run_elevated(_remove_script() + _restore_nla_script())
