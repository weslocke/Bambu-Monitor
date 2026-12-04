/* Bambu Monitor — 3D view of a sliced file, layer by layer. The worker gcode.js reads the file, this draws it.
   PV.layers({url, plate}) → {el, layer(n), stop()}. Layers up to n are solid, the rest is see-through. */
(function () {
  "use strict";
  const {el, icon} = PV;
  const WORKER = document.currentScript.dataset.worker;
  const BYTES = 16;          // per line, see gcode.js
  const INSIDE = 24;         // layers below the current one whose inside is drawn too
  const FOV = .6;

  const LINE_VS = `#version 300 es
  precision highp float;
  layout(location=0) in vec4 line; layout(location=1) in float top; layout(location=2) in vec2 size; layout(location=3) in float tool;
  uniform mat4 view; uniform vec3 eye; uniform vec3 colors[32]; uniform float now;
  out vec3 shade; invariant gl_Position;
  void main() {
    vec2 a = line.xy / 100., b = line.zw / 100., d = normalize(b - a), n = vec2(-d.y, d.x);
    float w = size.x / 200., z = top / 100.;
    if (dot(n, eye.xy - a) < 0.) n = -n;                 // only the side towards the viewer is drawn
    int row = gl_VertexID >> 1;                           // 0 and 1: that side, 1 and 2: the top
    vec2 p = ((gl_VertexID & 1) == 0 ? a - d * w * .8 : b + d * w * .8) + n * (row == 2 ? -w : w);
    vec3 normal = row == 0 ? vec3(n, 0.) : row == 1 ? vec3(n * .6, .8) : vec3(n * -.3, .95);
    float light = .38 + .5 * max(dot(normal, normalize(vec3(eye.xy - p, eye.z * .6 + 60.))), 0.) + .2 * normal.z;
    vec3 c = colors[int(tool) & 31] * .9 + .07;
    shade = (abs(top - now) < .5 ? mix(c, vec3(1.), .45) : c) * light;
    gl_Position = view * vec4(p, row == 0 ? z - size.y / 100. : z, 1.);
  }`;
  const LINE_FS = `#version 300 es
  precision mediump float;
  in vec3 shade; uniform float alpha; out vec4 color;
  void main() { color = vec4(shade * alpha, alpha); }`;
  const BED_VS = `#version 300 es
  layout(location=0) in vec2 p; uniform mat4 view;
  void main() { gl_Position = view * vec4(p, 0., 1.); }`;
  const BED_FS = `#version 300 es
  precision mediump float;
  out vec4 color;
  void main() { color = vec4(.17, .17, .18, .17); }`;

  function program(gl, vs, fs) {
    const p = gl.createProgram();
    for (const [type, src] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]]) {
      const s = gl.createShader(type);
      gl.shaderSource(s, src);
      gl.compileShader(s);
      gl.attachShader(p, s);
    }
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p) || "WebGL");
    return p;
  }
  function buffer(gl, data) {
    const b = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, b);
    gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
    return b;
  }
  const rgb = hex => [1, 3, 5].map(i => (parseInt(hex.slice(i, i + 2), 16) || 0) / 255);

  function scene(canvas, m) {
    const gl = canvas.getContext("webgl2", {antialias: true, alpha: true});
    if (!gl) throw new Error("This browser cannot show 3D images.");
    const lines = program(gl, LINE_VS, LINE_FS), bed = program(gl, BED_VS, BED_FS);
    const skin = buffer(gl, m.skin), fill = buffer(gl, m.fill);
    const grid = [];
    for (let i = 0; i <= m.bed[0]; i += 16) grid.push(i, 0, i, m.bed[1]);
    for (let i = 0; i <= m.bed[1]; i += 16) grid.push(0, i, m.bed[0], i);
    const plate = buffer(gl, new Float32Array(grid));
    const uniform = name => gl.getUniformLocation(lines, name);
    const at = {view: uniform("view"), eye: uniform("eye"), alpha: uniform("alpha"), now: uniform("now")};
    const colors = new Float32Array(96).fill(.6);
    m.colors.slice(0, 32).forEach((c, i) => colors.set(rgb(c), i * 3));
    gl.useProgram(lines);
    gl.uniform3fv(uniform("colors"), colors);
    gl.enable(gl.DEPTH_TEST);
    gl.depthFunc(gl.LEQUAL);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);

    const total = m.tops.length, height = m.tops[total - 1];
    const mid = [(m.box[0] + m.box[2]) / 2, (m.box[1] + m.box[3]) / 2, height / 2];
    const radius = Math.max(15, Math.hypot(m.box[2] - m.box[0], m.box[3] - m.box[1], height) / 2);
    const cam = {yaw: -.6, pitch: .55, zoom: 1};
    let layer = total, frame = 0;

    function axes({yaw, pitch}) {
      const cp = Math.cos(pitch), sp = Math.sin(pitch), cy = Math.cos(yaw), sy = Math.sin(yaw);
      return {back: [sy * cp, -cy * cp, sp], right: [cy, sy, 0], up: [-sy * sp, cy * sp, cp]};
    }
    const first = axes(cam);
    function distance(aspect, f) {   // from where the whole model fits, as it is first shown
      let most = 0;
      for (const x of [m.box[0], m.box[2]]) for (const y of [m.box[1], m.box[3]]) for (const z of [0, height]) {
        const dot = v => v[0] * (x - mid[0]) + v[1] * (y - mid[1]) + v[2] * (z - mid[2]);
        most = Math.max(most, dot(first.back) + f * Math.max(Math.abs(dot(first.right)) / aspect, Math.abs(dot(first.up))));
      }
      return Math.max(40, most * 1.1);
    }
    function camera() {   // column-major projection × view, and where the viewer is
      const aspect = canvas.width / canvas.height, f = 1 / Math.tan(FOV / 2);
      const dist = distance(aspect, f) / cam.zoom, {back, right, up} = axes(cam);
      const eye = mid.map((v, i) => v + back[i] * dist);
      const dot = v => v[0] * eye[0] + v[1] * eye[1] + v[2] * eye[2];
      const near = Math.max(1, dist - radius * 3), far = dist + radius * 3 + m.bed[0];
      const a = (far + near) / (near - far), b = 2 * far * near / (near - far), out = [];
      for (let i = 0; i < 3; i++) out.push(right[i] * f / aspect, up[i] * f, back[i] * a, -back[i]);
      out.push(-dot(right) * f / aspect, -dot(up) * f, -dot(back) * a + b, dot(back));
      return {view: new Float32Array(out), eye};
    }
    function draw(buf, from, to) {
      if (to <= from) return;
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      [[4, gl.UNSIGNED_SHORT, 0], [1, gl.UNSIGNED_SHORT, 8], [2, gl.UNSIGNED_BYTE, 10], [1, gl.UNSIGNED_SHORT, 12]].forEach(([n, type, off], i) => {
        gl.enableVertexAttribArray(i);
        gl.vertexAttribPointer(i, n, type, false, BYTES, from * BYTES + off);
        gl.vertexAttribDivisor(i, 1);
      });
      gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 6, to - from);
    }
    function paint() {
      frame = 0;
      const ratio = Math.min(2, window.devicePixelRatio || 1);
      const cw = Math.round(canvas.clientWidth * ratio), ch = Math.round(canvas.clientHeight * ratio);
      if (!cw || !ch || gl.isContextLost()) return;
      if (canvas.width !== cw || canvas.height !== ch) { canvas.width = cw; canvas.height = ch; }
      gl.viewport(0, 0, cw, ch);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      const {view, eye} = camera();
      gl.useProgram(bed);
      gl.uniformMatrix4fv(gl.getUniformLocation(bed, "view"), false, view);
      gl.bindBuffer(gl.ARRAY_BUFFER, plate);
      for (let i = 1; i < 4; i++) gl.disableVertexAttribArray(i);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
      gl.vertexAttribDivisor(0, 0);
      gl.drawArrays(gl.LINES, 0, grid.length / 2);

      gl.useProgram(lines);
      gl.uniformMatrix4fv(at.view, false, view);
      gl.uniform3fv(at.eye, eye);
      gl.uniform1f(at.alpha, 1);
      gl.uniform1f(at.now, layer && layer < total ? Math.round(m.tops[layer - 1] * 100) : -1);
      draw(skin, 0, m.skinStart[layer]);
      if (layer < total) {
        draw(fill, m.fillStart[Math.max(0, layer - INSIDE)], m.fillStart[layer]);
        // what is still to come: first only its depth, so that the see-through part does not add up
        gl.colorMask(false, false, false, false);
        draw(skin, m.skinStart[layer], m.skinStart[total]);
        gl.colorMask(true, true, true, true);
        gl.enable(gl.BLEND);
        gl.uniform1f(at.alpha, .3);
        draw(skin, m.skinStart[layer], m.skinStart[total]);
        gl.disable(gl.BLEND);
      }
    }
    const redraw = () => { if (!frame) frame = requestAnimationFrame(paint); };

    let drag = null;
    const turn = (dx, dy) => {
      cam.yaw -= dx;
      cam.pitch = Math.max(.03, Math.min(1.55, cam.pitch + dy));
      redraw();
    };
    const zoom = by => { cam.zoom = Math.max(.4, Math.min(12, cam.zoom * by)); redraw(); };
    canvas.addEventListener("pointerdown", e => { drag = [e.clientX, e.clientY]; canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener("pointermove", e => {
      if (!drag) return;
      turn((e.clientX - drag[0]) * .008, (e.clientY - drag[1]) * .008);
      drag = [e.clientX, e.clientY];
    });
    for (const end of ["pointerup", "pointercancel"]) canvas.addEventListener(end, () => { drag = null; });
    canvas.addEventListener("wheel", e => {   // the page scrolls on, unless the model was clicked first
      if (document.activeElement !== canvas) return;
      e.preventDefault();
      zoom(Math.exp(-e.deltaY * .0012));
    }, {passive: false});
    canvas.addEventListener("keydown", e => {
      const act = {ArrowLeft: [-.1, 0], ArrowRight: [.1, 0], ArrowUp: [0, .1], ArrowDown: [0, -.1]}[e.key];
      if (act) turn(...act);
      else if (e.key === "+" || e.key === "=") zoom(1.2);
      else if (e.key === "-") zoom(1 / 1.2);
      else return;
      e.preventDefault();
    });
    const size = new ResizeObserver(redraw);
    size.observe(canvas);
    return {
      total,
      layer(n) { n = Math.max(0, Math.min(total, n)); if (n !== layer) { layer = n; redraw(); } },
      stop() {
        size.disconnect();
        cancelAnimationFrame(frame);
        const lose = gl.getExtension("WEBGL_lose_context");
        if (lose) lose.loseContext();
      },
    };
  }

  PV.layers = function ({url, plate, ready}) {
    const box = el("div", "model3d"), canvas = el("canvas"), msg = el("p", null, "Loading the model…");
    canvas.tabIndex = 0;
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", "3D view of the print. Drag or use the arrow keys to turn it; click it first to zoom with the wheel.");
    msg.setAttribute("role", "status");
    // how high the print is, next to the model: it stays put when the model is turned
    const gauge = el("div", "gauge"), whole = el("span", "num"), fill = el("i"), mark = el("b", "num");
    gauge.setAttribute("aria-hidden", "true");   // the layer is also there as text
    gauge.hidden = true;
    gauge.append(whole, fill, mark);
    box.append(canvas, msg, gauge);
    let view = null, want = null, tops = [];
    function height(n) {
      const all = tops[tops.length - 1], mm = n > 0 ? tops[Math.min(n, tops.length) - 1] : 0;
      fill.style.height = mark.style.bottom = `${mm / all * 100}%`;
      mark.textContent = PV.fmt(mm);
    }
    const worker = new Worker(WORKER);
    const fail = text => { msg.textContent = text; msg.hidden = false; canvas.hidden = true; };
    worker.onmessage = ({data}) => {
      worker.terminate();
      if (data.error) { fail(data.error); return; }
      try { view = scene(canvas, data); } catch (e) { fail(e.message); return; }
      msg.hidden = true;
      tops = data.tops;
      whole.textContent = `${PV.fmt(tops[tops.length - 1])} mm`;
      gauge.hidden = false;
      height(want ?? tops.length);
      if (want != null) view.layer(want);
      if (ready) ready(view.total, data.tops);
    };
    worker.onerror = () => fail("The model could not be read.");
    worker.postMessage({url: new URL(url, location.href).href, plate});
    return {
      el: box,
      layer(n) { want = n; if (view) { view.layer(n); height(n); } },
      stop() { worker.terminate(); if (view) view.stop(); box.remove(); },
    };
  };

  // ---------- on the page of a print: with a slider, which follows a running print until it is moved ----------
  const panel = document.getElementById("layers");
  if (!panel) return;
  let now = null, open = null;
  function show() {
    const slider = el("input"), text = el("output", "num"), bar = el("div", "layerbar"), live = el("button", "btn small");
    slider.type = "range";
    slider.min = 0;
    slider.setAttribute("aria-label", "Layer");
    live.type = "button";
    live.append(icon("play"), el("span", null, "Follow the print"));
    live.hidden = true;
    let tops = [], follow = now != null;
    function set(n) {
      slider.value = n;
      n = Number(slider.value);
      text.textContent = `Layer ${n} of ${tops.length}${n ? ` · ${PV.fmt(tops[n - 1])} mm` : ""}`;
      model.layer(n);
    }
    const model = PV.layers({url: panel.dataset.url, plate: panel.dataset.plate, ready(total, list) {
      tops = list;
      slider.max = total;
      bar.hidden = false;
      set(follow && now != null ? now : total);
    }});
    bar.hidden = true;
    bar.append(slider, text, live);
    slider.addEventListener("input", () => { follow = false; live.hidden = now == null; set(slider.value); });
    live.addEventListener("click", () => { follow = true; live.hidden = true; set(now); });
    panel.querySelector("button").remove();
    panel.querySelector(".hint").remove();
    panel.append(model.el, bar);
    open = {update() { if (now == null) live.hidden = true; else if (follow && tops.length) set(now); }};
  }
  panel.querySelector("button").addEventListener("click", show);
  PV.pageLayer = function (n) {   // from live.js: the layer this print is at, null when it is not running
    now = n;
    if (open) open.update();
  };
})();
