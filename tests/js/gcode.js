/* Runs static/gcode.js in Node on a small sliced file. Started by tests/test_fixes.py. */
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm"), assert = require("assert");
const layer = (z, body) => `; CHANGE_LAYER\n; Z_HEIGHT: ${z}\n; LAYER_HEIGHT: 0.2\n${body}`;
const square = (x, y, s) => `G1 X${x} Y${y}\nG1 X${x + s} E1\nG1 Y${y + s} E1\nG1 X${x} E1\nG1 Y${y} E1\n`;
const text = `; filament_colour = #FF0000;#00FF00
; printable_area = 0x0,256x0,256x256,0x256
G91
G1 X5 E5
G90
M83
T0
` + layer(0.2, "; FEATURE: Outer wall\n" + square(10, 10, 20) + "; FEATURE: Inner wall\n" + square(12, 12, 4) + square(24, 24, 4))
  + layer(0.4, "T1\nT255\n; FEATURE: Inner wall\n" + square(12, 12, 4) + "G1 X100 E-1\n; FEATURE: Outer wall\nG1 X50 Y50\nG1 X51 E.1\nG1 X52 E.1\n"
  + "G1 X60 Y50\nG3 X60 Y50 I-5 J0 E3\n; FEATURE: Custom\nG1 X90 E9\n");

let out;
const context = {
  self: {postMessage: m => { out = m; }}, fetch: async () => ({ok: true, body: new Blob([text]).stream()}),
  TextDecoder, DecompressionStream, Blob,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "..", "static", "gcode.js"), "utf8"), context);
(async () => {
  await context.self.onmessage({data: {url: "x.gcode", plate: 1}});
  assert.ifError(out.error);
  assert.deepStrictEqual([...out.tops], [0.2, 0.4]);
  // layer 1: the outer wall (4) and the inner square that nothing covers (4); the other one is under layer 2
  assert.strictEqual(out.skinStart[1], 8);
  assert.strictEqual(out.fillStart[2], 4);
  const line = i => [...out.skin.slice(i * 8, i * 8 + 7)];
  assert.deepStrictEqual(line(0), [1000, 1000, 3000, 1000, 20, 42 | 20 << 8, 0]);
  assert.deepStrictEqual(line(12).slice(0, 5).concat(line(12)[6]), [5000, 5000, 5200, 5000, 40, 1]);   // two moves joined, second filament
  assert(out.box[0] >= 10 && out.box[2] <= 60.01, "a full circle stays where it is, purging is left out");
  context.fetch = async () => ({ok: true, body: new Blob(["G1 X1\n"]).stream()});
  await context.self.onmessage({data: {url: "x.gcode"}});
  assert(out.error);
})().catch(e => { console.error(e.message); process.exit(1); });
