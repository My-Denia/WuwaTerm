// Synchronous and native-async SHA-256 of a string's UTF-8 bytes, as lowercase hex.
// Browser-safe and dependency-free. Equal to revisionOf (lib/review-report.js) and
// Core text_revision: TextEncoder turns a lone surrogate into U+FFFD, as both of those do.

const K = new Int32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);
const IV = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
const W = new Int32Array(64);
const CHUNK = new Uint8Array(65536);
const TAIL = new Uint8Array(128);
const TAIL_VIEW = new DataView(TAIL.buffer);
const encoder = new TextEncoder();

const rotr = (x, n) => (x >>> n) | (x << (32 - n));

/** One 64-byte block of `bytes` at `offset` into the state `H`. */
function compress(H, bytes, offset) {
  for (let i = 0; i < 16; i++) {
    const j = offset + i * 4;
    W[i] = (bytes[j] << 24) | (bytes[j + 1] << 16) | (bytes[j + 2] << 8) | bytes[j + 3];
  }
  for (let i = 16; i < 64; i++) {
    const x = W[i - 15];
    const y = W[i - 2];
    W[i] = (W[i - 16] + (rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3)) + W[i - 7] + (rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10))) | 0;
  }
  let [a, b, c, d, e, f, g, h] = H;
  for (let i = 0; i < 64; i++) {
    const t1 = (h + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + K[i] + W[i]) | 0;
    const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
    h = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
  }
  H[0] = (H[0] + a) | 0; H[1] = (H[1] + b) | 0; H[2] = (H[2] + c) | 0; H[3] = (H[3] + d) | 0;
  H[4] = (H[4] + e) | 0; H[5] = (H[5] + f) | 0; H[6] = (H[6] + g) | 0; H[7] = (H[7] + h) | 0;
}

/** Pads the final `< 64` tail bytes and returns the lowercase 64-char hex digest. */
function finalize(H, rem, remLen, totalBytes) {
  const tailLen = remLen < 56 ? 64 : 128;
  TAIL.fill(0, 0, tailLen);
  if (remLen > 0) TAIL.set(rem.subarray(0, remLen), 0);
  TAIL[remLen] = 0x80;
  TAIL_VIEW.setUint32(tailLen - 8, Math.floor(totalBytes / 0x20000000));
  TAIL_VIEW.setUint32(tailLen - 4, (totalBytes * 8) >>> 0);
  for (let offset = 0; offset < tailLen; offset += 64) compress(H, TAIL, offset);
  return Array.from(H, word => (word >>> 0).toString(16).padStart(8, '0')).join('');
}

/**
 * Lowercase hexadecimal SHA-256 of the UTF-8 encoding of `text`, with no normalization.
 * Streams strings through a reusable 64 KiB buffer via `TextEncoder.encodeInto` to avoid
 * allocating a full-size UTF-8 `Uint8Array` copy on large manuscripts.
 * @param {string | Uint8Array} text
 * @returns {string}
 */
export function sha256Hex(text) {
  const H = new Int32Array(IV);
  if (typeof text !== 'string') {
    const whole = text.length - (text.length % 64);
    for (let offset = 0; offset < whole; offset += 64) compress(H, text, offset);
    return finalize(H, text.subarray(whole), text.length - whole, text.length);
  }
  let pos = 0;
  let buffered = 0;
  let totalBytes = 0;
  while (pos < text.length) {
    const { read, written } = encoder.encodeInto(pos === 0 ? text : text.slice(pos), CHUNK.subarray(buffered));
    pos += read;
    totalBytes += written;
    const total = buffered + written;
    const whole = total - (total % 64);
    for (let offset = 0; offset < whole; offset += 64) compress(H, CHUNK, offset);
    buffered = total - whole;
    if (buffered > 0) CHUNK.copyWithin(0, whole, total);
  }
  return finalize(H, CHUNK, buffered, totalBytes);
}

/**
 * Asynchronous lowercase hexadecimal SHA-256 using native `crypto.subtle.digest` when available,
 * falling back to synchronous `sha256Hex`.
 * @param {string | Uint8Array} text
 * @returns {Promise<string>}
 */
export async function sha256HexAsync(text) {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) return sha256Hex(text);
  const bytes = typeof text === 'string' ? encoder.encode(text) : text;
  const digest = new Uint8Array(await subtle.digest('SHA-256', bytes));
  return Array.from(digest, byte => byte.toString(16).padStart(2, '0')).join('');
}
