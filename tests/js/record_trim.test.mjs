import test from "node:test";
import assert from "node:assert/strict";

import {
  buildWavBlob,
  deletionRanges,
  estimateEncodedBytes,
  normalizeCutModel,
  retainedRanges,
  sliceChunksByRanges,
} from "../../web/js/record-trim.js";

test("head, middle and tail cuts become one non-overlapping deletion union", () => {
  const model = normalizeCutModel({
    headCutMs: 100,
    tailCutMs: 900,
    middleCuts: [
      { id: "b", startMs: 500, endMs: 700 },
      { id: "a", startMs: 300, endMs: 550 },
      { id: "z", startMs: 700, endMs: 700 },
    ],
  }, 1000);
  assert.deepEqual(deletionRanges(model, 1000), [
    { startMs: 0, endMs: 100 },
    { startMs: 300, endMs: 700 },
    { startMs: 900, endMs: 1000 },
  ]);
  assert.deepEqual(retainedRanges(model, 1000), [
    { startMs: 100, endMs: 300 },
    { startMs: 700, endMs: 900 },
  ]);
});

test("normalization clamps cut boundaries without letting them cross", () => {
  const model = normalizeCutModel({
    headCutMs: 800,
    tailCutMs: 200,
    middleCuts: [
      { id: "x", startMs: -50, endMs: 1500 },
    ],
  }, 1000);
  assert.equal(model.headCutMs, 800);
  assert.equal(model.tailCutMs, 800);
  assert.deepEqual(model.middleCuts, []);
});

test("touching middle cuts merge while an untouched zero-length marker survives", () => {
  const model = normalizeCutModel({
    headCutMs: 0,
    tailCutMs: 1000,
    middleCuts: [
      { id: "a", startMs: 200, endMs: 400 },
      { id: "b", startMs: 400, endMs: 600 },
      { id: "marker", startMs: 700, endMs: 700 },
    ],
  }, 1000);
  assert.deepEqual(model.middleCuts, [
    { id: "a", startMs: 200, endMs: 600 },
    { id: "marker", startMs: 700, endMs: 700 },
  ]);
});

test("sliceChunksByRanges preserves only selected samples across chunk boundaries", () => {
  const chunks = [
    Int16Array.from([1, 2, 3, 4, 5]),
    Int16Array.from([6, 7, 8, 9, 10]),
  ];
  const kept = sliceChunksByRanges(chunks, [
    { startMs: 1, endMs: 3 },
    { startMs: 7, endMs: 9 },
  ], 1000);
  assert.deepEqual(kept.map((part) => Array.from(part)), [[2, 3], [8, 9]]);
});

test("buildWavBlob writes a valid 16k mono s16 WAV header", async () => {
  const blob = buildWavBlob([Int16Array.from([1, 2, 3])]);
  const bytes = new Uint8Array(await blob.arrayBuffer());
  const view = new DataView(bytes.buffer);
  assert.equal(new TextDecoder().decode(bytes.slice(0, 4)), "RIFF");
  assert.equal(new TextDecoder().decode(bytes.slice(8, 12)), "WAVE");
  assert.equal(view.getUint16(22, true), 1);
  assert.equal(view.getUint32(24, true), 16000);
  assert.equal(view.getUint16(34, true), 16);
  assert.equal(view.getUint32(40, true), 6);
  assert.equal(bytes.length, 50);
});

test("size estimates reflect WAV and MP3 bitrate", () => {
  assert.equal(estimateEncodedBytes(3600000, "wav"), 115200044);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 32), 14400000);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 64), 28800000);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 96), 43200000);
  assert.equal(estimateEncodedBytes(3600000, "mp3", 128), 57600000);
});
