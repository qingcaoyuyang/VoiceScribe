"use strict";

export const RECORD_SAMPLE_RATE = 16000;
export const MIN_KEEP_MS = 1000;

const clamp = (value, low, high) => Math.min(high, Math.max(low, value));
const wholeMs = (value) => Math.round(Number(value) || 0);

function mergeMsRanges(ranges) {
  const sorted = ranges
    .map((r) => ({ startMs: wholeMs(r.startMs), endMs: wholeMs(r.endMs) }))
    .filter((r) => r.endMs > r.startMs)
    .sort((a, b) => a.startMs - b.startMs || a.endMs - b.endMs);
  const out = [];
  for (const current of sorted) {
    const last = out[out.length - 1];
    if (last && current.startMs <= last.endMs) last.endMs = Math.max(last.endMs, current.endMs);
    else out.push(current);
  }
  return out;
}

export function normalizeCutModel(input, durationMs) {
  const duration = Math.max(0, wholeMs(durationMs));
  const headCutMs = clamp(wholeMs(input && input.headCutMs), 0, duration);
  const tailCutMs = Math.max(
    headCutMs,
    clamp(wholeMs(input && input.tailCutMs), 0, duration),
  );
  const rawMiddles = Array.isArray(input && input.middleCuts) ? input.middleCuts : [];
  const ordered = rawMiddles
    .map((cut, index) => {
      const startMs = clamp(wholeMs(cut.startMs), headCutMs, tailCutMs);
      const endMs = clamp(wholeMs(cut.endMs), startMs, tailCutMs);
      return { id: String(cut.id || "cut-" + index), startMs, endMs };
    })
    // 中间零长度项是“刚点下切割”的双手柄标记；边界上的零长度项没有意义。
    .filter((cut) => cut.endMs > cut.startMs
      || (cut.startMs > headCutMs && cut.startMs < tailCutMs))
    .sort((a, b) => a.startMs - b.startMs || a.endMs - b.endMs);

  let previousEnd = headCutMs;
  const merged = [];
  for (const cut of ordered) {
    const startMs = Math.max(previousEnd, cut.startMs);
    const endMs = Math.max(startMs, cut.endMs);
    if (startMs <= headCutMs || startMs >= tailCutMs) continue;
    const current = { ...cut, startMs, endMs };
    const last = merged[merged.length - 1];
    if (endMs > startMs && last && last.endMs > last.startMs
        && startMs <= last.endMs) {
      last.endMs = Math.max(last.endMs, endMs);
    } else {
      merged.push(current);
    }
    previousEnd = Math.max(previousEnd, endMs);
  }
  const deleted = merged.filter((cut) => cut.endMs > cut.startMs);
  const middleCuts = merged.filter((cut) => cut.endMs > cut.startMs
    || !deleted.some((range) => cut.startMs >= range.startMs
      && cut.startMs <= range.endMs));
  return { headCutMs, tailCutMs, middleCuts };
}

export function deletionRanges(input, durationMs) {
  const duration = wholeMs(durationMs);
  const model = normalizeCutModel(input, duration);
  return mergeMsRanges([
    { startMs: 0, endMs: model.headCutMs },
    ...model.middleCuts,
    { startMs: model.tailCutMs, endMs: duration },
  ]);
}

export function retainedRanges(input, durationMs) {
  const duration = wholeMs(durationMs);
  const removed = deletionRanges(input, duration);
  const kept = [];
  let cursor = 0;
  for (const cut of removed) {
    if (cut.startMs > cursor) kept.push({ startMs: cursor, endMs: cut.startMs });
    cursor = Math.max(cursor, cut.endMs);
  }
  if (cursor < duration) kept.push({ startMs: cursor, endMs: duration });
  return kept.filter((r) => r.endMs > r.startMs);
}

export function sliceChunksByRanges(chunks, ranges, sampleRate = RECORD_SAMPLE_RATE) {
  const out = [];
  let chunkOffset = 0;
  const starts = chunks.map((chunk) => {
    const start = chunkOffset;
    chunkOffset += chunk.length;
    return start;
  });
  for (const range of ranges) {
    const wantStart = Math.floor(range.startMs * sampleRate / 1000);
    const wantEnd = Math.ceil(range.endMs * sampleRate / 1000);
    for (let i = 0; i < chunks.length; i += 1) {
      const chunk = chunks[i];
      const chunkStart = starts[i];
      const chunkEnd = chunkStart + chunk.length;
      const takeStart = Math.max(wantStart, chunkStart);
      const takeEnd = Math.min(wantEnd, chunkEnd);
      if (takeEnd > takeStart) {
        out.push(chunk.subarray(takeStart - chunkStart, takeEnd - chunkStart));
      }
      if (chunkStart >= wantEnd) break;
    }
  }
  return out;
}

export function buildWavBlob(chunks, sampleRate = RECORD_SAMPLE_RATE) {
  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const header = new ArrayBuffer(44);
  const view = new DataView(header);
  const ascii = (offset, text) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  };
  ascii(0, "RIFF");
  view.setUint32(4, 36 + total * 2, true);
  ascii(8, "WAVE");
  ascii(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  ascii(36, "data");
  view.setUint32(40, total * 2, true);
  return new Blob([header, ...chunks], { type: "audio/wav" });
}

export function estimateEncodedBytes(durationMs, format, bitrateKbps = 64) {
  const seconds = Math.max(0, Number(durationMs) || 0) / 1000;
  if (format === "wav") return 44 + Math.round(seconds * RECORD_SAMPLE_RATE * 2);
  return Math.round(seconds * Number(bitrateKbps) * 1000 / 8);
}
