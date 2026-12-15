# To do

Ideas from the December 2026 review that are not planned yet. Each one **still
needs to be decided**: do it, or drop it.

## Find the PC capture source by name — still needs to be decided

A specific capture source is remembered by its number from when the app opened.
If a device is plugged in or removed before the next connect, the numbers can
shift and another device is captured. *System default output* is not affected.
Fix: find the device by name at connect time, and add a Refresh button. The shift
itself still needs a test with real hardware.

## Follow a changed Windows default device — still needs to be decided

The default output is looked up once per connection. After a switch from speakers
to a headset, the PC keeps capturing the old device, and the phone goes silent
until the next connect. Fix: watch the default device and the capture stream, and
reopen capture without dropping the session. Unplugging needs a hardware test.

## Bluetooth headset microphone — still needs to be decided

The phone's mic picker lists Bluetooth mics, but the app never opens the Bluetooth
call channel they normally need, so they may record silence. Two seconds of pure
silence also turns off the low-latency mic path until the app restarts. Fix: open
the channel when such a mic is chosen (PC audio on the same headset then gets call
quality), and retry the low-latency path after a device change. Needs a Bluetooth
headset to test.

## Target Android 17 — still needs to be decided

Once the app targets Android 17 (API 37), it must ask permission to reach devices
on the local network; without it, connecting to the PC fails. The app targets
Android 16 (API 36) today, so nothing is broken yet. Add the permission request
together with the move to API 37.
