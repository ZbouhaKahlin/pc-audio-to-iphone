# Use AirPods as PC headphones — over WiFi, no Bluetooth, no app

![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-black)
![Python](https://img.shields.io/badge/python-3.10%2B-black)
![License](https://img.shields.io/badge/license-MIT-black)

**Your Windows PC has no Bluetooth (or no headset), but you have a phone and
earphones? This streams your PC's system audio over WiFi to a plain web page
on your phone — and your phone plays it to your AirPods, wired earbuds, or
anything else. Free and open source.**

```
Windows audio ──WASAPI loopback──▶ server.py ──WiFi──▶ phone browser (raw PCM; fallbacks included) ──▶ AirPods / any output
```

- **No app, no sideloading, no Mac, no cable, no Bluetooth dongle** — the
  receiver is one web page; iOS Safari works out of the box.
- **Not iPhone-only despite the examples**: any device with a modern browser
  can listen — Android (Chrome), iPad, another laptop — and several devices
  can listen at the same time.
- **Nothing leaves your network**: PC → phone directly over your LAN, no
  server in the cloud, no account.
- **Low delay by design**: 2.7 ms packets of raw PCM over an unreliable WebRTC
  data channel, and a player that keeps only as much buffer as your WiFi needs
  at that moment. Every packet is sent twice, and what still comes too late is
  filled in from the sound before it instead of making everything wait. The page
  shows the delay it measures. WebSocket PCM and WebRTC + Opus remain automatic
  fallbacks.

## Requirements

- Windows 10/11, Python 3.10+ (built and tested with 3.12)
- PC and phone on the **same WiFi network**

## Setup (once)

```powershell
git clone https://github.com/ZbouhaKahlin/pc-audio-to-iphone
cd pc-audio-to-iphone
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
```

## Run

```powershell
.\.venv\Scripts\python server.py
```

The console prints the URL, e.g.:

```
  Open in Safari on your iPhone, then tap Start:
      https://192.168.1.42:8080
```

If several URLs are listed (VPN / WSL / multiple adapters), use the one on the
same WiFi as the phone. Open it, tap **START** — done. It plays this PC's audio
through whatever your phone is connected to (AirPods, wired earbuds, etc.).

> **It's `https://` and Safari warns "not private" — that's expected.** The
> address is HTTPS with a self-signed certificate the server makes on first run
> (the secure context enables the preferred PCM/AudioWorklet receiver and lets
> the page keep your screen awake during playback). Tap
> **Show Details → visit this website** the first time. It's your own PC on your
> own LAN.
>
> Open the printed **`https://` URL** for low-latency PCM. If you run the server
> with `--http` or open a LAN `http://` URL, mobile browsers do not treat the page
> as a secure context, so AudioWorklet is unavailable and the page uses the
> higher-buffered `WebRTC fallback` instead.

> **Windows Firewall:** the first run pops a firewall prompt for Python.
> You **must click Allow** (at least for *Private networks*) or the phone will
> never reach the server. If you accidentally clicked Cancel: Windows Security
> → Firewall & network protection → *Allow an app through firewall* → enable
> Python, or delete the "python.exe" block rules and run again.

## Capturing a different output device

The server captures the **default output device** and follows it when you
switch to another one. To always capture a specific one:

```powershell
.\.venv\Scripts\python server.py --list-devices
# Output devices for --device:
#   [0] LG Monitor (HDMI)
#   [1] Speakers (Realtek(R) Audio)   <- current default

.\.venv\Scripts\python server.py --device 0
```

Tip — **avoiding double audio**: the PC speakers keep playing. If you don't
want to hear them, set Windows' default output to a device with nothing
attached (e.g. an unused monitor's HDMI audio).

## Where the delay comes from

| Step | Delay | Can this app change it? |
| --- | --- | --- |
| The game or player queues its sound in Windows | about 12 ms, 22 ms without this app | Yes, for programs that start playing after the server |
| Windows hands over the sound | about 3 ms, or 10 ms if the sound driver allows no less | Yes, it asks Windows for its shortest packets |
| WiFi, plus the buffer that hides its jitter | about 10 ms on good WiFi, up to 60 ms on bad WiFi | Yes, it adapts by itself |
| Safari's own sound output | about 5 to 10 ms, **or hundreds of ms when stuck** | It detects this and repairs it |
| Bluetooth to AirPods | about 130 to 180 ms | No. This is the largest part |

The page shows `PC to phone` (measured) and `phone to ears` (what iOS reports).

**Measure it up to your ear.** While the page plays, hold one AirPod against the
PC's microphone and run this. It plays 20 short chirps, listens for them, and
prints the true delay, Bluetooth included. Nothing is saved or sent.

```powershell
.\.venv\Scripts\python measure_ear.py   # --list-mics and --mic to choose a microphone
```

- **Start the server before the game.** Windows makes every program queue its sound
  for 22 ms. When the server starts, it shortens that to about 12 ms for programs
  that open their sound from then on. That takes the PC's sound away for a fifth of
  a second, so it only happens while nothing is playing; the console says when it
  did not. It lasts until the PC restarts, and nothing is installed or left behind.
  Games that use XAudio2 gain nothing here, most others about 8 to 11 ms.
- **Stuck sound output.** Safari has an open bug
  ([WebKit 293296](https://bugs.webkit.org/show_bug.cgi?id=293296)): when its
  audio thread stalls once, all later sound stays late by that much, and pressing
  START again does not help. The page notices the stall and moves to a fresh
  output. If iOS wants a tap for that, the button says **FIX DELAY**.
- **Mode: lowest delay / fewer gaps.** The first keeps the buffer as small as
  the WiFi allows, and fills in the few pieces that come too late. If you hear
  rough spots or dropouts, tap it to switch to a steady 60 ms or more.
- **Use 5 GHz WiFi on channel 44 or 149.** iPhones regularly leave the WiFi
  channel to look for AirDrop devices, which can hold sound back for up to
  90 ms. On those two channels they do not have to leave.
- **Playing games?** Plug wired earbuds into the phone. That removes the
  Bluetooth step, which is most of what is left.
- **Worth a try: Game Mode** (iOS 18 or later, not measured yet). Apple says it
  lowers the delay of AirPods, but it only turns on for a game in full screen, not
  for Safari. So start the page, then open any game from the App Store that lets
  your own music play on, and leave it open. `measure_ear.py` shows whether it helps.
- **Why not zero?** AirPods hide the same Bluetooth delay when you watch a video
  on the phone itself, because iOS holds the picture back to match.
- Keep the page **in the foreground with the screen on**. It requests a screen
  wake-lock automatically where supported.

## FAQ

**Does this need internet?** No. Everything stays on your local network.

**Can several people/devices listen at once?** Yes — open the page on each
device and tap START.

**Android? iPad? Another PC?** Yes. Modern browsers use the preferred
DataChannel PCM + AudioWorklet receiver when available, with WebSocket PCM and
WebRTC audio as compatibility paths.

**Why is there any delay at all?** See
[Where the delay comes from](#where-the-delay-comes-from). Most of what is left
is Bluetooth.

**Is the audio quality good?** Yes: uncompressed 48 kHz 16-bit stereo up to the
phone. Only the WebRTC fallback compresses it. The last hop uses the phone's
Bluetooth codec, as always with AirPods.

**Sound stopped when the phone locked?** Expected — phones suspend background
tabs. Unlock and tap START again; keep the screen on while listening.

**Alternatives?** AudioRelay (freemium, needs an app on the phone), a USB
Bluetooth dongle (~$10, pairs AirPods directly but Windows Bluetooth audio can
be finicky), AirPlay-based tools (typically 1–2 s of delay, wrong direction
for phones). This project's niche: free, open source, zero install on the
listening device.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| Page won't load on the phone | Same WiFi? Firewall allowed? Try the alternate URLs from the banner. Some routers isolate WiFi clients ("AP isolation") — disable it. |
| Large delay | Look at the numbers on the page. A high `PC to phone` means WiFi trouble. If the page does not show it at all, you are on the slow fallback: open the `https://` URL. If the numbers look fine but the sound is clearly later, close Safari completely and open the page again. |
| Connects but silent | Is the PC actually playing audio? Is the PC volume up (loopback is post-volume)? |
| The PC's own sound crackles | Stop all sound, then start the server with `--normal-engine`. It gives Windows its usual packets and sound queue back, for 10 to 15 ms more delay. Restarting the PC does the same until the next start of the server. |
| Rough or choppy audio | Tap `Mode: lowest delay` to switch to `fewer gaps`. Move closer to the router; prefer 5 GHz over 2.4 GHz. |
| Safari warns the page isn't private | Expected — the URL is HTTPS with a self-signed cert. Tap *Show Details → visit this website*. It's your own PC on your LAN; accepting it enables the secure context needed for preferred PCM and wake lock. |

## Development

```powershell
python verify.py                         # the running server, all three transports
python verify.py --transport datachannel # or pcm-ws, or webrtc
node verify_player.mjs                   # the phone's player, on simulated WiFi
python verify_queue.py                   # the shorter sound queue; changes nothing on the PC
```

`verify.py` needs no phone. It checks packet framing, cadence, missing packets
and the delay from capture to arrival, and for WebRTC the scheduler (about 50
packets/s, zero PTS gaps, matching clocks during tone and silence). It plays an
almost inaudible tone on the default output, which must be the one captured and
not muted. `verify_player.mjs` runs the real player code and checks delay, gaps
and clicks on calm, typical and bad WiFi, on a recording of a real home WiFi
(`wifi_trace.json`), and when the phone itself hiccups.

## License

[MIT](LICENSE). If this saved you buying a headset or a dongle, a ⭐ helps
other people find it.
