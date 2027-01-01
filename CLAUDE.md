# CLAUDE.md

Context for AI coding agents working on this project.

## What this is

A free, WiFi-only bridge that streams a Windows PC's system audio to an iPhone
(and from there to AirPods over normal Bluetooth). No iOS app: the phone plays
the stream in a plain Safari page. See `README.md` for user-facing docs.

```
                                    preferred: unordered/unreliable RTCDataChannel PCM → AudioWorklet
WASAPI loopback (ctypes) ───────────┼ fallback 1: /pcm WebSocket PCM → AudioWorklet
                                    fallback 2: aiortc → Opus/RTP → <audio>
```

## Files

- `wasapi_loopback.py` — capture, straight on WASAPI through ctypes: event
  driven, always 48 kHz stereo s16, follows the default output, keeps the device
  awake with a silent stream (loopback delivers nothing while nothing plays).
  That stream also asks for the shortest engine period (`IAudioClient3`).
- `windows_queue.py` — at start, halves the queue in which every program's sound
  waits inside Windows, before loopback can hear it.
- `server.py` — puts the capture into packets and serves everything:
  `POST /pcm-offer` (data channel), `GET /pcm` (WebSocket), `POST /offer`
  (WebRTC audio, `LoopbackAudioTrack`), static files, and `POST /audio-session` for
  `measure_ear.py --compare`. `guard` refuses other websites and, with `--private`,
  phones without the key. One process, ONE port
  (`--port`, 8080), normally HTTPS with an auto self-signed certificate.
- `qr.py` — the address as a QR code in the console. Our own, because `start.cmd` used
  to install packages only once: a new one would have broken every existing copy.
- `autostart.py` — `--autostart on|off`: a shortcut in the user's Startup folder, which
  needs no admin rights. Always `--private`: a laptop also signs in on a café's WiFi. It
  keeps the device's id, not its number, because numbers change when something is plugged in.
- `firewall.py` — reads (never changes) the Windows Firewall rules, so that the window
  can say why no phone gets through. Each active network is judged on its own, and it
  only claims to know when they agree. The rules name the python.exe that listens, which
  is not the one in `.venv`: that only starts the other (`this_program()`).
- `index.html` — the receiver page: transports and their fallback order, the
  audio output and its repair, the measured delay.
- `pcm-player-worklet.js` — the adaptive player: learns the WiFi's jitter, plays
  as early as that allows, and detects Safari's hidden delay.
- `measure_ear.py` — the only check that includes Bluetooth: chirps on the PC, heard
  by its microphone with an AirPod held against it. Needs a person and a phone.
- `verify.py`, `verify_player.mjs`, `verify_page.py` — the checks, see below. `wifi_trace.json` is
  what the second one replays: 12 s of real round trips to a phone on home WiFi.
- `docs/` — the public website (GitHub Pages) and the pictures. Keep its answers and
  numbers the same as in `README.md`.
- `requirements.txt` — pinned; tested on Python 3.12 / Windows 10. Also pins what
  aiortc brings along for encryption: with `cryptography` 51 the handshake never ends, and
  the page quietly falls back to the slower WebSocket. Only a fresh install shows that,
  as on GitHub; an old `.venv` keeps its versions.

## Run / verify

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python server.py            # prints the LAN URL(s) to open in Safari
.\.venv\Scripts\python server.py --list-devices
```

To verify changes without a phone:

- `python verify.py` while the server runs: data channel, WebSocket and WebRTC
  audio (`--transport datachannel|pcm-ws|webrtc` for one of them). WebRTC must
  show about 50 packets/s, zero PTS gaps and matching clocks, in tone and silence.
- `node verify_player.mjs` after any change to the worklet: the real file on
  simulated WiFi, with limits on delay, silence and clicks.
- `python verify_page.py` after any change to the page or to who may connect: the real
  server with made-up sound, in Edge. Needs `pip install playwright`, and no sound card.
- `python verify_firewall.py` after any change to `firewall.py`.
- `python verify_queue.py` after any change to `windows_queue.py`. It reads the real
  lists but replaces everything that writes or restarts a device.

Playwright's WebKit for Windows has no Web Audio or WebRTC, so everything
specific to Safari can only be confirmed on an iPhone.

## Hard-won invariants — do not regress these

### WebRTC audio fallback

The scheduler in `LoopbackAudioTrack.recv()` has been broken in two opposite
ways already:

1. **WASAPI loopback delivers NOTHING while the PC renders silence** (measured
   on real hardware, not a theory). Any design that emits RTP frames only when
   capture data arrives lets the RTP clock stall during quiet moments; Safari
   reads the stall as network jitter and permanently inflates its playout
   buffer (~1 s delay that never drains).
2. **The RTP timeline must be gapless** — PTS advances exactly one 20 ms chunk
   per frame, every frame. A "smarter" wall-clock-anchored pts scheme that
   jumped timestamps forward after drops/starvation caused constant audible
   stutter (the receiver conceals every gap with a mute).

The current design satisfies both: event-driven forwarding while audio flows,
absolute-schedule silence frames while starved, schedule *slides* when badly
behind (never rapid-fire catch-up), and a grace window ensures late-but-real
chunks are never displaced by silence. Read the `recv()` docstring before
touching any of it, and re-run the two-phase verification after.

aiortc's Opus ptime is hard-coded to 20 ms (960 samples @ 48 kHz), so this path
joins packets into 20 ms chunks. `timeBeginPeriod(1)` is required: Windows'
default ~15.6 ms timer granularity exceeds the scheduler's grace window.

### Windows' sound queue (`windows_queue.py`)

- A program's queue is about two *standard periods* long. That period is not the
  engine period (which our silent stream sets): at 10 ms the queue is 1056 frames,
  whatever the engine does. It comes from a list stored per device, property
  `{a2a3fff4-353f-407c-9d86-1f9dc7d5a606},2`, read when the device starts.
- `IPolicyConfig::SetProcessingPeriod` is accepted and does nothing. The documented
  `PKEY_AudioEngine_OEMPeriod` works only when the list is deleted, and then no app
  can ask for the 2.7 ms engine period any more. Changing the list keeps both.
- **5 ms, not less and not more.** Asked to in our hands, at 10 / 8 / 5.3 / 4 ms:
  SDL 22.7 / 19.1 / 14.2 / 14.9, plain WASAPI 24.0 / 18.7 / 13.3 / 10.7, XAudio2
  19.3 / 30.0 / 18.7 / 15.4. XAudio2 crackles at 2.7.
- Always put the original list back right after the restart, so that nothing stays
  on the PC. Restart only while nothing is audible: it takes everyone's sound away
  for about 0.2 s, and some games never open theirs again.
- Test changes on the real card with inaudible tones, not on a virtual cable: other
  apps may be using it, and it has its own 150 ms of buffer.
- Glitch tests need all variants playing at the same moment. This PC stalls now and
  then, and one stall during one variant looks like a result.

### PCM path

- **One packet, one WiFi frame.** 20-byte header (`<ddI`: stream position in
  frames, capture time in ms of the PC's clock, number of repeated frames) + the
  s16le sound of one engine period, at most 5 ms = 980 bytes. Above 1200 bytes SCTP
  splits it, and losing any piece loses all of it. Packet length follows the
  driver: never assume it.
- **Every data channel packet carries the one before it**, ahead of its own sound,
  when both fit in 1200 bytes (not with 5 ms packets). The position in the header
  is that of the new sound. Lost packets come one at a time on real WiFi (18 of
  4500, never more than 2 in a row), so this makes them good one packet later. TCP
  and WebRTC audio have their own way and repeat nothing.
- **Loopback hears the sound before the PC's volume control.** Measured on Realtek: one
  step down (0.75 dB) changed the capture by 0.0 %, not 8 %. Microsoft documents it as
  the default, mute included. Old drivers that do the volume in software may differ.
- **The engine period is shared.** Windows runs its audio engine at the shortest
  period any stream asks for, so our silent stream sets it for every app: 128
  frames (2.67 ms) on Realtek, where the default is 480. It stays that short for
  about 7 s after the stream closes; wait 10 s before measuring the other mode.
- The stream position advances with real time, also across lost sound. The player
  computes lateness from it, so never restart or stretch it. Lost sound is sized
  from Windows' own packet timestamps (`GetBuffer`'s QPC), never from arrival:
  after a hold-up, old packets and the first new one arrive together, and a
  position that is 60 ms short makes the player go silent for 2 s.
- **No queue on the PC, no throttle on the page.** Every packet goes to the
  player at once, and only the player decides what is too late. The earlier
  one-in-flight throttle in the page discarded 6 % of the sound whenever the
  phone rendered in blocks over 20 ms. The WebSocket path is bounded at 40 ms,
  which needs `writer_limit`: aiohttp otherwise lets 256 KB pile up.
- The server runs on `SelectorEventLoop`. Windows' default Proactor loop never
  reports a UDP socket closed with a send under way, so a phone that vanished
  stayed connected for good and Ctrl+C hung.
- `_hold_window_open()` keeps aiortc's private SCTP `_cwnd` at 512 KB. Stock, it
  sits near 4800 bytes and throttles this stream above 25 ms of round trip. This
  is why aiortc is pinned; recheck it when upgrading.
- The data channel is `ordered: false`, `maxRetransmits: 0`, label `pcm`. Old
  audio must never hold back or displace newer audio.
- No STUN/TURN: host candidates are enough on a LAN, and aiortc's default would
  contact Google. ICE is limited to the address the phone's own request came in
  on, because a VPN adapter otherwise joins the candidates.
- The config (`PCM_CONFIG`) comes in the `/pcm-offer` answer, or as the first
  WebSocket text message. After that binary = audio, text = ping/pong JSON.
- Transports are tried in order (data channel, WebSocket, WebRTC audio), each at
  most once per START and never two at a time. `openLink`/`closeLink` guard
  against callbacks of an earlier link. Once one has played, a break opens the same one
  again (`reconnect()`): falling back instead left people on TCP after every WiFi hiccup.
- The page counts silence in timer ticks, not by the clock. iOS freezes a page in the
  background, and the clock would then report a lost connection on every return. For
  the same reason `reconnect()` adds up the time it spent trying.
- A tap on the big button does what its label says (`press()`), never what the state
  would suggest: the state changes between the look and the tap, and STOP is next to all.
- **Every request with a foreign `Origin` is refused.** WebSockets have no same-origin
  rule, and a phone that accepted our certificate would let any website listen in. Edge
  blocks that by itself, so check it with a plain request, not in a browser.

### Player and Safari

- `base` (fastest recent trip) + `target` decide when a sample plays. Late sound is
  caught up with at most 0.4 % speed, or one cross-faded jump ahead. Never add a
  fixed prebuffer or a dead zone where excess delay may stay.
- **The player does not wait for the slowest packets.** `bestWait()` picks the
  `target` where another ms of delay costs more than the patches it saves
  (`PATCH_COST_MS`). `prepare()` makes frames final just before they play: real
  sound, or the last wave repeated where nothing came, blended back into the real
  sound. Waiting for at least 99.5 % of the packets, as before, cost 9 ms more on the
  recorded WiFi and did not sound cleaner. Do not write received sound into frames
  already final.
- **`base` rises at once when every packet of 50 ms came late** (`later` in
  `measure()`). Waiting for the 2 to 4 s minimum to forget cost 2.7 s of silence and
  then 10 s of extra delay when the audio clock runs ahead. That is how macOS takes out
  Game Mode's delay (it plays 10 % faster until it is gone), and most likely iOS too.
  Counted in waiting time, because packets that were held up arrive in one go.
  A silent radio counts as 30 ms at most, and "late" means more than half of `target`:
  without these two, `base` followed every pause on bad WiFi and sound was repeated.
- `base` may fall only 3 ms at once, unless early packets keep coming for 150 ms
  (`measure()`). After a held-up audio thread it otherwise drops a little with every
  packet, and the player patches for seconds.
- Travel time is counted to `nextFrame`, not `currentFrame`: between two render
  blocks WebKit already shows the next block, Chrome still the last. `currentFrame`
  made Safari wait 2.7 ms for nothing. `verify_player.mjs` checks both.
- Never learn from a packet while the audio thread is held up (`heldUp()`). The
  audio clock stands still then, the packet seems impossibly early, and `base`
  drops: up to 2 s of silence.
- **WebKit bug 293296**: a stalled audio thread leaves permanent hidden delay in
  Safari's output, shared by all contexts of the same sample rate. No API shows
  it. `watchOutput()` finds it from the wall clock, and the page swaps in a
  context with a never used sample rate (hardware rate + 1, + 2, …). So: load and
  compile everything while the context is still suspended, never while it runs.
- `resume()` must run inside the tap, before any `await`.
- `latencyHint` is ignored by Safari. `outputLatency` includes Bluetooth but not
  the hidden delay, and must be read repeatedly.
- AudioWorklet and Wake Lock need a secure context, hence the self-signed HTTPS.
  `--http` leaves only the WebRTC fallback on a phone.
- AirPods add about 130 to 180 ms over Bluetooth. Do not promise zero latency.
- **Open lead: the Bluetooth mode for calls (HFP).** `audioSession.type =
  "play-and-record"` makes WebKit set the category PlayAndRecord with mode VideoChat and
  both Bluetooth options (`AudioSessionIOS.mm`, `AudioSession::setCategoryOverride`), and
  iOS prefers HFP when a headset has both (Apple's page on `allowBluetoothA2DP`). No microphone is opened. Only evidence so far
  that this is faster: a forum post seen through a search result, iPhone 13 and AirPods
  Pro, iOS reporting 163 against 9 ms but only about 30 ms of real difference. So never
  trust `outputLatency` here, only `measure_ear.py --compare`. The price is mono at 24 kHz
  or less. If the number iOS reports does not move, HFP did not start, and the next thing
  to try is `getUserMedia`, which may also move the sound to the phone's speaker.
- **Open lead: iOS Game Mode, worth about 90 ms.** On macOS `bluetoothd` logs AirPods
  going from 151 to 60 ms when it turns on, also for sound that is not the game's
  (Apple forum thread 764070). Apple publishes no number, and iOS is not measured. It
  turns on only for a full-screen app marked as a game (`Info.plist`: games category,
  `LSSupportsGameMode`, before iOS 18.6 `GCSupportsGameMode`), never for Safari. So
  `measure_ear.py --game` lets a person open one over the page. PPSSPP fits: free, asks
  for Game Mode, and mixes with other sound by default (its `ios/PPSSPP-Info.plist`,
  `DefaultAudioMixWithOthers`). A game that does not mix interrupts the page, whose type
  `playback` goes on in the background (WebKit bug 261554, fixed in 2024). Only if this
  works is an own app, which is not needed for the test, worth building.
