# CLAUDE.md

Context for AI coding agents working on this project.

## What this is

A free, WiFi-only bridge that streams a Windows PC's system audio to an iPhone
(and from there to AirPods over normal Bluetooth). No iOS app: the phone plays
the stream in a plain Safari page. See `README.md` for user-facing docs.

```
                                        preferred: unordered/unreliable RTCDataChannel PCM → AudioWorklet
WASAPI loopback (pyaudiowpatch) ────────┼ fallback 1: /pcm WebSocket PCM → AudioWorklet
                                        fallback 2: aiortc → Opus/RTP → <audio>
```

## Files

- `server.py` — everything PC-side: capture thread, `POST /pcm-offer`
  DataChannel signaling, `GET /pcm` WebSocket, `LoopbackAudioTrack`, WebRTC
  audio signaling (`POST /offer`, aiortc offer/answer, no trickle ICE), and
  static serving. `/pcm-offer` includes the DataChannel stream config in its
  JSON answer; the channel itself carries only complete interleaved s16le
  chunks. `/pcm` sends its config as the first WebSocket text message. One
  process, ONE port (`--port`, 8080), normally HTTPS with an auto self-signed
  certificate.
- `index.html` — the receiver page. START prefers DataChannel PCM, then
  WebSocket PCM, then the recvonly WebRTC `<audio>` fallback, tearing down each
  failed path before trying the next. It labels the active transport and shows
  its corresponding buffer metrics.
- `pcm-player-worklet.js` — bounded PCM renderer. It resamples mono/stereo
  capture to the AudioContext rate, prebuffers before playback, emits silence
  on underrun, and periodically reports buffer/drop/underrun metrics.
- `requirements.txt` — pinned; tested on Python 3.12 / Windows 10.

## Run / verify

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python server.py            # prints the LAN URL(s) to open in Safari
.\.venv\Scripts\python server.py --list-devices
```

To verify changes without a phone, run `python verify.py` while the server is
running. Its default `--transport all` checks DataChannel PCM, WebSocket PCM,
and the existing WebRTC audio invariants. Use `--transport datachannel`,
`--transport pcm-ws`, or `--transport webrtc` to isolate a path. The legacy
`pcm` selector still means WebSocket PCM, and `both` retains its old WebSocket
PCM + WebRTC meaning. Both PCM checks validate config/framing, tone cadence,
and freshness; the DataChannel check also verifies `ordered == false` and
`maxRetransmits == 0`. WebRTC audio verification measures both a real tone and
silence and requires (a) packets/s ≈ 50, (b) zero PTS gaps, and (c) media-clock
span ≈ wall-clock span. Exit code 0 = healthy.

## Hard-won invariants — do not regress these

The scheduler in `LoopbackAudioTrack.recv()` is the heart of the project and
has been broken in two opposite ways already:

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

Other constraints:

- aiortc's Opus ptime is hard-coded to 20 ms (960 samples @ 48 kHz); capture
  matches that packet duration.
- `timeBeginPeriod(1)` is required — Windows' default ~15.6 ms timer
  granularity exceeds the scheduler's grace window.
- The depth-1 drop-stale queue in `LoopbackCapture` is the anti-buffering
  knob; do not deepen it to "fix" glitches.
- The preferred raw PCM transport is a browser-created RTCDataChannel with
  label `pcm`, `ordered: false`, and `maxRetransmits: 0`, negotiated through
  `POST /pcm-offer`. These W3C RTCDataChannel settings are intentional: old
  audio must not be retransmitted or hold newer chunks behind it. This avoids
  the WebSocket/TCP head-of-line stall while also bypassing Safari's WebRTC
  media jitter buffer. Do not make the channel ordered or reliable.
- Both raw PCM transports use this config object:
  `{"type":"config","format":"s16le","sampleRate":...,"channels":...,"chunkMs":...}`.
  For DataChannel PCM it is the `config` member of the `/pcm-offer` HTTP JSON
  answer; the unordered channel carries binary PCM only, so configuration
  cannot be reordered behind audio. For `GET /pcm`, it remains exactly the
  first WebSocket text message before binary audio. Each binary message is one
  complete capture chunk. Connections subscribe independently and must
  unsubscribe in `finally`.
- PCM must remain bounded end to end. Both transports use a depth-1 capture
  subscriber queue and read the newest chunk after each send. The DataChannel
  additionally checks aiortc's SCTP `bufferedAmount` against a two-chunk
  congestion threshold; the WebSocket handler does not add its own application
  FIFO. The worklet targets 40 ms, caps buffered source audio at 120 ms, and
  drops oldest samples back toward the target when over cap. Those stable
  values are shared by both raw PCM transports; do not lower them to chase
  latency or replace any drop-stale mechanism with an unbounded queue.
- The worklet preserves fractional resampling position across chunks/render
  quanta, handles mono or stereo and non-48-kHz capture, and outputs stereo.
  On underrun it renders zeros and re-enters prebuffering; it does not rapidly
  restart on every small chunk.
- PCM is not quality-reduced: DataChannel PCM and WebSocket PCM carry the same
  captured s16le sample rate/channel count. Only their delivery semantics
  differ. The WebRTC audio fallback encodes Opus.
- Raw PCM is available only when AudioContext and AudioWorklet setup succeeds.
  Try DataChannel PCM first, then WebSocket PCM, then WebRTC audio. The same
  progression is automatic if an already-active transport later dies; guard
  against stale close/error callbacks and never regress to a previously failed
  path within the same START run. AudioWorklet requires a secure context: phone
  LAN clients must use the HTTPS origin.
  `--http` and certificate-generation fallback leave playback available
  through WebRTC audio, but normally cannot use PCM on a phone. Each failed
  attempt must cleanly tear down before the next begins. Never run transports
  simultaneously; repeated START/cleanup must be idempotent.
- AirPods Bluetooth latency is a separate, device-dependent floor. Do not
  promise zero latency or a universal end-to-end millisecond number. Mobile
  browsers may suspend AudioWorklet playback in the background even when wake
  lock is requested.
- No STUN/TURN needed: host ICE candidates work for LAN-only Safari playback.
  Don't add them. HTTPS is required for the preferred AudioWorklet PCM path and
  for Screen Wake Lock because both require a secure context. A self-signed
  HTTPS origin provides one after the user accepts the certificate warning. If
  a cert can't be made, or the server is deliberately run with `--http`, WebRTC
  playback still works but PCM and wake lock normally do not on phone LAN
  origins. (Mic mode, which originally justified the cert, was removed.)
- The capture stream binds one device at startup; switching Windows' default
  output requires a server restart (documented user-facing).

<!-- ATELIER:COORDINATION:START -->
## Multi-agent coordination (Atelier)

You are one of several AI agents working concurrently via the **atelier** MCP server.
Tools: `whoami`, `file_claim`, `file_release`, `task_list`, `task_add`, `task_claim`, `task_update`, `worker_spawn`, `worker_send`, `worker_done`, `memory_set`, `memory_list`, `memory_backlinks`, `message_send`, `inbox`.

**First, call `whoami` (with your name)** to get your role and roster:
- **builder** → Implement features & write code. Default CLI: opencode. Call `worker_done` when finished.
- **reviewer** → Review changes for bugs/quality against team spec. Default CLI: antigravity. Report via `worker_done` / `message_send`.
- **coordinator** → Decompose goals (`task_add`), spawn workers (`worker_spawn`), supervise. Default CLI: codex. Do not edit code.

**Configured Worker Role Defaults**:
- `builder` → engine: `opencode`
- `reviewer` → engine: `antigravity`
- `coordinator` → engine: `codex`

**Team Isolation & Boundaries**:
- Team specifications are in `teams/<manager-name>/manager-report.md`. Workers read only their team directory. Codebase is at workspace root.
- **Before editing ANY file, call `file_claim` with its path.** If BLOCKED, pick other work or coordinate. Call `file_release` when done.
- Track progress via `task_list` / `task_update` and share decisions via `memory_set` with `[[wikilinks]]`.

**Teams & Namespacing**:
If your system prompt names a team, you belong to that team. Namespace ALL shared state by it: memory keys `team:<name>:...`, task titles `[<name>] ...`, and messages addressed within your team. Pass `team` in every `worker_spawn` call. Parallel teams never read each other's state.
<!-- ATELIER:COORDINATION:END -->
