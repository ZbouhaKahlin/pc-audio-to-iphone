"use strict";

/*
 * Adaptive low-delay PCM player.
 *
 * Every packet says where it belongs in the stream (`frame`, counted at the
 * source rate). From that and its arrival time the player learns two things:
 *
 *   base    the fastest trip a packet made recently
 *   target  how much later than that the slow packets arrive (the jitter)
 *
 * and it plays each sample exactly `target` after its fastest possible moment.
 * Calm Wi-Fi therefore gets a very small buffer, rough Wi-Fi a larger one, and
 * the extra delay is given back as soon as the Wi-Fi calms down.
 *
 * It does not wait for the slowest packets. When a piece is missing at the moment
 * it is due, late or lost alike, the player continues the sound from what it just
 * played (see prepare()), and blends the real sound back in when that arrives. A
 * few milliseconds of this are hard to hear; waiting for them would delay
 * everything, always.
 *
 * Corrections, from gentle to firm:
 *   - a speed change of at most MAX_SPEED, which also absorbs the difference
 *     between the PC's and the phone's clocks
 *   - a cross-faded jump ahead to the best matching spot, when over JUMP_MS late
 *   - silence, only after PATCH_HOLD_MS + PATCH_FADE_MS without any sound
 */

const PACKET_HEADER_BYTES = 20;
const HISTORY_S = 1.5;          // ring size: past audio (for jumps) + future audio
const BASE_WINDOW_S = 2;        // `base` is the minimum of the last 2 to 4 s
const TOO_EARLY_MS = 3;         // `base` may drop this much per BELIEVE_MS. Faster
const BELIEVE_MS = 150;         // packets count once they have kept coming that long
const LATER_MS = 4;             // `base` rises at once when every packet was this much
const LATER_RUN_MS = 50;        // slower for this long
const LATER_PAUSE_MS = 15;      // nothing came for longer: of that pause,
const LATER_PAUSE_COUNTS_MS = 30; // only this much counts as "this long"
const BIN_MS = 0.5;             // jitter histogram resolution
const BINS = 500;
const MARGIN_MS = 1;            // on top of the measured jitter
const MIN_TARGET_MS = 1.5;
const MAX_TARGET_MS = 60;       // beyond this, gaps are better than more delay
const PATCH_COST_MS = 800;      // patching 1 % of the sound is as bad as 8 ms delay
const MEMORY_S = 8;             // how long the histogram remembers
const MAX_SPEED = 0.004;        // 0.4 %, about 7 cents: not audible
const SPEED_GAIN = 0.25;        // speed change per second of error
const JUMP_MS = 18;
const JUMP_BACK_MS = 6;         // only while patches show that we play too early
const JUMP_COOLDOWN_MS = 250;
const JUMP_BACK_COOLDOWN_MS = 60;
const JUMP_FADE_MS = 8;
const JUMP_SEARCH_MS = 5;
const EDGE_FADE_MS = 4;
const PATCH_HOLD_MS = 12;       // a patch keeps its volume this long,
const PATCH_FADE_MS = 40;       // then fades to silence over this long
const PATCH_TEMPLATE_MS = 6;
const PATCH_MIN_LAG_MS = 2.5;
const PATCH_MAX_LAG_MS = 14;
const PATCH_JOIN_MS = 1.5;      // smooths the step into a patch
const PATCH_BLEND_MS = 4;       // back into the real sound
const GAP_MS = 20;              // a patch longer than this is counted as a gap
const RESYNC_MS = 400;          // timeline moved this much: start over
const LEARN_MS = 250;           // listen to the network this long before playing
const HICCUP_MS = 20;           // our own thread is this late: see watchOutput()
const STEADY_WINDOWS = 5;

// Windowed-sinc interpolation. Linear interpolation audibly dulls the treble
// as soon as the playback speed is not exactly 1.
const TAPS = 16;
const PHASES = 256;
const SINC = (() => {
  const table = new Float32Array((PHASES + 1) * TAPS);
  for (let phase = 0; phase <= PHASES; phase += 1) {
    const fraction = phase / PHASES;
    let sum = 0;
    for (let tap = 0; tap < TAPS; tap += 1) {
      const x = tap - (TAPS / 2 - 1) - fraction;
      const sinc = x === 0 ? 1 : Math.sin(Math.PI * x) / (Math.PI * x);
      const w = (x + TAPS / 2) / TAPS;
      const window = w <= 0 || w >= 1
        ? 0
        : 0.42 - 0.5 * Math.cos(2 * Math.PI * w) + 0.08 * Math.cos(4 * Math.PI * w);
      table[phase * TAPS + tap] = sinc * window;
      sum += sinc * window;
    }
    for (let tap = 0; tap < TAPS; tap += 1) table[phase * TAPS + tap] /= sum;
  }
  return table;
})();

class PcmPlayerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.configured = false;
    this.streamId = 0;
    this.nextFrame = 0;           // the block after the last one we rendered
    this.lagPeak = -Infinity;     // see watchOutput()
    this.lagMean = null;
    this.windowStart = 0;
    this.windowDrop = 0;
    this.windowRise = 0;
    this.riseBefore = 0;
    this.oddWindows = 0;
    this.oddMs = 0;
    this.stallMs = 0;
    this.burstMs = Infinity;
    this.port.onmessage = (event) => this.handleMessage(event.data || {});
  }

  handleMessage(message) {
    if (message.type === "config") {
      this.configure(message);
    } else if (message.type === "audio") {
      if (this.configured && message.streamId === this.streamId) this.receive(message.buffer);
    } else if (message.type === "reset") {
      if (this.configured) this.restart();
      this.configured = false;
    }
  }

  configure(message) {
    const rate = Number(message.sampleRate);
    const channels = Number(message.channels);
    if (!(rate > 0) || (channels !== 1 && channels !== 2)) return;
    this.minTargetMs = Number(message.minTargetMs) || MIN_TARGET_MS;
    this.maxTargetMs = Number(message.maxTargetMs) || MAX_TARGET_MS;
    if (this.configured && message.streamId === this.streamId &&
        rate === this.rate && channels === this.channels) return;   // only a new mode
    this.rate = rate;
    this.channels = channels;
    this.streamId = message.streamId;
    this.size = Math.ceil(rate * HISTORY_S);
    this.gapFrames = Math.round(rate * GAP_MS / 1000);
    this.left = new Float32Array(this.size);
    this.right = new Float32Array(this.size);
    this.arrived = new Float64Array(this.size);   // which frame each slot really holds
    this.histogram = new Float32Array(BINS);
    this.gaps = 0;
    this.patchedFrames = 0;
    this.lostPackets = 0;
    this.latePackets = 0;
    this.jumps = 0;
    this.lastMetrics = currentFrame;
    this.configured = true;
    this.restart();
  }

  // Forget the timeline. Counters stay: they describe the whole session.
  restart() {
    this.tail = this.playing ? this.fadingTail() : null;
    this.writeEnd = -1;           // one past the newest frame received
    this.position = 0;            // next frame to play (fractional)
    this.playing = false;
    this.gain = 0;                // edge fade, 0..1
    this.speed = 0;
    this.fade = null;             // running cross-faded jump
    this.prepared = 0;            // everything before this frame is final
    this.patch = null;            // running patch
    this.lastJump = -Infinity;
    this.base = Infinity;
    this.baseNow = Infinity;
    this.baseBefore = Infinity;
    this.baseRotated = currentFrame;
    this.baseBelieved = Infinity;
    this.believedFrames = 0;
    this.earlyFrames = 0;
    this.later = [];              // [travel, frames] of packets not judged yet
    this.laterSince = 0;
    this.lastPacket = 0;
    this.lastLater = -Infinity;
    this.lastPatch = -Infinity;
    this.captureAt = null;        // [frame, PC clock in ms] of the newest packet
    this.learnedAt = Infinity;
    this.histogram.fill(0);
    this.histogramWeight = 0;
    this.histogramStep = 1;
    this.targetMs = 20;
    this.left.fill(0);
    this.right.fill(0);
    this.arrived.fill(-1);
  }

  // ------------------------------------------------------------- receiving
  receive(buffer) {
    const bytesPerFrame = this.channels * 2;
    if (buffer.byteLength <= PACKET_HEADER_BYTES) return;
    const header = new DataView(buffer, 0, PACKET_HEADER_BYTES);
    const start = header.getFloat64(0, true);
    const capturedMs = header.getFloat64(8, true);
    const repeated = header.getUint32(16, true);  // frames of the packet before this one
    const frames = Math.floor((buffer.byteLength - PACKET_HEADER_BYTES) / bytesPerFrame) - repeated;
    if (!Number.isFinite(start) || frames <= 0 || frames > this.size / 4) return;

    // Counted to the next block, the first that can use this packet. Between two
    // blocks `currentFrame` is already that block in Safari, but the last one in Chrome.
    const travel = this.nextFrame / sampleRate - start / this.rate;
    if (this.writeEnd >= 0 && (
      (this.base < Infinity && Math.abs(travel - this.base) * 1000 > RESYNC_MS) ||
      Math.abs(start - this.writeEnd) > this.size / 4
    )) this.restart();

    // While our own thread is held up, `currentFrame` stands still and packets
    // seem to arrive impossibly early. Learning from that would leave the player
    // waiting for sound that does not exist yet, silent for seconds.
    if (!this.heldUp()) {
      this.measure(travel, frames);
      if (this.learnedAt === Infinity) this.learnedAt = currentFrame + LEARN_MS / 1000 * sampleRate;
    }

    if (this.writeEnd >= 0) {
      const missing = start - repeated - this.writeEnd;
      if (missing > 0) this.lostPackets += Math.round(missing / frames);
      else if (start < this.writeEnd) this.lostPackets = Math.max(0, this.lostPackets - 1);
    }
    // Whatever was due before now has been patched already.
    const from = start - repeated;
    const first = this.playing ? Math.max(from, this.prepared) : from;
    if (first > start) this.latePackets += 1;
    const samples = new Int16Array(buffer, PACKET_HEADER_BYTES, (repeated + frames) * this.channels);
    const stride = this.channels;
    let index = this.wrap(first);
    for (let frame = first; frame < start + frames; frame += 1) {
      const at = (frame - from) * stride;
      this.left[index] = samples[at] / 32768;
      this.right[index] = samples[at + stride - 1] / 32768;
      this.arrived[index] = frame;
      index = index + 1 === this.size ? 0 : index + 1;
    }
    if (start + frames > this.writeEnd) {
      this.writeEnd = start + frames;
      this.captureAt = [start, capturedMs];
    }
  }

  measure(travel, frames) {
    // Wi-Fi does not suddenly get faster. A run of early packets means that our
    // own thread has just been held up, or that the audio clock really moved.
    const longEnough = BELIEVE_MS / 1000 * this.rate;
    if (this.playing && (this.baseBelieved - travel) * 1000 > TOO_EARLY_MS) {
      this.earlyFrames += frames;
      if (this.earlyFrames < longEnough) return;
      this.believedFrames = longEnough;
    }
    this.earlyFrames = 0;
    if (currentFrame - this.baseRotated > BASE_WINDOW_S * sampleRate) {
      this.baseBefore = this.baseNow;
      this.baseNow = Infinity;
      this.baseRotated = currentFrame;
    }
    if (travel < this.baseNow) this.baseNow = travel;
    this.base = Math.min(this.baseNow, this.baseBefore);
    this.believedFrames += frames;
    if (!this.playing || this.believedFrames >= longEnough) {
      this.baseBelieved = this.base;
      this.believedFrames = 0;
    }

    // Packets that were held up come in one go, and the last of them is fast again.
    // When none is for a while, the way has become longer, or the audio clock ran ahead:
    // Apple plays 10 % faster for a second when Game Mode takes delay out of AirPods.
    // Until that is clear, these packets say nothing about the jitter.
    const pause = LATER_PAUSE_MS + (this.burstMs < Infinity ? this.burstMs : 0);
    if (!this.later.length) this.laterSince = currentFrame;
    else if ((currentFrame - this.lastPacket) * 1000 / sampleRate > pause) {
      // The radio was silent. That is one late packet, not a long run of them.
      const counts = LATER_PAUSE_COUNTS_MS / 1000 * sampleRate;
      this.laterSince = Math.max(this.laterSince, currentFrame - counts);
    }
    this.lastPacket = currentFrame;
    this.later.push([travel, frames]);
    // On WiFi known to be uneven, a few late packets in a row are nothing new.
    if ((travel - this.base) * 1000 > Math.max(LATER_MS, this.targetMs / 2)) {
      if (currentFrame - this.laterSince < LATER_RUN_MS / 1000 * sampleRate) return;
      // The newer half: while the clock still runs ahead, the older ones are outdated.
      const newer = this.later.slice(this.later.length >> 1);
      this.base = Math.min(...newer.map(([each]) => each));
      this.baseNow = this.baseBelieved = this.base;
      this.baseBefore = Infinity;
      this.baseRotated = currentFrame;
      this.lastLater = currentFrame;
    }
    for (const [each, count] of this.later) this.remember(Math.max(0, each - this.base), count);
    this.later.length = 0;
    const wanted = this.bestWait() + MARGIN_MS + 1000 * (TAPS / 2 + 1) / this.rate;
    this.targetMs = Math.min(this.maxTargetMs, Math.max(this.minTargetMs, wanted));
  }

  remember(jitter, frames) {
    const bin = Math.min(BINS - 1, Math.floor(jitter * 1000 / BIN_MS));
    const keep = 1 - frames / (MEMORY_S * this.rate);
    // Growing the new entry instead of shrinking all old ones is the same
    // forgetting curve for one addition per packet.
    this.histogramStep = this.histogramStep / keep;
    this.histogram[bin] += this.histogramStep;
    this.histogramWeight += this.histogramStep;
    if (this.histogramStep > 1e6) {
      let weight = 0;
      for (let i = 0; i < BINS; i += 1) {
        this.histogram[i] /= this.histogramStep;
        weight += this.histogram[i];
      }
      this.histogramWeight = weight;
      this.histogramStep = 1;
    }
  }

  // How long to wait for late packets, in ms: where one more millisecond of delay
  // stops being worth the patches it would save.
  bestWait() {
    let late = this.histogramWeight;
    let best = 0;
    let lowest = Infinity;
    for (let bin = 0; bin < BINS && late > 0; bin += 1) {
      late -= this.histogram[bin];
      const wait = (bin + 1) * BIN_MS;
      const cost = wait + PATCH_COST_MS * Math.max(0, late) / this.histogramWeight;
      if (cost < lowest) { lowest = cost; best = wait; }
      if (wait > lowest) break;
    }
    return best;
  }

  // -------------------------------------------------------------- patching
  // Make every frame before `end` final: real sound where it arrived, a patch
  // where it did not, and a blend from the patch into the sound after it.
  prepare(end) {
    for (let frame = this.prepared; frame < end; frame += 1) {
      const index = this.wrap(frame);
      const real = this.arrived[index] === frame;
      if (real && !this.patch) continue;
      if (!real) {
        if (!this.patch || this.patch.blended) this.startPatch(frame);
        this.patch.missing += 1;
        this.lastPatch = currentFrame;
        if (this.patch.missing === this.gapFrames) this.gaps += 1;
      }
      const patch = this.patch;
      this.patchSample(frame - patch.from);
      if (real) {
        const mix = 1 - (patch.blended + 1) / (patch.blend + 1);
        this.left[index] += (this.patchL - this.left[index]) * mix;
        this.right[index] += (this.patchR - this.right[index]) * mix;
        patch.blended += 1;
        if (patch.blended >= patch.blend) this.patch = null;
      } else {
        const join = Math.max(0, 1 - (frame - patch.from) / patch.join);
        this.left[index] = this.patchL + patch.stepL * join;
        this.right[index] = this.patchR + patch.stepR * join;
        this.patchedFrames += 1;
      }
    }
    this.prepared = Math.max(this.prepared, end);
  }

  // Find how long the most recent wave is, so that repeating it continues the
  // sound: the lag at which the last few milliseconds match what came before.
  startPatch(from) {
    const ms = this.rate / 1000;
    const template = Math.round(PATCH_TEMPLATE_MS * ms);
    const shortest = Math.round(PATCH_MIN_LAG_MS * ms);
    const longest = Math.round(PATCH_MAX_LAG_MS * ms);
    const score = (lag) => {
      let dot = 0;
      let energy = 1e-9;
      for (let k = 1; k <= template; k += 3) {
        const x = this.wrap(from - k);
        const y = this.wrap(from - k - lag);
        const now = this.left[x] + this.right[x];
        const then = this.left[y] + this.right[y];
        dot += now * then;
        energy += then * then;
      }
      return dot / Math.sqrt(energy);
    };
    let lag = longest;
    let best = -Infinity;
    for (let candidate = longest; candidate >= shortest; candidate -= 4) {
      const value = score(candidate);
      if (value > best) { best = value; lag = candidate; }
    }
    const near = lag;
    for (let candidate = near - 3; candidate <= near + 3; candidate += 1) {
      const value = score(candidate);
      if (value > best) { best = value; lag = candidate; }
    }
    const patch = {
      from, lag, missing: 0, blended: 0,
      blend: Math.round(PATCH_BLEND_MS * ms),
      join: Math.round(PATCH_JOIN_MS * ms),
      stepL: 0, stepR: 0,
    };
    this.patch = patch;
    // What is left of a step between the last sample and the patch fades out.
    const before = this.wrap(from - 1);
    this.patchSample(-1);
    patch.stepL = this.left[before] - this.patchL;
    patch.stepR = this.right[before] - this.patchR;
  }

  // Sample `k` of the endlessly repeated last wave, into this.patchL/patchR.
  patchSample(k) {
    const { from, lag } = this.patch;
    const ms = this.rate / 1000;
    const phase = k < 0 ? k + lag : k % lag;
    const at = this.wrap(from - lag + phase);
    this.patchL = this.left[at];
    this.patchR = this.right[at];
    // The end of the wave leans towards what came before its start, so that the
    // next repetition follows without a step.
    const lean = (phase - lag * 0.75) / (lag * 0.25);
    if (lean > 0) {
      const earlier = this.wrap(from - 2 * lag + phase);
      this.patchL += (this.left[earlier] - this.patchL) * lean;
      this.patchR += (this.right[earlier] - this.patchR) * lean;
    }
    const gain = Math.min(1, Math.max(0, 1 - (k / ms - PATCH_HOLD_MS) / PATCH_FADE_MS));
    this.patchL *= gain;
    this.patchR *= gain;
  }

  // --------------------------------------------------------------- playing
  wrap(frame) {
    const index = frame % this.size;
    return index < 0 ? index + this.size : index;
  }

  // Interpolated stereo sample at a fractional position, into this.outL/outR.
  read(position) {
    const whole = Math.floor(position);
    const fraction = position - whole;
    if (fraction < 1e-7) {
      const index = this.wrap(whole);
      this.outL = this.left[index];
      this.outR = this.right[index];
      return;
    }
    const phase = fraction * PHASES;
    const row = Math.floor(phase);
    const mix = phase - row;
    const a = row * TAPS;
    const b = a + TAPS;
    let index = this.wrap(whole - (TAPS / 2 - 1));
    let l = 0;
    let r = 0;
    for (let tap = 0; tap < TAPS; tap += 1) {
      const c = SINC[a + tap] + (SINC[b + tap] - SINC[a + tap]) * mix;
      l += this.left[index] * c;
      r += this.right[index] * c;
      index = index + 1 === this.size ? 0 : index + 1;
    }
    this.outL = l;
    this.outR = r;
  }

  // Move playback to about `wanted`, choosing the nearby spot whose waveform
  // matches what is playing now, and cross-fade into it.
  jump(wanted) {
    const search = Math.round(this.rate * JUMP_SEARCH_MS / 1000);
    const length = Math.round(this.rate * JUMP_FADE_MS / 1000);
    const newest = this.writeEnd - length * 1.01 - TAPS;
    const oldest = Math.max(this.writeEnd - this.size + length * 2, 0);
    const from = Math.floor(this.position);
    this.prepare(from + length + TAPS);           // what it is compared with
    let best = null;
    let bestScore = -Infinity;
    for (let offset = -search; offset <= search; offset += 3) {
      const candidate = Math.floor(wanted) + offset;
      if (candidate > newest || candidate < oldest) continue;
      let dot = 0;
      let energy = 1e-9;
      for (let k = 0; k < length; k += 4) {
        const x = this.wrap(from + k);
        const y = this.wrap(candidate + k);
        const now = this.left[x] + this.right[x];
        const then = this.left[y] + this.right[y];
        dot += now * then;
        energy += then * then;
      }
      const score = dot / Math.sqrt(energy);
      if (score > bestScore) {
        bestScore = score;
        best = candidate;
      }
    }
    if (best === null || Math.abs(best - from) < length / 2) return;
    this.fade = { position: best, done: 0, length };
    this.lastJump = currentFrame;
    this.jumps += 1;
  }

  /*
   * Safari keeps a hidden queue behind this processor. When our thread is late
   * by S ms the phone plays silence, then still plays everything it missed, so
   * all later sound stays S ms late until that output is thrown away (WebKit
   * bug 293296). No browser API reports it, but it leaves a trace: the wall
   * clock runs ahead of the audio clock, then a burst of calls catches up. The
   * size of that catch-up, minus the normal burst size, is the hidden delay.
   *
   * Two things look alike and must not count: a corrected phone clock drops
   * without rising first, and a phone that starts rendering in larger bursts
   * keeps doing so.
   */
  watchOutput() {
    const wall = Date.now();
    const lag = wall - currentFrame * 1000 / sampleRate;
    if (this.lagMean === null) this.lagMean = lag;
    this.windowRise = Math.max(this.windowRise, lag - this.lagMean);
    // Blocks are rendered in bursts, so the clocks are compared on average.
    this.lagMean = Math.abs(lag - this.lagMean) > 100
      ? lag
      : this.lagMean + (lag - this.lagMean) * 0.01;
    this.lagPeak = Math.max(this.lagPeak, lag);
    this.windowDrop = Math.max(this.windowDrop, this.lagPeak - lag);
    if (wall >= this.windowStart && wall - this.windowStart < 400) return;
    if (this.windowStart) this.judgeWindow();
    this.windowStart = wall;
    this.windowDrop = 0;
    this.riseBefore = this.windowRise;
    this.windowRise = 0;
    this.lagPeak = lag;
  }

  judgeWindow() {
    this.burstMs = Math.min(this.burstMs, this.windowDrop);
    const extra = Math.min(
      this.windowDrop - this.burstMs,
      Math.max(this.windowRise, this.riseBefore),
    );
    if (extra > HICCUP_MS) {
      this.oddMs = Math.max(this.oddMs, extra);
      this.oddWindows += 1;
      if (this.oddWindows < STEADY_WINDOWS) return;
      this.burstMs = this.windowDrop;       // not a stall: this is its new normal
    } else {
      this.stallMs = Math.max(this.stallMs, this.oddMs, extra);
    }
    this.oddMs = 0;
    this.oddWindows = 0;
    this.port.postMessage({ type: "output", stallMs: this.stallMs, burstMs: this.burstMs });
  }

  // Is the audio thread behind the wall clock by more than its usual rhythm?
  heldUp() {
    if (this.lagMean === null) return false;
    const behind = Date.now() - currentFrame * 1000 / sampleRate - this.lagMean;
    return behind > HICCUP_MS + (this.burstMs < Infinity ? this.burstMs : 0);
  }

  process(_inputs, outputs) {
    this.watchOutput();
    this.nextFrame = currentFrame + 128;
    const output = outputs[0];
    if (!output || output.length === 0) return true;
    const outLeft = output[0];
    const outRight = output[1] || output[0];
    outLeft.fill(0);
    outRight.fill(0);
    if (this.tail) this.playTail(outLeft, outRight);
    if (!this.configured || this.writeEnd < 0) return true;

    const now = currentFrame / sampleRate;
    // Where playback should be: `target` behind the fastest possible moment.
    const ideal = (now - this.base - this.targetMs / 1000) * this.rate;
    const ratio = this.rate / sampleRate;
    const need = outLeft.length * ratio * (1 + MAX_SPEED) + TAPS / 2 + 1;

    if (!this.playing) {
      if (currentFrame < this.learnedAt || ideal + need > this.writeEnd) {
        this.reportMetrics();
        return true;
      }
      this.position = Math.max(ideal, this.writeEnd - this.size / 2);
      this.prepared = Math.floor(this.position) - TAPS;
      this.playing = true;
      this.gain = 0;
      this.speed = 0;
      this.fade = null;
      this.port.postMessage({ type: "playing", streamId: this.streamId });
    }

    const error = (ideal - this.position) / this.rate;       // > 0: running late
    // Back only when it is needed now: slowing down is gentler than repeating sound.
    const since = (frame) => (currentFrame - frame) * 1000 / sampleRate;
    const back = since(this.lastLater) < 100 ? LATER_MS : since(this.lastPatch) < 100 ? JUMP_BACK_MS : Infinity;
    if (!this.fade && (
      (error * 1000 > JUMP_MS && since(this.lastJump) > JUMP_COOLDOWN_MS) ||
      (error * 1000 < -back && since(this.lastJump) > JUMP_BACK_COOLDOWN_MS)
    )) this.jump(ideal);
    const wantedSpeed = Math.max(-MAX_SPEED, Math.min(MAX_SPEED, error * SPEED_GAIN));
    this.speed += (wantedSpeed - this.speed) * 0.05;         // no sudden pitch steps
    const step = ratio * (1 + this.speed);
    const edge = 1 / (sampleRate * EDGE_FADE_MS / 1000);

    const furthest = this.fade ? Math.max(this.fade.position, this.position) : this.position;
    this.prepare(Math.ceil(furthest + need));

    for (let i = 0; i < outLeft.length; i += 1) {
      if (this.gain < 1) this.gain = Math.min(1, this.gain + edge);
      this.read(this.position);
      let l = this.outL;
      let r = this.outR;
      if (this.fade) {
        this.read(this.fade.position);
        const mix = this.fade.done / this.fade.length;
        l += (this.outL - l) * mix;
        r += (this.outR - r) * mix;
        this.fade.position += step;
        this.fade.done += 1;
        if (this.fade.done >= this.fade.length) {
          this.position = this.fade.position - step;
          this.fade = null;
        }
      }
      outLeft[i] += l * this.gain;
      outRight[i] += r * this.gain;
      this.position += step;
    }
    this.reportMetrics();
    return true;
  }

  // Starting over in the middle of a sound: run its last few milliseconds
  // backwards while fading out, so that the stop does not click.
  fadingTail() {
    const length = Math.round(sampleRate * EDGE_FADE_MS / 1000);
    const tail = { left: new Float32Array(length), right: new Float32Array(length), at: 0 };
    for (let k = 0; k < length; k += 1) {
      this.read(this.position - (k + 1) * this.rate / sampleRate);
      const gain = this.gain * (1 - (k + 1) / length);
      tail.left[k] = this.outL * gain;
      tail.right[k] = this.outR * gain;
    }
    return tail;
  }

  playTail(outLeft, outRight) {
    const tail = this.tail;
    for (let i = 0; i < outLeft.length && tail.at < tail.left.length; i += 1, tail.at += 1) {
      outLeft[i] += tail.left[tail.at];
      outRight[i] += tail.right[tail.at];
    }
    if (tail.at >= tail.left.length) this.tail = null;
  }

  reportMetrics() {
    if (currentFrame - this.lastMetrics < sampleRate / 2) return;
    this.lastMetrics = currentFrame;
    // PC clock at which the sample being played right now was captured. The page
    // turns this into a real "PC to player" delay with its clock offset.
    const playingCapturedMs = this.captureAt && this.playing
      ? this.captureAt[1] + (this.position - this.captureAt[0]) * 1000 / this.rate
      : null;
    this.port.postMessage({
      type: "metrics",
      streamId: this.streamId,
      wallMs: this.lagMean + currentFrame * 1000 / sampleRate,
      playingCapturedMs,
      bufferedMs: this.playing ? Math.max(0, this.writeEnd - this.position) * 1000 / this.rate : 0,
      targetMs: this.targetMs,
      speed: this.speed,
      gaps: this.gaps,
      patchedMs: this.patchedFrames * 1000 / this.rate,
      lostPackets: this.lostPackets,
      latePackets: this.latePackets,
      jumps: this.jumps,
    });
  }
}

registerProcessor("pcm-player", PcmPlayerProcessor);
