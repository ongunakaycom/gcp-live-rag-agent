"use strict";

// Generates favicon.ico and apple-touch-icon.png from favicon.svg using only
// Node built-ins (zlib for PNG compression). Run with: node scripts/gen-favicon.js

const fs = require("fs");
const path = require("path");
const zlib = require("zlib");

const PUBLIC = path.resolve(__dirname, "../frontend/public");

// ---------- minimal PNG encoder ----------
function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length, 0);
  const crcInput = Buffer.concat([Buffer.from(type, "ascii"), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(zlib.crc32(crcInput) >>> 0, 0);
  return Buffer.concat([len, crcInput, crc]);
}

function encodePNG(width, height, rgba) {
  // rgba: Uint8ClampedArray length width*height*4
  const stride = width * 4;
  const buf = Buffer.from(rgba);
  const rows = [];
  for (let y = 0; y < height; y++) {
    const row = Buffer.alloc(stride + 1);
    row[0] = 0; // filter type: none
    buf.copy(row, 1, y * stride, (y + 1) * stride);
    rows.push(row);
  }
  const raw = Buffer.concat(rows);
  const compressed = zlib.deflateRawSync(raw, { level: 9 });

  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8;  // bit depth
  ihdr[9] = 6;  // color type: RGBA
  ihdr[10] = 0; // compression
  ihdr[11] = 0; // filter
  ihdr[12] = 0; // interlace

  const parts = [
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", compressed),
    chunk("IEND", Buffer.alloc(0)),
  ];
  return Buffer.concat(parts);
}

function drawIcon(size) {
  // 32x32 logical canvas scaled to `size`
  const scale = size / 32;
  const rgba = new Uint8ClampedArray(size * size * 4);
  const fill = (x, y, r, g, b, a = 255) => {
    const px = Math.floor(x * scale);
    const py = Math.floor(y * scale);
    if (px < 0 || px >= size || py < 0 || py >= size) return;
    const base = (py * size + px) * 4;
    rgba[base] = r;
    rgba[base + 1] = g;
    rgba[base + 2] = b;
    rgba[base + 3] = a;
  };
  // rounded rect bg (#4285F4)
  for (let y = 0; y < 32; y++) {
    for (let x = 0; x < 32; x++) {
      const dx = x - 16, dy = y - 16;
      const inRound = dx * dx + dy * dy <= 240; // rx=8 approximation
      if (inRound) fill(x, y, 66, 133, 244);
    }
  }
  // blue circle top-left
  for (let y = 0; y < 32; y++)
    for (let x = 0; x < 32; x++) {
      const dx = x - 8, dy = y - 8;
      if (dx * dx + dy * dy <= 25) fill(x, y, 234, 67, 53);
    }
  // yellow circle bottom-right
  for (let y = 0; y < 32; y++)
    for (let x = 0; x < 32; x++) {
      const dx = x - 24, dy = y - 24;
      if (dx * dx + dy * dy <= 25) fill(x, y, 251, 188, 5);
    }
  // green square
  for (let y = 16; y < 24; y++)
    for (let x = 8; x < 16; x++) fill(x, y, 52, 168, 83);
  // blue square bottom-right
  for (let y = 24; y < 32; y++)
    for (let x = 16; x < 24; x++) fill(x, y, 66, 133, 244);
  return rgba;
}

// ---------- ICO encoder ----------
function encodeICO(images) {
  // images: [{width, height, png}]
  const count = images.length;
  const header = Buffer.alloc(6);
  header.writeUInt16LE(0, 0); // reserved
  header.writeUInt16LE(1, 2); // type = ICO
  header.writeUInt16LE(count, 4);

  let offset = 6 + count * 16;
  const dirs = [];
  const payloads = [];
  for (const img of images) {
    const entry = Buffer.alloc(16);
    entry[0] = img.width === 256 ? 0 : img.width;
    entry[1] = img.height === 256 ? 0 : img.height;
    entry[2] = 0; // color count
    entry[3] = 0; // reserved
    entry.writeUInt16LE(1, 4); // planes
    entry.writeUInt16LE(32, 6); // bit count
    entry.writeUInt32LE(img.png.length, 8);
    entry.writeUInt32LE(offset, 12);
    dirs.push(entry);
    payloads.push(img.png);
    offset += img.png.length;
  }
  return Buffer.concat([header, ...dirs, ...payloads]);
}

fs.mkdirSync(PUBLIC, { recursive: true });

const sizes = [16, 32];
const icoImages = sizes.map((s) => {
  const rgba = drawIcon(s);
  return { width: s, height: s, png: encodePNG(s, s, rgba) };
});
fs.writeFileSync(path.join(PUBLIC, "favicon.ico"), encodeICO(icoImages));
console.log("wrote favicon.ico");

// apple-touch-icon (180x180)
const atRgba = drawIcon(180);
fs.writeFileSync(
  path.join(PUBLIC, "apple-touch-icon.png"),
  encodePNG(180, 180, atRgba)
);
console.log("wrote apple-touch-icon.png");
