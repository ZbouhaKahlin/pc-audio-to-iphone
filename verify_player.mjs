// Runs the real pcm-player-worklet.js against repeatable WiFi models, without a
// browser or a phone:   node verify_player.mjs
//
// The test signal is a ramp whose value says when it was captured, so the delay
// is read from the sound itself. A second run with a sine looks for clicks.
import fs from "node:fs";
import vm from "node:vm";

const RATE = 48000;
const SECONDS = 30;
const LOWEST = { minTargetMs: 6, maxTargetMs: 60 };
const FEWER_GAPS = { minTargetMs: 60, maxTargetMs: 150 };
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

function arrivals(net, seed, driftPpm, packet, burst) {
  const chance = random(seed);
  const stallChance = random(seed + 99);
  const stalls = [];
  for (let t = 1500; net.stallEvery && t < SECONDS * 1000;) {
    t -= Math.log(1 - stallChance()) * net.stallEvery * 1000;
    stalls.push([t, t + net.stall[0] + stallChance() * (net.stall[1] - net.stall[0])]);
  }
  const packets = [];
  let last = 0;
  const burstMs = (packet * burst * 1000) / RATE;
  for (let i = 0; (i * packet) / RATE < SECONDS; i += 1) {
    const sent = (Math.floor(i / burst) + 1) * burstMs * (1 + driftPpm / 1e6);
    if (chance() < (net.loss || 0)) continue;
    let at = sent + net.base - Math.log(1 - chance()) * net.jitter;
    for (const [from, to] of stalls) if (at >= from && at < to) at = to;
    last = Math.max(last, at);
    packets.push({ frame: i * packet, at: last });
  }
  return packets;
}

function play({
  net, seed = 1, mode = LOWEST, driftPpm = 0, block = 256, sine = false, freezeMs = 0,
  packet = 128, burst = 1, stallMs = 0, clockStepMs = 0, growBlock = 0, newMode = null,
}) {
  let Player;
  let wall = 0;
  const world = {
    ArrayBuffer, DataView, Int16Array, Float32Array, Date: { now: () => wall },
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
  const packets = arrivals(net, seed, driftPpm, packet, burst);
  const delays = [];
  let next = 0;
  let silent = 0;
  let largestStep = 0;
  let previous = 0;
  let last = null;
  let stuck = 0;
  let modeSent = false;
  const eventAt = 15000;
  for (let ms = 0; ms < SECONDS * 1000; ms += (block * 1000) / RATE) {
    if (growBlock && ms > eventAt) block = growBlock;
    // A freeze stops the phone's audio clock while packets keep coming.
    const frozen = freezeMs && ms > eventAt ? freezeMs : 0;
    if (frozen && ms < eventAt + freezeMs) continue;
    // In a stall the thread is only late: blocks are made up for afterwards.
    const held = stallMs && ms > eventAt && ms < eventAt + stallMs;
    const clock = held ? eventAt + stallMs : ms;
    wall = Math.floor(clock) - (ms > eventAt ? clockStepMs : 0);
    if (newMode && !modeSent && ms > eventAt) {
      modeSent = true;
      send({ type: "config", sampleRate: RATE, channels: 2, streamId: 1, ...newMode });
    }
    while (next < packets.length && packets[next].at <= clock) {
      if (held) wall = Math.floor(packets[next].at);
      const { frame } = packets[next];
      next += 1;
      const buffer = new ArrayBuffer(16 + packet * 4);
      const header = new DataView(buffer);
      header.setFloat64(0, frame, true);
      header.setFloat64(8, (frame * 1000) / RATE, true);
      const samples = new Int16Array(buffer, 16);
      for (let k = 0; k < packet; k += 1) samples[2 * k] = samples[2 * k + 1] = value(frame + k);
      send({ type: "audio", streamId: 1, buffer });
    }
    if (held) wall = Math.floor(clock);
    for (let q = 0; q < block; q += 128) {
      world.currentFrame = Math.round(((ms - frozen) * RATE) / 1000) + q;
      world.currentTime = world.currentFrame / RATE;
      const left = new Float32Array(128);
      player.process([], [[left, new Float32Array(128)]]);
      for (let k = 0; k < 128; k += 1) {
        const x = left[k];
        if (ms > 1000) {
          largestStep = Math.max(largestStep, Math.abs(x - previous));
          if (x === 0 && previous === 0) silent += 1;
          else if (!sine && ms > 3000) {
            const now = (ms * RATE) / 1000 + q + k;
            const late = (((now - Math.round(x * 32768) - 32768) % 65536) + 65536) % 65536;
            if (late < RATE * 0.4) delays.push((late * 1000) / RATE);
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
  return {
    delay: delays[Math.floor(delays.length / 2)],
    p95: delays[Math.floor(delays.length * 0.95)],
    silencePerMinute: ((silent * 1000) / RATE) * (60 / SECONDS),
    largestStep,
    stuck,
    stuckError: Math.abs(stuck - stallMs),
    ...last,
  };
}

let failed = false;
function check(name, options, limits) {
  const result = play(options);
  const problems = Object.entries(limits)
    .filter(([key, limit]) => !(result[key] <= limit))
    .map(([key, limit]) => `${key} ${result[key]} is over ${limit}`);
  failed ||= problems.length > 0;
  const shown = options.sine
    ? `largest step ${result.largestStep.toFixed(3)}, stuck ${result.stuck.toFixed(0)} ms`
    : `delay ${result.delay.toFixed(0)} ms, p95 ${result.p95.toFixed(0)} ms`;
  console.log(
    `${name.padEnd(34)} ${shown} | silence ${result.silencePerMinute.toFixed(0)} ms/min | ` +
    `${result.underruns} gaps, ${result.lostPackets} lost, ${result.jumps} jumps | ` +
    (problems.length ? "FAIL " + problems.join(", ") : "OK"),
  );
}

check("calm", { net: CALM }, { delay: 28, p95: 30, silencePerMinute: 0 });
check("calm, 21 ms sound blocks", { net: CALM, block: 1024 }, { delay: 45, silencePerMinute: 60 });
check("calm, clocks 200 ppm apart", { net: CALM, driftPpm: 200 }, { delay: 30, silencePerMinute: 20 });
check("calm, clocks -200 ppm apart", { net: CALM, driftPpm: -200 }, { delay: 30, silencePerMinute: 20 });
check("calm, driver without short period", { net: CALM, packet: 240, burst: 2 }, { delay: 28, p95: 30, silencePerMinute: 0 });
check("typical", { net: TYPICAL }, { delay: 50, silencePerMinute: 300 });
check("typical, fewer gaps", { net: TYPICAL, mode: FEWER_GAPS }, { delay: 75, silencePerMinute: 10 });
check("bad", { net: BAD }, { delay: 75, silencePerMinute: 1000 });
check("audio frozen for 200 ms", { net: CALM, freezeMs: 200 }, { delay: 30, p95: 40 });
for (const stallMs of [60, 100, 200, 350]) {
  check(`audio thread ${stallMs} ms late`, { net: CALM, stallMs }, { delay: 30, silencePerMinute: 20, stuckError: 12 });
}
// Those 2 s are lost whatever we do. Only the new start after them may add silence.
check("audio thread 2 s late", { net: CALM, stallMs: 2000 }, { delay: 30, silencePerMinute: 4600, stuckError: 12 });
// The page acts on 30 ms stuck, so these two must stay below that.
check("phone clock set back 50 ms", { net: CALM, clockStepMs: 50 }, { delay: 30, silencePerMinute: 20, stuck: 25 });
check("sound blocks grow to 43 ms", { net: CALM, growBlock: 2048 }, { silencePerMinute: 400, stuck: 25 });
// 440 Hz at half volume moves 0.028 per sample; a click is far larger.
check("sine, typical", { net: TYPICAL, sine: true }, { largestStep: 0.06 });
check("sine, bad", { net: BAD, sine: true }, { largestStep: 0.06 });
check("sine, frozen for 200 ms", { net: CALM, sine: true, freezeMs: 200 }, { largestStep: 0.06 });
check("sine, mode changed while playing", { net: CALM, sine: true, newMode: FEWER_GAPS }, { largestStep: 0.06, silencePerMinute: 0 });
process.exitCode = failed ? 1 : 0;
