# Use AirPods as PC headphones — over WiFi, no Bluetooth, no app

![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-black)
![Python](https://img.shields.io/badge/python-3.9%2B-black)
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
- **Low latency by design**: supported browsers send raw PCM over an
  unreliable, unordered WebRTC DataChannel. Lost old audio is not retransmitted
  ahead of fresh audio, and the bounded player drops anything that becomes
  stale. WebSocket PCM and WebRTC + Opus remain automatic fallbacks.

## Requirements

- Windows 10/11, Python 3.9+ (built and tested with 3.12)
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

By default the server captures the **current default output device**. To
capture another one:

```powershell
.\.venv\Scripts\python server.py --list-devices
# Capturable loopback devices (each mirrors one output device):
#   [  5] Speakers (Realtek(R) Audio) [Loopback]  (48000 Hz, 2 ch)   <- current default output
#   [  7] LG Monitor (HDMI) [Loopback]            (48000 Hz, 2 ch)

.\.venv\Scripts\python server.py --device 7
```

Tip — **avoiding double audio**: WASAPI loopback taps the signal *after* the
Windows mixer, so the PC speakers keep playing (and the master volume/mute
affects the stream too — muting the PC mutes the phone). If you don't want the
speakers audible, set Windows' default output to a device with nothing
attached (e.g. an unused monitor's HDMI audio) and capture that.

## Latency notes

- The preferred path sends uncompressed PCM over a WebRTC DataChannel created
  with `ordered: false` and `maxRetransmits: 0`, then renders it with an
  AudioWorklet. Unlike the old WebSocket-first path, one lost network packet
  does not make TCP hold newer audio behind a retransmission (head-of-line
  blocking). Unlike the WebRTC + Opus audio fallback, it also avoids Safari's
  browser-controlled media jitter buffer. This changes delivery behavior, not
  audio fidelity: the preferred stream remains 16-bit PCM with no quality
  reduction.
- The AudioWorklet still starts from its stable 40 ms target (two 20 ms capture
  chunks) and caps queued source audio at 120 ms. Those values were not reduced.
  If the receiver falls behind, it drops old samples rather than playing
  increasingly stale audio. Server-side capture delivery is also drop-stale;
  DataChannel congestion is checked against a two-capture-chunk threshold.
- If DataChannel PCM cannot start or its active connection later dies, the page
  automatically tries raw PCM over a WebSocket. If that path also fails or
  later dies, it automatically advances to WebRTC audio.
  This keeps the same AudioWorklet quality and bounded 40/120 ms player, but
  WebSocket runs over reliable, ordered TCP and can briefly stall behind a lost
  packet. If AudioWorklet PCM is unavailable altogether, the page uses the
  existing WebRTC + Opus audio receiver. Its jitter buffering is controlled by
  the browser and can be substantially larger, especially in Safari.
- On a phone, AudioWorklet requires opening the server's HTTPS URL. `--http`
  normally forces the WebRTC + Opus audio fallback because LAN HTTP origins
  are not secure contexts.
- During PCM playback, `Low latency · buffer N ms` reports the worklet's
  current software buffer. It also reports dropped audio and underruns when
  either occurs. During WebRTC fallback, `buffer N ms` is the browser's
  reported jitter buffer.
- The server-side capture queue is depth 1 and the PCM worklet buffer is
  bounded. Both deliberately discard stale audio instead of accumulating
  latency.
- AirPods still receive audio from the phone over Bluetooth. That Bluetooth
  encoding/radio/playout hop has a device-dependent fixed latency floor that
  this app cannot remove. WiFi quality, the phone, browser, and output device
  also affect the result, so there is no honest universal millisecond figure.
- Keep the page **in the foreground with the screen on** — phones suspend
  browser tabs (and the audio) when locked. The page requests a screen
  wake-lock automatically where supported.

## FAQ

**Does this need internet?** No. Everything stays on your local network.

**Can several people/devices listen at once?** Yes — open the page on each
device and tap START.

**Android? iPad? Another PC?** Yes. Modern browsers use the preferred
DataChannel PCM + AudioWorklet receiver when available, with WebSocket PCM and
WebRTC audio as compatibility paths.

**Why is there any delay at all?** The page keeps a small buffer so network and
render timing variations do not cause constant glitches. AirPods add their own
Bluetooth latency after that. Software can bound this app's buffering, but it
cannot eliminate the Bluetooth hardware/codec floor.

**Is the audio quality good?** Yes. The preferred path transports the captured
16-bit PCM directly; making its delivery unordered and non-retransmitting does
not lower the sample rate, bit depth, or channel count. WebSocket PCM has the
same quality. Only the WebRTC audio fallback uses stereo Opus. The final
AirPods hop still uses the phone's Bluetooth codec.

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
| Delay grew after listening a while | Check the on-page transport and buffer metric. DataChannel PCM is preferred because it neither waits for retransmission of old audio nor uses Safari's media jitter buffer. PCM drops stale samples automatically; drops or underruns point to WiFi/CPU trouble. If the WebRTC audio fallback is active, make sure you opened the `https://` URL and did not start the server with `--http`, then refresh and tap START. |
| Connects but silent | Is the PC actually playing audio? Is the PC volume up (loopback is post-volume)? |
| Sound stopped after switching default output device | Restart `server.py` — it binds the device at startup. |
| Choppy audio | Weak WiFi. Move closer to the router; prefer 5 GHz over 2.4 GHz. |
| Safari warns the page isn't private | Expected — the URL is HTTPS with a self-signed cert. Tap *Show Details → visit this website*. It's your own PC on your LAN; accepting it enables the secure context needed for preferred PCM and wake lock. |

## Development

`python verify.py` (with the server running) checks all three transports without
a phone. Select an individual path when diagnosing a failure. The old `pcm`
selector still means WebSocket PCM, and `both` still means WebSocket PCM plus
WebRTC audio:

```powershell
python verify.py                         # all three (default)
python verify.py --transport datachannel
python verify.py --transport pcm-ws
python verify.py --transport pcm         # backward-compatible alias for pcm-ws
python verify.py --transport webrtc
python verify.py --transport both        # legacy pcm-ws + webrtc combination
python verify.py --port 8080 --transport all
```

Both raw PCM checks validate config, binary frame size, active-tone cadence,
and freshness within a bounded observation window. For DataChannel PCM, config
comes from the `/pcm-offer` HTTP answer and every channel message must be binary
PCM. For WebSocket PCM, the first socket message remains the text config. The
DataChannel check additionally requires the negotiated `pcm` channel to be
unordered with `maxRetransmits` equal to zero. The WebRTC audio check preserves
the scheduler test: about 50 packets/s, zero PTS gaps, and matching wall/media
clocks during both tone and silence. The check plays a real tone through the
selected Windows output, so the server must be running with a working loopback
device and the output must not be muted.

## License

[MIT](LICENSE). If this saved you buying a headset or a dongle, a ⭐ helps
other people find it.
