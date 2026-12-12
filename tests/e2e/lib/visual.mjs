import { readFileSync } from "node:fs";
import { inflateSync } from "node:zlib";

// ponytail: no pure-JS differ in node_modules, so a minimal 8-bit PNG decoder (non-interlaced, what Playwright emits).
function decode(file) {
  const b = readFileSync(file);
  let pos = 8, w, h, channels, idat = [];
  while (pos < b.length) {
    const len = b.readUInt32BE(pos), type = b.toString("latin1", pos + 4, pos + 8), data = b.subarray(pos + 8, pos + 8 + len);
    if (type === "IHDR") {
      w = data.readUInt32BE(0); h = data.readUInt32BE(4);
      if (data[8] !== 8 || data[12] !== 0) throw new Error("unsupported PNG (need 8-bit, non-interlaced)");
      channels = { 0: 1, 2: 3, 4: 2, 6: 4 }[data[9]];
      if (!channels) throw new Error("unsupported PNG colour type");
    } else if (type === "IDAT") idat.push(data);
    pos += 12 + len;
  }
  const raw = inflateSync(Buffer.concat(idat)), stride = w * channels, px = Buffer.alloc(stride * h);
  for (let y = 0; y < h; y++) {
    const f = raw[y * (stride + 1)], src = y * (stride + 1) + 1, row = y * stride;
    for (let x = 0; x < stride; x++) {
      const a = x >= channels ? px[row + x - channels] : 0, up = y ? px[row - stride + x] : 0, c = x >= channels && y ? px[row - stride + x - channels] : 0;
      let v = raw[src + x];
      if (f === 1) v += a; else if (f === 2) v += up; else if (f === 3) v += (a + up) >> 1;
      else if (f === 4) { const p = a + up - c, pa = Math.abs(p - a), pb = Math.abs(p - up), pc = Math.abs(p - c); v += pa <= pb && pa <= pc ? a : pb <= pc ? up : c; }
      px[row + x] = v & 255;
    }
  }
  return { w, h, channels, px };
}

// maskRects: [{x,y,width,height}] ignored in both images (e.g. the clock). Returns differing-pixel ratio.
export function compare(pngA, pngB, { maxDiffRatio = 0.001, maskRects = [] } = {}) {
  void maxDiffRatio;
  const A = decode(pngA), B = decode(pngB);
  if (A.w !== B.w || A.h !== B.h || A.channels !== B.channels) return 1;
  const masked = (x, y) => maskRects.some((r) => x >= r.x && x < r.x + r.width && y >= r.y && y < r.y + r.height);
  let diff = 0;
  for (let y = 0; y < A.h; y++) for (let x = 0; x < A.w; x++) {
    if (masked(x, y)) continue;
    const i = (y * A.w + x) * A.channels;
    for (let c = 0; c < A.channels; c++) if (Math.abs(A.px[i + c] - B.px[i + c]) > 2) { diff++; break; }
  }
  const ratio = diff / (A.w * A.h);
  return ratio; // caller asserts ratio <= maxDiffRatio
}
export const DEFAULT_MAX_DIFF = 0.001;
