# Use AirPods on a PC without Bluetooth, through your iPhone

![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-black)
![Python](https://img.shields.io/badge/python-3.10%2B-black)
![License](https://img.shields.io/badge/license-MIT-black)
![Price](https://img.shields.io/badge/price-free-black)

![The PC sends its sound over WiFi to the iPhone, and the iPhone sends it over Bluetooth to the AirPods](docs/how-it-works.png)

**Your Windows PC has no Bluetooth, but you have an iPhone and AirPods?** This
free program sends everything your PC plays over WiFi to a web page on your
iPhone. The iPhone plays it in your AirPods. Your phone does the Bluetooth part,
so the PC needs none.

- **Nothing to buy and no app to install on the phone.** No Bluetooth dongle, no
  cable, no Mac. The phone only opens a page in Safari.
- **All the sound of the PC:** games, YouTube, Spotify, calls, everything.
- **Made for low delay.** PC to phone takes about 25 ms, see
  [the numbers](#where-the-delay-comes-from). AirPods add their own delay on top.
- **Private.** The sound goes straight from the PC to the phone inside your home
  network. No account, no cloud.
- **Not only iPhone and AirPods.** Any phone, tablet or laptop with a modern
  browser works, with any earphones. Several can listen at once, tested with eight.
- **Free for everybody,** open source under the [MIT license](LICENSE).

## Quick start, no coding needed

1. [Download this project](https://github.com/ZbouhaKahlin/pc-audio-to-iphone/archive/refs/heads/main.zip)
   and unzip it.
2. Double-click **`start.cmd`**. The first time it sets itself up, which takes about
   a minute. It needs Python, and if that is missing it offers to install it: press
   **Y**. If Windows warns about an unknown publisher, choose *Run*. When the firewall
   asks, click **Allow**.
3. The window shows a QR code. Point your iPhone's camera at it and tap the link, or
   type the address below it into Safari. Safari says the page is not private, which
   is [expected](#troubleshooting): tap **Show Details → visit this website**.
4. Put in your AirPods and tap **START**.

Next time, only steps 2 to 4. **Playing a game? Start this before the game**, so
that the game's sound is faster too.

**Want it always ready?** Open a terminal in the folder and run
`.\start.cmd --autostart on`. It then starts with Windows, minimized, and does nothing
until a phone connects. Only phones that opened the link from its QR code can listen, so
scan that once more. `.\start.cmd --autostart off` ends it. Do that before you move or
delete the folder.

**You need:** Windows 10 or 11 (tested on Windows 10), and the PC and the phone in
the same home network. The PC may be on a network cable.

<details>
<summary><b>Setup by hand, for developers</b></summary>

```powershell
git clone https://github.com/ZbouhaKahlin/pc-audio-to-iphone
cd pc-audio-to-iphone
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python server.py
```

If several addresses are listed (VPN, WSL, more than one adapter), use the one in
the same network as the phone.

</details>

## Questions people ask

**Can I use AirPods with a PC that has no Bluetooth?**
Not directly, because AirPods only speak Bluetooth. With this program your iPhone
stands in between: the PC sends its sound over WiFi, the iPhone passes it on over
Bluetooth.

**Can I use my iPhone as a Bluetooth adapter for my PC?**
For listening, yes, that is what this does. It is not a real Bluetooth adapter, so
you cannot connect a keyboard, a mouse or a controller through it.

**Does the AirPods microphone work on the PC?**
No. The sound goes one way, from the PC to your ears. Use another microphone.

**Is it good for games?**
It works, but AirPods are late on every device: Bluetooth adds about 130 to 180 ms,
and no program on the PC can change that. For fast games, plug wired earbuds into
the phone, which removes that step.

**Is it really free?**
Yes, for everybody. Use it, change it, share it, also at work. No ads, no paid
version.

**Can others hear my PC?**
Anybody in the same network who opens the address can listen. At home that is usually
fine. If not, start it with `.\start.cmd --private`: then the link in the QR code holds a
secret key, and a phone without it is turned away. A phone that opened the link once is
remembered. Other websites can never connect. On public WiFi, better do not run it.

**Android, iPad, another laptop?**
Yes, any modern browser.

**Does it need internet?**
Only for the setup. After that everything stays in your home network.

**How good is the sound?**
Uncompressed 48 kHz 16-bit stereo up to the phone. The last step uses the phone's
normal Bluetooth quality.

**What if the WiFi drops out, or I restart the program?**
The page connects again by itself. It gives up after 5 minutes, so that the phone's
screen can turn off.

**The sound stops when I lock the phone.**
Keep the page open and the screen on. The page keeps the screen awake by itself
where the phone allows it.

**What else could I use?**
A USB Bluetooth dongle costs about $10 and connects AirPods to the PC directly.
AudioRelay does something similar to this project with an app on the phone. This
project is for you if you want it free, today, with nothing to buy or install on the
phone.

## Where the delay comes from

| Step | Delay | Can this app change it? |
| --- | --- | --- |
| The game or player queues its sound in Windows | about 12 ms, 22 ms without this app | Yes, for programs that start playing after the server |
| Windows hands over the sound | about 3 ms, or 10 ms if the sound driver allows no less | Yes, it asks Windows for its shortest packets |
| WiFi, plus the buffer that hides its jitter | about 10 ms on good WiFi, up to 60 ms on bad WiFi | Yes, it adapts by itself |
| Safari's own sound output | about 5 to 10 ms, **or hundreds of ms when stuck** | It detects this and repairs it |
| Bluetooth to AirPods | about 130 to 180 ms | No. This is the largest part |

The 25 ms from PC to phone were measured on a Windows 10 PC with the page in Chrome
and a recording of a real home WiFi: one Windows sound, 98 of 99 times, 23 to 27 ms.
They are not from an iPhone, where Safari's own output comes on top. The page shows
`PC to phone` (measured) and `phone to ears` (what iOS reports) for your own setup.

**Measure it up to your ear.** While the page plays, hold one AirPod against the
PC's microphone and run this. It plays 20 short chirps, listens for them, and
prints the true delay, Bluetooth included. Nothing is saved or sent.

```powershell
.\.venv\Scripts\python measure_ear.py   # --list-mics and --mic to choose a microphone
```

### Getting the lowest delay

- **Start the server before the game.** Windows makes every program queue its sound
  for 22 ms. When the server starts, it shortens that to about 12 ms for programs
  that open their sound from then on. That takes the PC's sound away for a fifth of
  a second, so it only happens while nothing is playing; the console says when it
  did not. It lasts until the PC restarts, and nothing is installed or left behind.
  Games that use XAudio2 gain nothing here, most others about 8 to 11 ms.
- **Use 5 GHz WiFi on channel 44 or 149.** iPhones regularly leave the WiFi
  channel to look for AirDrop devices, which can hold sound back for up to
  90 ms. On those two channels they do not have to leave.
- **Plug wired earbuds into the phone.** That removes the Bluetooth step, which is
  most of what is left.
- **Mode: lowest delay / fewer gaps.** The first keeps the buffer as small as
  the WiFi allows, and fills in the few pieces that come too late. If you hear
  rough spots or dropouts, tap it to switch to a steady 60 ms or more. On rough WiFi
  the button suggests it by itself.
- **Stuck sound output.** Safari has an open bug
  ([WebKit 293296](https://bugs.webkit.org/show_bug.cgi?id=293296)): when its
  audio thread stalls once, all later sound stays late by that much, and pressing
  START again does not help. The page notices the stall and moves to a fresh
  output. If iOS wants a tap for that, the button says **FIX DELAY**.
- **Worth a try: call mode** (not measured on a real iPhone yet). iOS sends sound to
  AirPods in one of two ways: one for music, and one for calls that is made for less
  delay. The button `AirPods: full sound` on the page switches to the one for calls.
  It sounds duller and is mono, so you no longer hear where a sound comes from. To see
  what it gains with your AirPods, hold one against the PC's microphone for 80 seconds
  while the page plays: `.\.venv\Scripts\python measure_ear.py --compare`.
- **Worth a try: Game Mode** (iOS 18 or later, not measured on an iPhone yet). On a Mac
  it takes AirPods [from 151 to 60 ms](https://developer.apple.com/forums/thread/764070).
  It only turns on for a game in full screen, not for Safari. So start the page, then
  open a game that lets other sound play on, and leave it open. The free app
  [PPSSPP](https://apps.apple.com/app/ppsspp-psp-emulator/id6496972903) does, and its
  menu is enough. To see what you gain, hold an AirPod against the PC's microphone and
  run `.\.venv\Scripts\python measure_ear.py --game`. It tells you when to open the game.

## Choosing what is sent

The server sends the **default output device** and follows it when you switch to
another one. To always send a specific one:

```powershell
.\.venv\Scripts\python server.py --list-devices
# Output devices for --device:
#   [0] LG Monitor (HDMI)
#   [1] Speakers (Realtek(R) Audio)   <- current default

.\.venv\Scripts\python server.py --device 0
```

**The PC speakers keep playing too?** Turn the PC's volume down to 0. The phone still
gets the full sound, because it is picked up before the PC's volume control. If the
phone goes quiet as well, which a few sound cards may do, set Windows' default output
to a device with nothing attached instead, such as a monitor without speakers.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| The page won't load on the phone | After a minute the window on the PC says whether the firewall is the cause. If not: same network, and no VPN on the phone? Try the other addresses in the window. Some routers keep WiFi devices apart ("AP isolation"): turn that off. |
| I clicked Cancel in the firewall window | Windows Security → Firewall & network protection → *Allow an app through firewall* → tick Python for *Private* and *Public*. Windows often calls a home network public. Or delete the "python.exe" block rules and start again. |
| Safari says the page isn't private | Expected. The page comes from your own PC, which makes its own certificate. Tap *Show Details → visit this website*. Without `https://` the phone does not allow the fast way of playing sound. |
| Large delay | Look at the numbers on the page. A high `PC to phone` means WiFi trouble. If the page does not show it at all, you are on the slow fallback: open the `https://` address. If the numbers look fine but the sound is clearly later, close Safari completely and open the page again. |
| Connected but silent | Is the PC playing something? Is that program turned up in Windows' volume mixer? On a few sound cards the PC's own volume counts too: turn it up. |
| The PC's own sound crackles | Stop all sound, then start with `.\start.cmd --normal-engine`. It gives Windows its usual packets and sound queue back, for 10 to 15 ms more delay. Restarting the PC does the same until the next start. |
| Rough or choppy sound | Tap `Mode: lowest delay` to switch to `fewer gaps`. Move closer to the router; prefer 5 GHz over 2.4 GHz. |

Still stuck? [Open an issue](https://github.com/ZbouhaKahlin/pc-audio-to-iphone/issues)
with your Windows and iOS version and what the page shows.

## How it works

```
Windows sound ──WASAPI loopback──▶ server.py ──WiFi──▶ page in the phone's browser ──Bluetooth──▶ AirPods
```

2.7 ms packets of raw PCM go over an unreliable WebRTC data channel to an
AudioWorklet player that keeps only as much buffer as your WiFi needs at that
moment. Every packet is sent twice, and what still comes too late is filled in from
the sound before it instead of making everything wait. PCM over WebSocket and WebRTC
with Opus are automatic fallbacks.

## Development

Changes are welcome: open an issue or a pull request. `CLAUDE.md` holds the
technical notes, including what has already been tried and why it is built this way.

```powershell
python verify.py                         # the running server, all three transports
python verify.py --transport datachannel # or pcm-ws, or webrtc
node verify_player.mjs                   # the phone's player, on simulated WiFi
python verify_page.py                    # the phone's page, in a real browser (needs: pip install playwright)
python verify_queue.py                   # the shorter sound queue; changes nothing on the PC
python verify_firewall.py                # what it says about the firewall, with made-up ones
```

`verify.py` needs no phone. It checks packet framing, cadence, missing packets
and the delay from capture to arrival, and for WebRTC the scheduler (about 50
packets/s, zero PTS gaps, matching clocks during tone and silence). It plays an
almost inaudible tone on the default output, which must be the one captured and
not muted. `verify_player.mjs` runs the real player code and checks delay, gaps
and clicks on calm, typical and bad WiFi, on a recording of a real home WiFi
(`wifi_trace.json`), and when the phone itself hiccups. `verify_page.py` starts the real
server with made-up sound and checks that the page plays, comes back after the PC is
gone, stops, and keeps strangers out.

## License

[MIT](LICENSE): anybody may use, change and share this for free. If it saved you
buying a dongle or a headset, a ⭐ helps other people find it.

Not affiliated with Apple. AirPods, iPhone and Safari are trademarks of Apple Inc.
