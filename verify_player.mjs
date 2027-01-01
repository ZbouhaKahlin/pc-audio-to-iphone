// Runs the real pcm-player-worklet.js against repeatable WiFi models, without a
// browser or a phone:   node verify_player.mjs
//
// The test signal is a ramp whose value says when it was captured, so the delay
// is read from the sound itself. A second run with a sine looks for clicks.
import fs from "node:fs";
import os from "node:os";
import vm from "node:vm";
import { Worker, isMainThread, parentPort } from "node:worker_threads";

const RATE = 48000;
const SECONDS = 30;
const EVENT_AT = 15000;          // ms: when the special thing of a check happens
const LOWEST = { minTargetMs: 1.5, maxTargetMs: 60 };
const HEADER = 20;
const FEWER_GAPS = { minTargetMs: 60, maxTargetMs: 150 };
// 12 s of round trips to a phone on a home WiFi, at this stream's packet rate, in
// 0.1 ms; null means no answer. Round trips, so the way there alone is shorter.
const RECORDED = { trace: JSON.parse(fs.readFileSync(new URL("./wifi_trace.json", import.meta.url), "utf8")) };
const source = fs.readFileSync(new URL("./pcm-player-worklet.js", import.meta.url), "utf8");

// base + exponential jitter in ms, now and then a stall that holds everything
// back and then delivers it at once, as phone radios do.
// `packet` is in frames; `burst` is how many Windows hands over at once.
const CALM = { base: 2, jitter: 1 };
const TYPICAL = { base: 3, jitter: 2, stallEvery: 4, stall: [15, 45], loss: 0.001 };
const BAD = { base: 4, jitter: 4, stallEvery: 2, stall: [30, 110], loss: 0.005 };

function random(seed) {
  let s = seed >>> 0;
  return () => {
    s = (s + 0x6d2b79f5) >>> 0;
    let t = Math.imul(s ^ (s >>> 15), 1 | s);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function arrivals(net, seed, driftPpm, packet, burst, slowerMs) {
  const chance = random(seed);
  const stallChance = random(seed + 99);
  const stalls = [];
  for (let t = 1500; net.stallEvery && t < SECONDS * 1000;) {
    t -= Math.log(1 - stallChance()) * net.stallEvery * 1000;
    stalls.push([t, t + net.stall[0] + stallChance() * (net.stall[1] - net.stall[0])]);
  }
  for (let t = 1500; net.pauseMs && t < SECONDS * 1000; t += 1000) stalls.push([t, t + net.pauseMs]);
  const packets = [];
  let last = 0;
  const burstMs = (packet * burst * 1000) / RATE;
  for (let i = 0; (i * packet) / RATE < SECONDS; i += 1) {
    const sent = (Math.floor(i / burst) + 1) * burstMs * (1 + driftPpm / 1e6);
    const recorded = net.trace && net.trace[i % net.trace.length];
    if (net.trace ? recorded === null : chance() < (net.loss || 0)) continue;
    let at = sent + (net.trace ? recorded / 10 : net.base - Math.log(1 - chance()) * net.jitter);
    if (sent > EVENT_AT) at += slowerMs;
    for (const [from, to] of stalls) if (at >= from && at < to) at = to;
    last = Math.max(last, at);
    packets.push({ frame: i * packet, at: last });
  }
  return packets;
}

function play({
  net, seed = 1, mode = LOWEST, driftPpm = 0, block = 256, sine = false, freezeMs = 0,
  packet = 128, burst = 1, stallMs = 0, clockStepMs = 0, growBlock = 0, newMode = null,
  safari = false, earShiftMs = 0, slowerMs = 0,
}) {
  let Player;
  let wall = 0;
  const world = {
    ArrayBuffer, DataView, Int16Array, Float32Array, Float64Array, Date: { now: () => wall },
    sampleRate: RATE, currentFrame: 0, currentTime: 0,
    AudioWorkletProcessor: class {
      constructor() { this.port = { sent: [], postMessage(m) { this.sent.push(m); } }; }
    },
    registerProcessor: (_name, type) => { Player = type; },
  };
  vm.createContext(world);
  vm.runInContext(source, world);
  const player = new Player();
  const send = (data) => player.port.onmessage({ data });
  send({ type: "config", sampleRate: RATE, channels: 2, streamId: 1, ...mode });

  const value = sine
    ? (n) => Math.round(16000 * Math.sin((2 * Math.PI * 440 * n) / RATE))
    : (n) => (n % 65536) - 32768;
  const packets = arrivals(net, seed, driftPpm, packet, burst, slowerMs);
  const delays = [];
  let next = 0;
  let silent = 0;
  let largestStep = 0;
  let previous = 0;
  let last = null;
  let stuck = 0;
  let modeSent = false;
  const before = [];
  const after = [];
  const eventAt = EVENT_AT;
  // Game Mode takes `earShiftMs` out of the way to the AirPods by playing 10 % faster
  // until they are gone, and puts them back by playing slower. This is how far the
  // audio clock has run ahead of real time.
  const ahead = (ms) => {
    const since = Math.max(0, ms - eventAt);
    return earShiftMs > 0 ? Math.min(earShiftMs, since - since / 1.1) : Math.max(earShiftMs, since - since / 0.9);
  };
  for (let ms = 0; ms < SECONDS * 1000; ms += (block * 1000) / RATE) {
    if (growBlock && ms > eventAt) block = growBlock;
    // A freeze stops the phone's audio clock while packets keep coming.
    const frozen = freezeMs && ms > eventAt ? freezeMs : 0;
    if (frozen && ms < eventAt + freezeMs) continue;
    // In a stall the thread is only late: blocks are made up for afterwards.
    const held = stallMs && ms > eventAt && ms < eventAt + stallMs;
    const clock = held ? eventAt + stallMs : ms - ahead(ms);
    wall = Math.floor(clock) - (ms > eventAt ? clockStepMs : 0);
    if (newMode && !modeSent && ms > eventAt) {
      modeSent = true;
      send({ type: "config", sampleRate: RATE, channels: 2, streamId: 1, ...newMode });
    }
    while (next < packets.length && packets[next].at <= clock) {
      if (held) wall = Math.floor(packets[next].at);
      const { frame } = packets[next];
      next += 1;
      // Like the server: the packet before this one comes along if it fits.
      const repeated = burst === 1 ? packet : 0;
      const buffer = new ArrayBuffer(HEADER + (repeated + packet) * 4);
      const header = new DataView(buffer);
      header.setFloat64(0, frame, true);
      header.setFloat64(8, (frame * 1000) / RATE, true);
      header.setUint32(16, repeated, true);
      const samples = new Int16Array(buffer, HEADER);
      for (let k = 0; k < repeated + packet; k += 1) {
        samples[2 * k] = samples[2 * k + 1] = value(frame - repeated + k);
      }
      send({ type: "audio", streamId: 1, buffer });
    }
    if (held) wall = Math.floor(clock);
    for (let q = 0; q < block; q += 128) {
      world.currentFrame = Math.round(((ms - frozen) * RATE) / 1000) + q;
      world.currentTime = world.currentFrame / RATE;
      const left = new Float32Array(128);
      player.process([], [[left, new Float32Array(128)]]);
      // Between two blocks, Safari already counts the next one.
      if (safari) world.currentFrame += 128;
      for (let k = 0; k < 128; k += 1) {
        const x = left[k];
        if (ms > 1000) {
          largestStep = Math.max(largestStep, Math.abs(x - previous));
          if (x === 0 && previous === 0) silent += 1;
          else if (!sine && ms > 3000) {
            const now = ((ms - ahead(ms)) * RATE) / 1000 + q + k;
            const late = (((now - Math.round(x * 32768) - 32768) % 65536) + 65536) % 65536;
            if (late < RATE * 0.4) delays.push((late * 1000) / RATE);
            if (k === 0) (ms < eventAt ? before : after).push([ms - eventAt, (late * 1000) / RATE]);
          }
        }
        previous = x;
      }
    }
    for (const message of player.port.sent) {
      if (message.type === "metrics") last = message;
      if (message.type === "output") stuck = message.stallMs;
    }
    player.port.sent.length = 0;
  }
  delays.sort((a, b) => a - b);
  // How long after the event the delay stays more than 5 ms above what it was before,
  // looking at a quarter of a second at a time: repeated sound reads as late sound.
  const middle = (part) => part.map(([, late]) => late).sort((a, b) => a - b)[part.length >> 1];
  let settledAt = 0;
  for (let from = 0; from < SECONDS * 1000 - EVENT_AT; from += 250) {
    const part = after.filter(([ms]) => ms >= from && ms < from + 250);
    if (!part.length || middle(part) > middle(before) + 5) settledAt = from + 250;
  }
  return {
    delay: delays[Math.floor(delays.length / 2)],
    p95: delays[Math.floor(delays.length * 0.95)],
    silencePerMinute: ((silent * 1000) / RATE) * (60 / SECONDS),
    largestStep,
    settledAt,
    stuck,
    stuckError: Math.abs(stuck - stallMs),
    ...last,
  };
}

function judge(name, options, limits) {
  const result = play(options);
  const problems = Object.entries(limits)
    .filter(([key, limit]) => !(result[key] <= limit))
    .map(([key, limit]) => `${key} ${result[key]} is over ${limit}`);
  const shown = options.sine
    ? `largest step ${result.largestStep.toFixed(3)}, stuck ${result.stuck.toFixed(0)} ms`
    : `delay ${result.delay.toFixed(0)} ms, p95 ${result.p95.toFixed(0)} ms`;
  const line =
    `${name.padEnd(34)} ${shown} | silence ${result.silencePerMinute.toFixed(0)} ms/min | ` +
    `${result.patchedMs.toFixed(0)} ms patched, ${result.gaps} gaps, ${result.lostPackets} lost, ${result.jumps} jumps | ` +
    (problems.length ? "FAIL " + problems.join(", ") : "OK");
  return { line, failed: problems.length > 0 };
}

const checks = [];
function check(...what) { checks.push(what); }

// Delays count from the first sample of a packet, so 2.7 ms of each is its length.
check("recorded home WiFi", { net: RECORDED }, { delay: 17, p95: 18, silencePerMinute: 0, patchedMs: 120, gaps: 0 });
check("recorded, Safari's block numbers", { net: RECORDED, safari: true }, { delay: 17, p95: 18, silencePerMinute: 0, patchedMs: 120, gaps: 0 });
check("calm", { net: CALM }, { delay: 16, p95: 17, silencePerMinute: 0, patchedMs: 80, gaps: 0 });
check("calm, 21 ms sound blocks", { net: CALM, block: 1024 }, { delay: 36, silencePerMinute: 0, gaps: 0 });
check("calm, clocks 200 ppm apart", { net: CALM, driftPpm: 200 }, { delay: 18, silencePerMinute: 0, gaps: 0 });
check("calm, clocks -200 ppm apart", { net: CALM, driftPpm: -200 }, { delay: 18, silencePerMinute: 0, gaps: 0 });
check("calm, driver without short period", { net: CALM, packet: 240, burst: 2 }, { delay: 24, p95: 25, silencePerMinute: 0, gaps: 0 });
check("typical", { net: TYPICAL }, { delay: 25, silencePerMinute: 30, patchedMs: 300 });
check("typical, fewer gaps", { net: TYPICAL, mode: FEWER_GAPS }, { delay: 75, silencePerMinute: 0, patchedMs: 10, gaps: 0 });
check("bad", { net: BAD }, { delay: 45, p95: 42, silencePerMinute: 300, patchedMs: 1200 });
// Uneven WiFi is not slower WiFi: the delay must not follow each pause or late run.
check("calm, a 90 ms pause every second", { net: { ...CALM, pauseMs: 90 } }, { delay: 18, p95: 20 });
check("uneven", { net: { ...CALM, jitter: 4 } }, { delay: 33, p95: 35, silencePerMinute: 0 });
check("calm, 2 x 5 ms, 11 ms blocks", { net: CALM, packet: 240, burst: 2, block: 512 }, { delay: 30, p95: 31, silencePerMinute: 0 });
check("audio frozen for 200 ms", { net: CALM, freezeMs: 200 }, { delay: 18, p95: 30 });
for (const stallMs of [60, 100, 200, 350]) {
  check(`audio thread ${stallMs} ms late`, { net: CALM, stallMs }, { delay: 18, silencePerMinute: 20, stuckError: 12 });
}
// Those 2 s are lost whatever we do. Only the new start after them may add silence.
check("audio thread 2 s late", { net: CALM, stallMs: 2000 }, { delay: 18, silencePerMinute: 4600, stuckError: 12 });
// Measured by others on a Mac: Game Mode brings AirPods from 151 to 60 ms.
const GAME_MODE_MS = 90;
for (const [name, net] of [["recorded", RECORDED], ["typical", TYPICAL]]) {
  check(`${name}, Game Mode turns on`, { net, earShiftMs: GAME_MODE_MS }, { delay: net === TYPICAL ? 25 : 18, silencePerMinute: 60, patchedMs: 700, stuck: 25 });
  check(`${name}, Game Mode turns off`, { net, earShiftMs: -GAME_MODE_MS }, { delay: net === TYPICAL ? 26 : 19, silencePerMinute: 60, patchedMs: 400, stuck: 25 });
}
check("recorded, Game Mode: how long late", { net: RECORDED, earShiftMs: GAME_MODE_MS }, { settledAt: 3000 });
check("WiFi becomes 40 ms slower", { net: CALM, slowerMs: 40 }, { silencePerMinute: 60, patchedMs: 250 });
// The page acts on 30 ms stuck, so these two must stay below that.
check("phone clock set back 50 ms", { net: CALM, clockStepMs: 50 }, { delay: 18, silencePerMinute: 20, stuck: 25 });
check("sound blocks grow to 43 ms", { net: CALM, growBlock: 2048 }, { silencePerMinute: 400, patchedMs: 400, stuck: 25 });
// 440 Hz at half volume moves 0.028 per sample; a click is far larger.
check("sine, recorded home WiFi", { net: RECORDED, sine: true }, { largestStep: 0.06 });
check("sine, typical", { net: TYPICAL, sine: true }, { largestStep: 0.06 });
check("sine, bad", { net: BAD, sine: true }, { largestStep: 0.06 });
check("sine, frozen for 200 ms", { net: CALM, sine: true, freezeMs: 200 }, { largestStep: 0.06 });
check("sine, Game Mode turns on", { net: RECORDED, sine: true, earShiftMs: GAME_MODE_MS }, { largestStep: 0.06 });
check("sine, mode changed while playing", { net: CALM, sine: true, newMode: FEWER_GAPS }, { largestStep: 0.06, silencePerMinute: 0 });

// The checks do not depend on each other, so a few run side by side.
if (isMainThread) {
  const results = [];
  let next = 0;
  let shown = 0;
  for (let n = 0; n < Math.min(4, os.availableParallelism()); n += 1) {
    const worker = new Worker(new URL(import.meta.url));
    const giveWork = () => (next < checks.length ? worker.postMessage(next++) : worker.terminate());
    worker.on("message", ({ index, ...result }) => {
      results[index] = result;
      for (; results[shown]; shown += 1) console.log(results[shown].line);
      if (result.failed) process.exitCode = 1;
      giveWork();
    });
    giveWork();
  }
  process.on("exit", () => {
    if (shown === checks.length) return;
    console.log(`only ${shown} of ${checks.length} checks finished -- FAIL`);
    process.exitCode = 1;
  });
} else {
  parentPort.on("message", (index) => parentPort.postMessage({ index, ...judge(...checks[index]) }));
}
