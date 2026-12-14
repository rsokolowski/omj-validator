// Run: node --experimental-strip-types --test src/lib/utils/__tests__/photoQuality.test.ts
import { test } from "node:test";
import assert from "node:assert/strict";
import { LOW_RESOLUTION_LONG_SIDE, formatPhotoSize, isLowResolution } from "../photoQuality.ts";

test("a laptop webcam frame is low resolution, a phone photo is not", () => {
  assert.equal(isLowResolution({ width: 1280, height: 720 }), true);
  assert.equal(isLowResolution({ width: 720, height: 1280 }), true);
  assert.equal(isLowResolution({ width: 2048, height: 1536 }), false);
  assert.equal(isLowResolution({ width: 3024, height: 4032 }), false);
});

test("the threshold is on the longer side", () => {
  assert.equal(isLowResolution({ width: LOW_RESOLUTION_LONG_SIDE, height: 100 }), false);
  assert.equal(isLowResolution({ width: LOW_RESOLUTION_LONG_SIDE - 1, height: LOW_RESOLUTION_LONG_SIDE - 1 }), true);
});

test("formatPhotoSize", () => {
  assert.equal(formatPhotoSize({ width: 1280, height: 720 }), "1280×720");
});
