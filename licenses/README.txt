Third-party software in the LANTooth Windows app
================================================

This folder holds the licence of every library shipped with LANTooth.exe, one
subfolder or file per library. The build collects them from the installed
packages (pc/lantooth.spec), so they match the versions in this copy.

  opus                libopus, the audio codec (BSD)
  portaudio           PortAudio, inside sounddevice and PyAudioWPatch (MIT)
  python              Python and the libraries bundled with it (PSF licence)
  soxr                python-soxr and libsoxr, resampling (LGPL 2.1 or later)
  pystray             tray icon (LGPL 3)
  everything else     permissive licences (MIT, BSD, Apache 2.0 and similar)

LGPL libraries: soxr is the separate, replaceable file _internal\soxr\*.pyd.
pystray is unmodified; to use a changed version, rebuild the app from its public
source with pc\build_exe.ps1. Source code of both: https://pypi.org/project/soxr/
and https://pypi.org/project/pystray/ (versions in pc/requirements-lock.txt).
