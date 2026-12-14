# Patient Gateway

USB-tethered bridge between the patient device (Arduino + TFT + buttons)
and the cloud backend. Successor to the original `test.py` Telegram bot.

This script runs on whatever computer is plugged into the Arduino — your Mac
for development, or a Raspberry Pi for deployment.

## Setup

```bash
cd gateway

# Use the project-root venv (Python 3.14 is fine here — no pydantic needed)
source ../.venv/bin/activate

pip install -r requirements.txt

test -f .env || cp .env.example .env
# fill in:
#   BACKEND_URL — HTTPS address of the deployment
#   GATEWAY_SERIAL and GATEWAY_ENROLLMENT_KEY for new installations
#   SERIAL_PORT   — `ls /dev/tty.usb*` (macOS) or `/dev/ttyUSB0` / `/dev/ttyACM0` (Linux)

python gateway.py
```

## Enrollment and dashboard pairing

An upgraded Pi can enroll with its existing signed `DEVICE_TOKEN`, even if
the previous bed was removed. A new installation needs a unique
`GATEWAY_SERIAL` and the site's random `GATEWAY_ENROLLMENT_KEY` of at least
32 characters in the installer configuration. Set the same enrollment
secret on the backend only while enrolling new hardware. Blank disables
new site-key enrollments. Use HTTPS outside localhost.

The gateway creates a private `.gateway-key` in this directory. Preserve it
during upgrades and exclude it from cloned images. The backend remembers
its hash and serial. After enrollment the original setup credential can
be removed. Never share these credentials or use a nurse join code here.

Once the USB device is ready the Pi authenticates over `/ws/pi`. An
administrator selects **Pair device** on the dashboard or a bed card,
then **Connect**. Verify **Connected** on the bed before use. While
unpaired, taps are discarded. Unpairing cancels device reminders and
preserves the bed's request history. The Pi becomes available again
without a restart or editing files.

## Linux deployment notes

- Install `espeak` for local voice feedback: `sudo apt install espeak`.
- Add the user to `dialout` group so the serial port is readable:
  `sudo usermod -a -G dialout $USER` (then re-login).
- Run as a systemd service for auto-start on boot (sample unit not yet shipped).
