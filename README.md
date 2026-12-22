# AirMouse

**Turn your phone into a smooth wireless touchpad and keyboard for your Mac.**
One Python file. No app to install on the phone, no packages to install on the Mac. Scan a QR code and go.

<img src="docs/touchpad.png" alt="AirMouse touchpad on an iPhone" width="260">

## Features

- **Touchpad** that feels like a MacBook trackpad, with pointer acceleration
  - Slide one finger to move, tap to click
  - Two-finger tap to right-click, two-finger slide to scroll
  - Pinch to zoom, quick two-finger swipe sideways for back and forward
  - Three-finger swipe: left/right switches desktops, up opens Mission Control, down shows App Exposé
- **Left and Right buttons**: hold Left and slide on the pad to drag
- **Keyboard** (⌨): type straight into the Mac app in front, including accents and emoji, plus esc, tab, arrows, delete and enter
- **Media keys** (♫): play/pause, next, previous, volume, mute and screen brightness
- **Sleep controls** (⚙): turn off the Mac's screen or put the Mac to sleep
- **Speed and scroll sliders**, remembered on your phone
- **Remembers your Mac**: once connected, the phone switches to the Mac's name (like `Your-Mac.local`), so bookmarks and Home Screen icons keep working when its IP address changes
- **Menu bar app** with Open at Login, or a single script, whichever you prefer
- **Updates in one click**: the app checks for new versions on launch (or menu bar › Check for Updates…), then downloads, replaces and reopens itself
- **Wii pointer mode (experimental)**: point the phone at the screen and turn your wrist to move the cursor, using the phone's gyroscope
- **Live updates** (script): edit `airmouse.py` while it runs and AirMouse restarts itself, and the phone page reloads by itself

## Install

### Option 1: the app (easiest)

1. Download **AirMouse-macOS.zip** from the [Releases page](../../releases/latest) and unzip it.
2. Drag **AirMouse.app** into your Applications folder and open it.
   The app isn't signed by Apple, so the first time macOS says it can't verify it. Go to
   **System Settings › Privacy & Security**, scroll down and click **Open Anyway**.
3. A welcome window walks you through allowing mouse control: click **Open Settings** and turn on **AirMouse**.
4. A QR code opens. Scan it with your phone camera. That's it.

AirMouse lives in the menu bar (🖱). Click it to show the QR code again, copy the phone link, or quit.
The app is built for Apple Silicon Macs. On an Intel Mac, use option 2.

### Option 2: run the script

Needs Python 3 (`python3 --version` in Terminal; macOS offers to install it if it's missing).

1. Download this repo (**Code › Download ZIP**, or `git clone https://github.com/martinvarleite-cloud/airmouse`).
2. Double-click **Start AirMouse.command** (the first time, right-click it and choose **Open**), or run `python3 airmouse.py` in Terminal.
3. The first time, macOS opens **Accessibility** settings. Turn on **Terminal**. AirMouse waits for you and carries on by itself.
4. A QR code opens on the Mac. Scan it with your phone camera.

Both need a phone with a web browser (iPhone or Android) on the **same Wi-Fi** as the Mac.

Tip: on iPhone, tap **Share › Add to Home Screen** to open AirMouse full screen like an app.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| Phone page keeps loading | Make sure both are on the same Wi-Fi, and scan a fresh QR code (🖱 › Show QR code): the Mac's address changes when the network does. Turn off any VPN on the Mac, or allow LAN access in its settings. Some school or hotel Wi-Fi blocks devices from talking to each other; use your phone's hotspot instead. |
| Cursor doesn't move | Turn on AirMouse (app) or Terminal (script) in System Settings › Privacy & Security › Accessibility. If it's already on, turn it off and on again, then restart AirMouse. |
| Three-finger swipes do nothing | Check that the Control + arrow shortcuts are on in System Settings › Keyboard › Keyboard Shortcuts › Mission Control. Switching desktops needs more than one desktop. |
| "Port 8080 is busy" | Run `AIRMOUSE_PORT=8081 python3 airmouse.py`. |
| Wii mode shows a certificate warning | Expected: phones only share motion sensors over https, so AirMouse makes its own certificate. Accept it once. |

## How it works

`airmouse.py` runs a small web server on your Mac using only the Python standard library. The phone page sends your finger movements to it, and it moves the cursor, clicks and types through macOS CoreGraphics (via `ctypes`). Movements are batched with one request in flight at a time, so the cursor stays smooth even on busy Wi-Fi.

## Security

AirMouse only listens on your local network. Every request needs a random secret key that's in the QR code link. It's stored in `airmouse-token.txt`, next to the script or, for the app, in `~/Library/Application Support/AirMouse`. The touchpad uses plain http on your Wi-Fi, so only use it on networks you trust. To lock out every phone that has the old link, delete that file and restart.

## License

[MIT](LICENSE)
