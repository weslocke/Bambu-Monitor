/* Bambu Monitor — worker: reads the G-code of a sliced file (Bambu Studio or Orca Slicer) into lines to draw.
   in:  {url, plate}
   out: {skin, skinStart, fill, fillStart, tops, colors, bed, box} or {error}
   `skin` is what can be seen of a finished model, `fill` the rest, which only shows near the layer being printed.
   Both are ordered by layer; layer n (from 1) is [start[n - 1], start[n]). A line takes 8 × 16 bits:
   x0, y0, x1, y1 and z in 1/100 mm, then width | height << 8 in 1/100 mm, then the filament. */
"use strict";
const STRIDE = 8, UNIT = 100;
const STRAIGHT = 0.02;   // mm a line may be off when short moves are joined
const CELL = 0.4;        // mm, for finding out what the next layer covers
const ALWAYS = /^(Outer wall|Overhang wall|Top surface|Ironing|Support|Support interface|Support transition|Prime tower|Brim|Skirt)$/;
const NEVER = /^(Sparse infill)$/;   // always under something else in the end

async function gcodeStream(url, plate) {
  const resp = await fetch(url);
  if (!resp.ok) throw new Error("The file could not be loaded.");
  if (url.endsWith(".gcode")) return resp.body;
  const buf = await resp.arrayBuffer(), v = new DataView(buf);
  let end = buf.byteLength - 22;   // the zip directory is at the end of the file
  while (end >= 0 && v.getUint32(end, true) !== 0x06054b50) end--;
  if (end < 0) throw new Error("This file is damaged.");
  const found = {};
  for (let i = 0, p = v.getUint32(end + 16, true); i < v.getUint16(end + 10, true); i++) {
    const nameLen = v.getUint16(p + 28, true);
    const name = new TextDecoder().decode(new Uint8Array(buf, p + 46, nameLen));
    if (name.endsWith(".gcode")) found[name] = {method: v.getUint16(p + 10, true), size: v.getUint32(p + 20, true), at: v.getUint32(p + 42, true)};
    p += 46 + nameLen + v.getUint16(p + 30, true) + v.getUint16(p + 32, true);
  }
  const f = found[`Metadata/plate_${plate}.gcode`] || Object.values(found)[0];
  if (!f) throw new Error("This file is not sliced.");
  const from = f.at + 30 + v.getUint16(f.at + 26, true) + v.getUint16(f.at + 28, true);
  const body = new Blob([new Uint8Array(buf, from, f.size)]).stream();
  return f.method ? body.pipeThrough(new DecompressionStream("deflate-raw")) : body;
}

class Lines {   // a growing list of lines
  constructor() { this.data = new Uint16Array(STRIDE * 65536); this.n = 0; }
  add(x0, y0, x1, y1, z, size, tool, kind) {
    let i = this.n * STRIDE;
    if (i === this.data.length) {
      const more = new Uint16Array(i * 2);
      more.set(this.data);
      this.data = more;
    }
    const d = this.data;
    d[i++] = x0 * UNIT + .5; d[i++] = y0 * UNIT + .5; d[i++] = x1 * UNIT + .5; d[i++] = y1 * UNIT + .5;
    d[i++] = z * UNIT + .5; d[i++] = size; d[i++] = tool; d[i] = kind;
    this.n++;
  }
}

// The value after a letter in a move like "G1 X10.5 Y3 E.2"; NaN when it is not there.
function value(line, letter) {
  const i = line.indexOf(letter, 2);
  return i < 0 ? NaN : parseFloat(line.substr(i + 1, 12));
}

async function read(stream) {
  const all = new Lines(), start = [], tops = [];   // start[n - 1]: first line of layer n
  let colors = [], bed = [256, 256];
  let x = 0, y = 0, e = 0, moveAbs = true, extrudeAbs = false;
  let layer = 0, z = 0, w = 42, h = 20, tool = 0, kind = 0, on = false;
  let run = null;   // joined moves that are not stored yet: {x0, y0, x1, y1, dx, dy}
  function flush() {
    if (run) all.add(run.x0, run.y0, run.x1, run.y1, z, w | h << 8, tool, kind);
    run = null;
  }
  function draw(nx, ny) {
    const dx = nx - x, dy = ny - y, len = Math.hypot(dx, dy);
    if (len < .005 || Math.min(x, y, nx, ny) < 0 || Math.max(x, nx) > bed[0] || Math.max(y, ny) > bed[1]) return;
    if (run && run.x1 === x && run.y1 === y) {
      const off = Math.abs((nx - run.x0) * run.dy - (ny - run.y0) * run.dx);
      if (off < STRAIGHT && dx * run.dx + dy * run.dy > 0) { run.x1 = nx; run.y1 = ny; return; }
    }
    flush();
    run = {x0: x, y0: y, x1: nx, y1: ny, dx: dx / len, dy: dy / len};
  }
  function comment(line) {
    const at = line.indexOf(":");
    if (at < 0) {
      if (line.startsWith("; CHANGE_LAYER")) { flush(); layer++; start.push(all.n); on = false; }
      else if (!layer && line.startsWith("; filament_colour =")) colors = line.split("=")[1].trim().split(";");
      else if (!layer && line.startsWith("; printable_area =")) {
        const pts = line.split("=")[1].split(",").map(p => p.split("x").map(Number));
        bed = [Math.max(...pts.map(p => p[0])), Math.max(...pts.map(p => p[1]))];
      }
      return;
    }
    const key = line.slice(2, at), text = line.slice(at + 1).trim();
    if (key === "FEATURE") {
      flush();
      on = text !== "Custom";
      kind = ALWAYS.test(text) ? 2 : NEVER.test(text) ? 0 : 1;
    } else if (key === "LINE_WIDTH") { flush(); w = Math.min(255, Math.round(text * 100)); }
    else if (key === "LAYER_HEIGHT") { flush(); h = Math.min(255, Math.round(text * 100)); }
    else if (key === "Z_HEIGHT") { z = +text; tops.push(z); }
  }
  function command(line) {
    const c = line.charCodeAt(0), d = line.charCodeAt(1);
    if (c === 84) {   // T
      const t = parseInt(line.slice(1), 10);
      if (t < (colors.length || 32)) { flush(); tool = t; }
      return;
    }
    if (c === 77) {   // M
      if (line.startsWith("M82")) extrudeAbs = true;
      else if (line.startsWith("M83")) extrudeAbs = false;
      return;
    }
    if (c !== 71) return;
    const semi = line.indexOf(";");
    if (semi > 0) line = line.slice(0, semi);
    if (line.charCodeAt(2) !== 32) {
      if (line.startsWith("G90")) moveAbs = true;
      else if (line.startsWith("G91")) moveAbs = false;
      else if (line.startsWith("G92")) e = value(line, "E") || 0;
      return;
    }
    if (d < 48 || d > 51) return;   // G0 to G3
    let nx = value(line, "X"), ny = value(line, "Y"), ne = value(line, "E");
    nx = nx !== nx ? x : moveAbs ? nx : x + nx;
    ny = ny !== ny ? y : moveAbs ? ny : y + ny;
    let out = ne !== ne ? 0 : ne;
    if (extrudeAbs && ne === ne) { out = ne - e; e = ne; }
    if (layer && on && out > 0) {
      if (d < 50) draw(nx, ny);
      else {
        const cx = x + (value(line, "I") || 0), cy = y + (value(line, "J") || 0), r = Math.hypot(x - cx, y - cy);
        const a0 = Math.atan2(y - cy, x - cx);
        let turn = Math.atan2(ny - cy, nx - cx) - a0;
        if (d === 50 && turn >= 0) turn -= 2 * Math.PI;   // clockwise
        if (d === 51 && turn <= 0) turn += 2 * Math.PI;
        const steps = Math.max(1, Math.ceil(Math.abs(turn) * Math.sqrt(r) / .4));
        for (let i = 1; i <= steps; i++) {
          const px = i === steps ? nx : cx + r * Math.cos(a0 + turn * i / steps);
          const py = i === steps ? ny : cy + r * Math.sin(a0 + turn * i / steps);
          draw(px, py);
          x = px; y = py;
        }
      }
    }
    x = nx; y = ny;
  }
  const reader = stream.getReader(), decoder = new TextDecoder("latin1");
  let rest = "";
  for (;;) {
    const {done, value: bytes} = await reader.read();
    const text = rest + (done ? "\n" : decoder.decode(bytes, {stream: true}));
    let from = 0, to;
    while ((to = text.indexOf("\n", from)) >= 0) {
      if (to - from > 1) {
        const line = text.slice(from, to);
        if (line.charCodeAt(0) === 59) comment(line); else command(line);
      }
      from = to + 1;
    }
    rest = text.slice(from);
    if (done) break;
  }
  flush();
  if (!all.n) throw new Error("No layers were found in this file. Only files sliced by Bambu Studio or Orca Slicer can be shown.");
  start.push(all.n);
  return {all, start, tops, colors, bed};
}

// Splits the lines in what stays visible and what the layer above covers.
function split({all, start, bed}) {
  const d = all.data, layers = start.length - 1;
  const cols = Math.ceil(bed[0] / CELL) + 3, grid = new Uint16Array(cols * (Math.ceil(bed[1] / CELL) + 3));
  function walk(i, visit) {   // the cells along a line; stops when visit() returns true
    const o = i * STRIDE, x0 = d[o] / UNIT, y0 = d[o + 1] / UNIT, dx = d[o + 2] / UNIT - x0, dy = d[o + 3] / UNIT - y0;
    const steps = Math.max(1, Math.ceil(Math.hypot(dx, dy) / CELL));
    for (let s = 0; s <= steps; s++) {
      const cx = (x0 + dx * s / steps) / CELL + 1 | 0, cy = (y0 + dy * s / steps) / CELL + 1 | 0;
      if (visit(cy * cols + cx)) return true;
    }
    return false;
  }
  const skinStart = new Uint32Array(layers + 1), fillStart = new Uint32Array(layers + 1);
  let skins = 0;
  for (let n = 1; n <= layers; n++) {
    if (n < layers) {
      for (let i = start[n]; i < start[n + 1]; i++) {
        walk(i, c => { grid[c] = grid[c + 1] = grid[c - 1] = grid[c + cols] = grid[c - cols] = n; });
      }
    }
    for (let i = start[n - 1]; i < start[n]; i++) {
      const o = i * STRIDE + 7;
      if (d[o] === 1 && (n === layers || walk(i, c => grid[c] !== n))) d[o] = 2;
      if (d[o] === 2) skins++;
    }
    skinStart[n] = skins;
    fillStart[n] = start[n] - skins;
  }
  const skin = new Uint16Array(skins * STRIDE), fill = new Uint16Array((all.n - skins) * STRIDE);
  for (let i = 0, s = 0, f = 0; i < all.n; i++) {
    const line = d.subarray(i * STRIDE, (i + 1) * STRIDE);
    if (line[7] === 2) { skin.set(line, s); s += STRIDE; } else { fill.set(line, f); f += STRIDE; }
  }
  const box = [Infinity, Infinity, -Infinity, -Infinity];
  for (let o = 0; o < skin.length; o += STRIDE) {
    box[0] = Math.min(box[0], skin[o], skin[o + 2]); box[1] = Math.min(box[1], skin[o + 1], skin[o + 3]);
    box[2] = Math.max(box[2], skin[o], skin[o + 2]); box[3] = Math.max(box[3], skin[o + 1], skin[o + 3]);
  }
  return {skin, skinStart, fill, fillStart, box: box.map(v => v / UNIT)};
}

self.onmessage = async ({data}) => {
  try {
    const model = await read(await gcodeStream(data.url, data.plate));
    const out = {...split(model), tops: model.tops, colors: model.colors, bed: model.bed};
    self.postMessage(out, [out.skin.buffer, out.fill.buffer]);
  } catch (err) {
    self.postMessage({error: err.message || "The file could not be read."});
  }
};
