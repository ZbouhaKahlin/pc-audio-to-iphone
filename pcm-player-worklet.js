"use strict";

class PcmPlayerProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.configured = false;
    this.streamId = 0;
    this.sourceRate = sampleRate;
    this.channels = 2;
    this.targetFrames = 0;
    this.maxFrames = 0;
    this.capacity = 0;
    this.left = null;
    this.right = null;
    this.writeFrame = 0;
    this.readPosition = 0;
    this.prebuffering = true;
    this.underruns = 0;
    this.droppedFrames = 0;
    this.lastMetricsFrame = 0;
    this.port.onmessage = (event) => this.handleMessage(event.data || {});
  }

  handleMessage(message) {
    if (message.type === "config") {
      this.configure(message);
    } else if (message.type === "audio" && message.buffer instanceof ArrayBuffer) {
      if (message.streamId === this.streamId) this.appendAudio(message.buffer);
      // The main thread keeps at most one newer chunk while this one is in
      // flight, so a suspended worklet cannot grow a hidden MessagePort FIFO.
      this.port.postMessage({ type: "consumed", streamId: message.streamId });
    } else if (message.type === "reset") {
      this.reset();
    }
  }

  configure(message) {
    const sourceRate = Number(message.sampleRate);
    const channels = Number(message.channels);
    const targetMs = Number(message.targetMs);
    const maxMs = Number(message.maxMs);
    if (
      !Number.isFinite(sourceRate) || sourceRate <= 0 ||
      (channels !== 1 && channels !== 2) ||
      !Number.isFinite(targetMs) || targetMs <= 0 ||
      !Number.isFinite(maxMs) || maxMs < targetMs
    ) return;

    this.sourceRate = sourceRate;
    this.channels = channels;
    this.streamId = message.streamId;
    this.targetFrames = Math.max(2, Math.ceil(sourceRate * targetMs / 1000));
    this.maxFrames = Math.max(this.targetFrames, Math.ceil(sourceRate * maxMs / 1000));
    // Two extra source frames retain the interpolation lookahead at the wrap.
    this.capacity = this.maxFrames + 2;
    this.left = new Float32Array(this.capacity);
    this.right = new Float32Array(this.capacity);
    this.configured = true;
    this.reset();
  }

  reset() {
    this.writeFrame = 0;
    this.readPosition = 0;
    this.prebuffering = true;
    this.underruns = 0;
    this.droppedFrames = 0;
    this.lastMetricsFrame = currentFrame;
    if (this.left) this.left.fill(0);
    if (this.right) this.right.fill(0);
  }

  appendAudio(buffer) {
    if (!this.configured) return;
    const bytesPerFrame = this.channels * 2;
    const frameCount = Math.floor(buffer.byteLength / bytesPerFrame);
    if (frameCount <= 0) return;

    const view = new DataView(buffer);
    for (let frame = 0; frame < frameCount; frame += 1) {
      const byteOffset = frame * bytesPerFrame;
      const left = view.getInt16(byteOffset, true) / 32768;
      const right = this.channels === 2
        ? view.getInt16(byteOffset + 2, true) / 32768
        : left;
      const index = this.writeFrame % this.capacity;
      this.left[index] = left;
      this.right[index] = right;
      this.writeFrame += 1;
    }

    const bufferedFrames = this.writeFrame - this.readPosition;
    if (bufferedFrames > this.maxFrames) {
      const newReadPosition = this.writeFrame - this.targetFrames;
      this.droppedFrames += Math.max(0, newReadPosition - this.readPosition);
      this.readPosition = newReadPosition;
    }
  }

  sample(channel, absoluteFrame) {
    const index = ((absoluteFrame % this.capacity) + this.capacity) % this.capacity;
    return channel[index];
  }

  postMetrics() {
    const bufferedFrames = Math.max(0, this.writeFrame - this.readPosition);
    this.port.postMessage({
      type: "metrics",
      bufferedMs: bufferedFrames * 1000 / this.sourceRate,
      targetMs: this.targetFrames * 1000 / this.sourceRate,
      maxMs: this.maxFrames * 1000 / this.sourceRate,
      underruns: this.underruns,
      droppedMs: this.droppedFrames * 1000 / this.sourceRate,
      streamId: this.streamId,
    });
  }

  process(inputs, outputs) {
    const output = outputs[0];
    if (!output || output.length === 0) return true;
    const outputLeft = output[0];
    const outputRight = output[1] || output[0];
    outputLeft.fill(0);
    if (outputRight !== outputLeft) outputRight.fill(0);

    if (this.configured) {
      const available = this.writeFrame - this.readPosition;
      if (this.prebuffering && available >= this.targetFrames) {
        this.prebuffering = false;
        this.port.postMessage({ type: "playing", streamId: this.streamId });
      }

      if (!this.prebuffering) {
        const step = this.sourceRate / sampleRate;
        for (let frame = 0; frame < outputLeft.length; frame += 1) {
          const baseFrame = Math.floor(this.readPosition);
          if (baseFrame >= this.writeFrame) {
            this.underruns += 1;
            this.prebuffering = true;
            // The remaining sub-frame cannot be played without stale lookahead.
            this.readPosition = this.writeFrame;
            break;
          }
          const fraction = this.readPosition - baseFrame;
          // At equal source/render rates readPosition is integral. Permit the
          // final sample in a 20 ms chunk to play without lookahead; otherwise
          // a one-chunk low-latency target would report an underrun on every
          // chunk even when delivery is perfectly on time. Fractional-rate
          // conversion still waits for a real next sample.
          if (baseFrame + 1 >= this.writeFrame && fraction > 1e-9) {
            this.underruns += 1;
            this.prebuffering = true;
            this.readPosition = this.writeFrame;
            break;
          }
          const nextFrame = Math.min(baseFrame + 1, this.writeFrame - 1);
          const left0 = this.sample(this.left, baseFrame);
          const left1 = this.sample(this.left, nextFrame);
          const right0 = this.sample(this.right, baseFrame);
          const right1 = this.sample(this.right, nextFrame);
          outputLeft[frame] = left0 + (left1 - left0) * fraction;
          outputRight[frame] = right0 + (right1 - right0) * fraction;
          this.readPosition += step;
        }
      }

      if (currentFrame - this.lastMetricsFrame >= sampleRate) {
        this.lastMetricsFrame = currentFrame;
        this.postMetrics();
      }
    }
    return true;
  }
}

registerProcessor("pcm-player", PcmPlayerProcessor);
