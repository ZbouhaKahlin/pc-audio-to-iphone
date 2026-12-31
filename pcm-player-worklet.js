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
 * Corrections, from gentle to firm:
 *   - a speed change of at most MAX_SPEED, which also absorbs the difference
 *     between the PC's and the phone's clocks
 *   - a cross-faded jump ahead to the best matching spot, when over JUMP_MS late
 *   - silence with short fades, only when there is really nothing to play
 */

const PACKET_HEADER_BYTES = 16;
const HISTORY_S = 1.5;          // ring size: past audio (for jumps) + future audio
const BASE_WINDOW_S = 2;        // `base` is the minimum of the last 2 to 4 s
const BIN_MS = 1;               // jitter histogram resolution
const BINS = 250;
const MARGIN_MS = 2;            // on top of the measured jitter and one render block
const MIN_TARGET_MS = 6;
const MAX_TARGET_MS = 60;       // beyond this, gaps are better than more delay
// Share of packets that must arrive in time. Covering nearly all small jitter is
// cheap; covering every rare long stall would cost far more delay than it saves.
const QUANTILE = 0.995;
const SMALL_QUANTILE = 0.9997;
const SMALL_MS = 25;
const MEMORY_S = 8;             // how long the histogram remembers
const MAX_SPEED = 0.004;        // 0.4 %, about 7 cents: not audible
const SPEED_GAIN = 0.25;        // speed change per second of error
const JUMP_MS = 18;
const JUMP_COOLDOWN_MS = 250;
const JUMP_FADE_MS = 8;
const JUMP_SEARCH_MS = 5;
const EDGE_FADE_MS = 4;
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
    this.left = new Float32Array(this.size);
    this.right = new Float32Array(this.size);
    this.histogram = new Float32Array(BINS);
    this.underruns = 0;
    this.lostPackets = 0;
    this.latePackets = 0;
    this.jumps = 0;
    this.lastMetrics = currentFrame;
    this.configured = true;
    this.restart();
  }

  // Forget the timeline. Counters stay: they describe the whole session.
  restart() {
    this.writeEnd = -1;           // one past the newest frame received
    this.position = 0;            // next frame to play (fractional)
    this.playing = false;
    this.gain = 0;                // edge fade, 0..1
    this.speed = 0;
    this.fade = null;             // running cross-faded jump
    this.tail = null;             // fade-out after running dry
    this.lastJump = -Infinity;
    this.base = Infinity;
    this.baseNow = Infinity;
    this.baseBefore = Infinity;
    this.baseRotated = currentFrame;
    this.captureAt = null;        // [frame, PC clock in ms] of the newest packet
    this.learnedAt = Infinity;
    this.histogram.fill(0);
    this.histogramWeight = 0;
    this.histogramStep = 1;
    this.targetMs = 20;
    this.left.fill(0);
    this.right.fill(0);
  }

  // ------------------------------------------------------------- receiving
  receive(buffer) {
    const bytesPerFrame = this.channels * 2;
    const frames = Math.floor((buffer.byteLength - PACKET_HEADER_BYTES) / bytesPerFrame);
    if (frames <= 0 || frames > this.size / 4) return;
    const header = new DataView(buffer, 0, PACKET_HEADER_BYTES);
    const start = header.getFloat64(0, true);
    const capturedMs = header.getFloat64(8, true);
    if (!Number.isFinite(start)) return;

    const travel = currentFrame / sampleRate - start / this.rate;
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

    // Partly late counts as late: the gap it belongs in is already being played.
    if (this.playing && start < this.position + TAPS / 2) {
      this.latePackets += 1;
      return;
    }
    if (this.writeEnd >= 0 && start > this.writeEnd) {
      this.lostPackets += Math.round((start - this.writeEnd) / frames);
      this.patchHole(this.writeEnd, start);
    }
    const samples = new Int16Array(buffer, PACKET_HEADER_BYTES, frames * this.channels);
    const stride = this.channels;
    let index = this.wrap(start);
    for (let frame = 0; frame < frames; frame += 1) {
      const at = frame * stride;
      this.left[index] = samples[at] / 32768;
      this.right[index] = samples[at + stride - 1] / 32768;
      index = index + 1 === this.size ? 0 : index + 1;
    }
    if (this.hole && this.hole.end === start) this.finishHole(frames);
    if (start + frames > this.writeEnd) {
      this.writeEnd = start + frames;
      this.captureAt = [start, capturedMs];
    }
  }

  measure(travel, frames) {
    if (currentFrame - this.baseRotated > BASE_WINDOW_S * sampleRate) {
      this.baseBefore = this.baseNow;
      this.baseNow = Infinity;
      this.baseRotated = currentFrame;
    }
    if (travel < this.baseNow) this.baseNow = travel;
    this.base = Math.min(this.baseNow, this.baseBefore);

    const bin = Math.min(BINS - 1, Math.floor((travel - this.base) * 1000 / BIN_MS));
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
    const jitter = Math.max(
      this.quantile(QUANTILE),
      Math.min(SMALL_MS, this.quantile(SMALL_QUANTILE)),
    );
    const wanted = jitter + MARGIN_MS + 1000 * (128 + TAPS / 2) / sampleRate;
    this.targetMs = Math.min(this.maxTargetMs, Math.max(this.minTargetMs, wanted));
  }

  // Lateness in ms that this share of the remembered packets stayed under.
  quantile(share) {
    let above = this.histogramWeight * (1 - share);
    let bin = BINS - 1;
    while (bin > 0 && (above -= this.histogram[bin]) > 0) bin -= 1;
    return (bin + 1) * BIN_MS;
  }

  // A lost packet: bridge it by mirroring the sound on both sides, which has no
  // step at either edge. Until the far side is known, fade the near side out.
  patchHole(from, to) {
    const length = to - from;
    this.hole = { from, end: to };
    const fade = Math.min(length, Math.round(this.rate * EDGE_FADE_MS / 1000));
    for (let k = 0; k < length; k += 1) {
      const gain = k < fade ? 1 - k / fade : 0;
      const target = this.wrap(from + k);
      const source = this.wrap(from - 1 - Math.min(k, fade));
      this.left[target] = this.left[source] * gain;
      this.right[target] = this.right[source] * gain;
    }
  }

  finishHole(available) {
    const { from, end } = this.hole;
    this.hole = null;
    const fade = Math.min(end - from, available, Math.round(this.rate * EDGE_FADE_MS / 1000));
    for (let k = 1; k <= fade; k += 1) {
      const gain = 1 - (k - 1) / fade;
      const target = this.wrap(end - k);
      const source = this.wrap(end + k - 1);
      this.left[target] += this.left[source] * gain;
      this.right[target] += this.right[source] * gain;
    }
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
    const output = outputs[0];
    if (!output || output.length === 0) return true;
    const outLeft = output[0];
    const outRight = output[1] || output[0];
    outLeft.fill(0);
    outRight.fill(0);
    if (!this.configured || this.writeEnd < 0) return true;
    if (this.tail) this.playTail(outLeft, outRight, 0);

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
      this.playing = true;
      this.gain = 0;
      this.speed = 0;
      this.fade = null;
      this.port.postMessage({ type: "playing", streamId: this.streamId });
    }

    const error = (ideal - this.position) / this.rate;       // > 0: running late
    // Only ever forward: slowing down is gentler than repeating sound.
    if (!this.fade && error * 1000 > JUMP_MS &&
        currentFrame - this.lastJump > JUMP_COOLDOWN_MS / 1000 * sampleRate) {
      this.jump(ideal);
    }
    const wantedSpeed = Math.max(-MAX_SPEED, Math.min(MAX_SPEED, error * SPEED_GAIN));
    this.speed += (wantedSpeed - this.speed) * 0.05;         // no sudden pitch steps
    const step = ratio * (1 + this.speed);
    const edge = 1 / (sampleRate * EDGE_FADE_MS / 1000);

    for (let i = 0; i < outLeft.length; i += 1) {
      const room = this.writeEnd - this.position - TAPS / 2;
      if (room <= 0) {
        this.underruns += 1;
        this.playing = false;
        this.fade = null;
        this.tail = { position: this.position - ratio, gain: this.gain };
        this.playTail(outLeft, outRight, i);
        break;
      }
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

  // Nothing left to play: run the last few milliseconds backwards while fading
  // out, so the stop does not click. May take more than one block.
  playTail(outLeft, outRight, from) {
    const edge = 1000 / (sampleRate * EDGE_FADE_MS);
    for (let i = from; i < outLeft.length && this.tail; i += 1) {
      this.read(this.tail.position);
      outLeft[i] += this.outL * this.tail.gain;
      outRight[i] += this.outR * this.tail.gain;
      this.tail.position -= this.rate / sampleRate;
      this.tail.gain -= edge;
      if (this.tail.gain <= 0) this.tail = null;
    }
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
      underruns: this.underruns,
      lostPackets: this.lostPackets,
      latePackets: this.latePackets,
      jumps: this.jumps,
    });
  }
}

registerProcessor("pcm-player", PcmPlayerProcessor);
