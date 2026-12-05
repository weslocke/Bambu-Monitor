/* Bambu Monitor — live status from /api/live (the MQTT listener).
   Home page: hero per printer (camera image, progress, temperatures, AMS) and live camera images on
   the cards of running prints. Detail page: live box for the print that is running now. */
(function () {
  "use strict";
  const {el, icon, dur, deg, fmt} = PV;
  PV.ownsLive = true;
  const SNAP_MS = 30000;
  const WATCH_MS = 20000;   // how often to check that live video is still live; starting a stream takes a few seconds
  const hero = document.getElementById("live");
  const pageLive = document.getElementById("pagelive");
  const snapUrl = id => `/printers/${id}/snapshot.jpg?t=${Date.now()}`;
  const isActive = p => PV.ACTIVE.includes(p.gcode_state);

  // ---------- cards: running prints without an own cover show the camera image (new every 30 s) ----------
  // When the live status says the print is no longer running: one last image (label "end"), then stop.
  function snapFailed(img) {   // no camera image: back to the thumbnail, or "No photo"
    const tag = img.parentElement.querySelector(".snaptag");
    if (tag) tag.remove();
    if (img.dataset.fallback) {
      const thumb = el("img");
      thumb.alt = "";
      thumb.src = img.dataset.fallback;
      img.replaceWith(thumb);
    } else {
      const box = el("div", "noimg");
      box.append(icon("image"), el("span", null, "No photo"));
      img.replaceWith(box);
    }
  }
  function refreshSnap(img, last) {
    const next = new Image();
    next.onload = () => {
      img.src = next.src;
      if (last) {
        img.dataset.done = "1";
        const tag = img.parentElement.querySelector(".snaptag");
        if (tag) { tag.classList.add("end"); tag.querySelector(".t").textContent = "End"; }
      }
    };
    next.src = snapUrl(img.dataset.printer);
  }
  for (const img of document.querySelectorAll("img.livesnap")) {
    img.addEventListener("error", () => snapFailed(img), {once: true});
    if (img.complete && !img.naturalWidth) snapFailed(img);   // already failed before this script ran
  }
  let activePrints = null;   // print ids that are running according to the listener (null = unknown)
  setInterval(() => {
    if (document.hidden) return;
    for (const img of document.querySelectorAll("img.livesnap:not([data-done])")) {
      const ended = activePrints !== null && !activePrints.has(Number(img.dataset.print));
      refreshSnap(img, ended);
    }
  }, SNAP_MS);

  // ---------- pieces ----------
  function tempTile(ic, label, t) {
    const tile = el("div", "temp");
    tile.append(icon(ic), el("span", "tl", label), el("span", "tv num", deg(t && t.cur)));
    if (t && t.target) tile.append(el("span", "tar num", `/ ${deg(t.target)}`));
    return tile;
  }
  function temps(p) {
    const t = p.temps || {};
    if (!p.connected || !(t.nozzle || t.bed)) return null;
    const row = el("div", "temps");
    const dual = Array.isArray(p.nozzles) && p.nozzles.length > 1;
    if (dual) {
      // dual-nozzle printers (H2D, H2C): both nozzles, the active one marked with a word, not colour alone
      row.classList.add("dual");
      for (const n of p.nozzles) {
        const tile = tempTile("nozzle", `${n.name} nozzle`, n);
        if (n.active) {
          tile.classList.add("on");
          const tag = el("span", "act");
          tag.append(icon("check", "bico"), "active");
          tile.append(tag);
        }
        row.append(tile);
      }
      row.append(tempTile("bed", "Bed", t.bed));
    } else {
      row.append(tempTile("nozzle", "Nozzle", t.nozzle), tempTile("bed", "Bed", t.bed));
    }
    if (t.chamber && t.chamber.cur != null) row.append(tempTile("box", "Chamber", t.chamber));
    return row;
  }
  function progress(pct, label) {
    const bar = el("div", "progress"), fill = el("span");
    const v = Math.max(0, Math.min(100, pct || 0));
    bar.setAttribute("role", "progressbar");
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
    bar.setAttribute("aria-valuenow", String(v));
    bar.setAttribute("aria-label", label || "Print progress");
    fill.style.width = v + "%";
    bar.append(fill);
    return bar;
  }
  function stat(value, label) {
    const d = el("div");
    d.append(el("span", "sv num", value), el("span", "sl", label));
    return d;
  }
  function trayDot(tray) {
    const dot = el("i", "sw"), c = (tray.colors || [tray.color]).filter(Boolean).map(x => "#" + x);
    if (c.length > 1) {   // several colours: a gradient, or a slice of each
      const part = 360 / c.length;
      dot.style.background = tray.gradient ? `linear-gradient(90deg, ${c.join(", ")})`
        : `conic-gradient(${c.map((x, i) => `${x} ${i * part}deg ${(i + 1) * part}deg`).join(", ")})`;
    } else dot.style.background = c[0] || "transparent";
    return dot;
  }
  function slotList(slots) {
    const list = el("ul", "slots");
    for (const s of slots) {
      const li = el("li", s.type ? (s.low ? "low" : "") : "none"), text = el("div"), name = s.name || s.type;
      text.append(el("span", "what", name ? name.replace(/ \(.*\)$/, "") : "Empty"));
      if (s.color_name) text.append(el("span", "sr", s.color_name));
      if (s.remain != null) {
        const left = el("small", "left num");
        if (s.low) left.append(icon("alert", "bico"), el("span", "sr", "Low: "));
        left.append(`${s.remain}%`);
        text.append(left);
      }
      if (s.slot != null) li.append(el("b", "num", String(s.slot)));
      li.append(trayDot(s), text);
      // not a title: the browser closes that each time the card is renewed
      if (name) li.dataset.tip = [name, s.color_name, s.remain != null && `${s.remain}% left${s.grams != null ? ` (${s.grams} g)` : ""}`]
        .filter(Boolean).join("\n");
      list.append(li);
    }
    return list;
  }
  function infoRow(p) {
    const row = el("div", "inforow");
    if (p.speed) {
      const s = el("span");
      s.append(icon("speed"), el("span", "num", `${p.speed.name}${p.speed.percent ? ` ${p.speed.percent}%` : ""}`));
      s.title = "Speed profile";
      row.append(s);
    }
    const fans = p.fans || {};
    const fanText = ["part", "aux", "chamber", "heatbreak"].filter(k => fans[k] != null).map(k => `${k} ${fans[k]}%`).join(" · ");
    if (fanText) {
      const s = el("span");
      s.append(icon("fan"), el("span", "num", fanText));
      s.title = "Fans";
      row.append(s);
    }
    if (p.tray) {
      const s = el("span");
      s.append(trayDot(p.tray), [p.tray.label, p.tray.name || p.tray.type].filter(Boolean).join(" · "));
      s.title = "Active filament";
      row.append(s);
    }
    return row.childElementCount ? row : null;
  }
  function spark(values, title) {
    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("class", "spark");
    svg.setAttribute("viewBox", "0 0 100 24");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("role", "img");
    const label = title + (values.length ? `: ${fmt(Math.min(...values))}–${fmt(Math.max(...values))}` : ": no readings yet");
    svg.setAttribute("aria-label", label);
    const t = document.createElementNS(NS, "title");
    t.textContent = label;
    svg.append(t);
    if (values.length > 1) {
      const lo = Math.min(...values), hi = Math.max(...values), span = (hi - lo) || 1;
      const pts = values.map((v, i) => `${(i / (values.length - 1) * 100).toFixed(1)},${(22 - (v - lo) / span * 20).toFixed(1)}`);
      const line = document.createElementNS(NS, "polyline");
      line.setAttribute("points", pts.join(" "));
      line.setAttribute("vector-effect", "non-scaling-stroke");
      svg.append(line);
    }
    return svg;
  }
  function amsList(p) {
    const ams = p.ams || [];
    if (!ams.length) return null;
    const list = el("div", "amslist");
    for (const u of ams) {
      const row = el("div", "amsrow");
      row.append(el("span", "amsname", u.name));
      if (u.id === "external") {
        row.classList.add("ext");
        row.append(slotList(u.slots), el("span", null, "As set on the printer"));
        list.append(row);
        continue;
      }
      const hum = u.humidity_pct != null ? `${fmt(u.humidity_pct)}%` : (u.humidity_level != null ? `level ${u.humidity_level}` : "–");
      const h = el("span", "num");
      h.append(icon("drop"), el("span", "sr", "Humidity "), hum);
      const t = el("span", "num");
      t.append(icon("thermo"), el("span", "sr", "Temperature "), u.temp != null ? `${fmt(u.temp)}°C` : "–");
      const hist = ((p.ams_history || {})[u.id] || []);
      const useLevel = u.humidity_pct == null;
      row.append(h, t, spark(hist.map(r => useLevel ? r[2] : r[1]).filter(v => v != null),
                             `Humidity, last 24 hours (${useLevel ? "level" : "%"})`));
      const n = (u.slots || []).length;
      if (n) row.append(slotList(u.slots));
      row.style.flex = `${Math.max(n, 2)} 1 ${Math.max(n * 118 + 14, 250)}px`;   // as wide as its slots: small units share a line
      list.append(row);
    }
    return list;
  }
  function hmsList(p) {
    const lines = [];
    if (p.gcode_state === "FAILED" && (p.error_text || p.error)) {
      lines.push([p.error_text || "Print error", p.error, null]);
    }
    for (const h of (p.hms || [])) lines.push([h.text || h.module || "Printer message", h.code, h.url]);
    if (!lines.length) return null;
    const box = el("div", "hms");
    box.setAttribute("role", "status");
    for (const [text, code, url] of lines) {
      const row = el("div"), body = el("span");
      body.append(text);
      if (code) {
        body.append(" · ");
        if (url) {
          const a = el("a", "link num", code);
          a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer";
          body.append(a);
        } else body.append(el("span", "num", code));
      }
      row.append(icon("alert"), body);
      box.append(row);
    }
    return box;
  }

  // ---------- camera / image box of an active printer (persists between polls) ----------
  function mediaBox(printerId, hasCamera) {
    const box = el("div", "cam"), img = el("img"), tag = el("span", "livetag");
    const ph = el("div", "noimg");
    ph.append(icon("image"), el("span", null, "No image"));
    const ctl = el("div", "camctl"), msg = el("div", "cammsg");
    msg.hidden = true;
    msg.setAttribute("role", "status");
    img.alt = "";
    img.hidden = true;
    tag.hidden = true;
    box.append(ph, img, tag, ctl, msg);
    let want = null, timer = null, fallback = null, video = false, watch = null;
    const vbtn = el("button", "btn small glass");
    vbtn.type = "button";
    vbtn.setAttribute("aria-pressed", "false");
    vbtn.append(icon("video"), el("span", null, "Live video"));
    const tab = el("a", "btn small glass icon");
    tab.href = `/printers/${printerId}/camera`;
    tab.target = "_blank";
    tab.rel = "noopener";
    tab.title = "Open the live video in a new tab";
    tab.setAttribute("aria-label", "Open the live video in a new tab");
    tab.append(icon("external"));
    // A printer with two cameras (a P3C with a BirdsEye camera) shows one of them in its live view
    const cbtn = el("button", "btn small glass"), clabel = el("span");
    cbtn.type = "button";
    cbtn.hidden = true;
    cbtn.append(icon("camera"), clabel);
    let cams = null, pending = null, pendingTimer = null;
    if (hasCamera) ctl.append(vbtn, cbtn, tab);
    function showCameras() {
      const other = cams && cams.choices.find(c => c.id !== cams.current);
      cbtn.hidden = !other || off;
      if (!other) return;
      cbtn.disabled = pending != null;
      clabel.textContent = pending != null ? "Switching…" : other.name;
      cbtn.title = `Show the ${other.name.toLowerCase()} in the printer's live view (also in Bambu Studio and Handy)`;
      cbtn.dataset.camera = other.id;
    }
    function endPending(text) {
      clearTimeout(pendingTimer);
      pending = null;
      if (text) { msg.textContent = text; msg.hidden = false; setTimeout(() => { if (msg.textContent === text) msg.hidden = !off; }, 6000); }
      showCameras();
    }
    cbtn.addEventListener("click", async () => {
      const id = Number(cbtn.dataset.camera);
      pending = id;
      showCameras();
      const body = new FormData();
      body.append("camera", id);
      let ok = false;
      try { ok = (await fetch(`/printers/${printerId}/camera/switch`, {method: "POST", body})).ok; } catch (e) { /* below */ }
      if (!ok) return endPending("The printer could not be asked to switch cameras. Is it connected?");
      // the printer's next report says whether it switched
      pendingTimer = setTimeout(() => endPending("The printer did not switch cameras."), 20000);
    });
    const OFF_TEXT = "LAN Only Liveview is off on the printer. Turn it on at the printer's screen to see the camera.";
    let off = false;

    function setTag(kind) {
      tag.hidden = !(kind === "snap" || kind === "video");
      tag.replaceChildren(icon(kind === "video" ? "video" : "camera", "bico"), kind === "video" ? "Live video" : "Live");
    }
    function show(url, alt) {
      img.alt = alt;
      img.hidden = false;
      ph.hidden = true;
      img.src = url;
    }
    img.addEventListener("error", () => {
      if (!img.getAttribute("src")) return;
      if (video) {
        videoFailed();
        return;
      }
      if (want && want.kind === "snap" && fallback && img.src.indexOf(fallback) === -1) {
        tag.hidden = true;
        show(fallback, "");
      } else {
        img.hidden = true;
        ph.hidden = false;
        tag.hidden = true;
      }
    });
    img.addEventListener("load", () => { if (video) msg.hidden = true; });

    // When the stream dries up the browser keeps showing the last image without any event, so ask the server.
    const videoStatus = () => fetch(`/printers/${printerId}/camera.json`, {cache: "no-store"}).then(r => r.json());
    async function videoFailed() {
      stopVideo();
      let text = "No live video from the printer right now.";
      try { text = (await videoStatus()).text || text; } catch (e) { /* keep the general text */ }
      if (video) return;
      msg.textContent = off ? OFF_TEXT : text;
      msg.hidden = false;
    }
    async function watchVideo() {
      const mine = watch;
      let live = true;
      try { live = (await videoStatus()).live; } catch (e) { live = false; }
      if (video && watch === mine && !live) videoFailed();
    }

    function apply() {
      clearInterval(timer);
      if (video) return;
      setTag(want && want.kind);
      if (!want) { img.removeAttribute("src"); img.hidden = true; ph.hidden = false; return; }
      if (want.kind === "snap") {
        show(snapUrl(want.url), "Camera image of the printer");
        timer = setInterval(() => {
          if (document.hidden || video) return;
          const next = new Image();   // load first, then swap: no flicker
          next.onload = () => {
            if (video || !want || want.kind !== "snap") return;
            setTag("snap");   // also after a failure: the camera is back
            show(next.src, "Camera image of the printer");
          };
          next.src = snapUrl(want.url);
        }, SNAP_MS);
      } else {
        show(want.url, "Cover of the print");
      }
    }
    function startVideo() {
      video = true;
      clearInterval(timer);
      clearInterval(watch);
      watch = setInterval(watchVideo, WATCH_MS);
      vbtn.setAttribute("aria-pressed", "true");
      setTag("video");
      msg.textContent = "Loading live video…";
      msg.hidden = false;
      show(`/printers/${printerId}/camera.mjpg?t=${Date.now()}`, "Live video of the printer");
    }
    function stopVideo() {
      video = false;
      clearInterval(watch);
      vbtn.setAttribute("aria-pressed", "false");
      msg.hidden = !off;
      if (off) msg.textContent = OFF_TEXT;
      img.removeAttribute("src");
      apply();
    }
    vbtn.addEventListener("click", () => { video ? stopVideo() : startVideo(); });
    // no stream to a tab nobody is looking at
    let resume = false;
    const onVisibility = () => {
      if (document.hidden && video) { resume = true; stopVideo(); }
      else if (!document.hidden && resume) { resume = false; startVideo(); }
    };
    document.addEventListener("visibilitychange", onVisibility);
    return {
      el: box,
      set(kind, url, fb) {   // kind: "snap" (url = printer id), "img" or null
        fallback = fb || null;
        const key = kind && `${kind}:${url}`;
        if ((want && want.key) === key) return;
        want = kind ? {kind, url, key} : null;
        apply();
      },
      setCameras(c) {   // {current, choices} from the printer, or null
        cams = c || null;
        if (pending != null && cams && cams.current === pending) {
          endPending();
          if (video) startVideo();   // the stream may restart on the printer's side
        }
        showCameras();
      },
      setOff(isOff) {   // the printer reports its camera stream as switched off
        isOff = !!isOff;
        if (isOff === off) return;
        off = isOff;
        vbtn.disabled = tab.hidden = off;
        showCameras();
        if (off && video) stopVideo();
        msg.textContent = off ? OFF_TEXT : "";
        msg.hidden = !off;
      },
      stop() {   // the box is removed from the page
        document.removeEventListener("visibilitychange", onVisibility);
        clearInterval(timer);
        clearInterval(watch);
        clearTimeout(pendingTimer);
        video = false;
        img.removeAttribute("src");
      },
    };
  }
  function chooseMedia(p, media) {
    const active = isActive(p), cam = p.camera && !p.camera_off;
    media.setOff(p.camera_off);
    media.setCameras(p.cameras);
    if (active && cam && !p.own_cover) media.set("snap", p.printer_id, p.cover || p.printer_photo);
    else if (p.cover) media.set("img", p.cover);
    else if (active && cam) media.set("snap", p.printer_id, p.printer_photo);
    else if (p.printer_photo) media.set("img", p.printer_photo);
    else media.set(null);
  }

  // ---------- 3D view of the running print, next to the camera ----------
  let show3d = window.innerWidth >= 900;   // the file can be large: on a phone only when asked for
  try { show3d = JSON.parse(localStorage.getItem("pv-3d")) ?? show3d; } catch (e) { /* private window */ }
  function placeModel(item, p) {
    const url = p.view ? p.view.url : null;
    if (!item.btn) {
      item.btn = el("button", "btn small glass");
      item.btn.type = "button";
      item.btn.append(icon("layers"), el("span", null, "3D model"));
      item.btn.addEventListener("click", () => {
        show3d = !show3d;
        try { localStorage.setItem("pv-3d", show3d); } catch (e) { /* private window */ }
        for (const it of items.values()) if (it.btn) placeModel(it, it.last);
      });
      item.media.el.querySelector(".camctl").append(item.btn);
    }
    item.last = p;
    item.btn.hidden = !url;
    item.btn.setAttribute("aria-pressed", String(show3d));
    const want = show3d ? url : null;
    if (want !== item.modelUrl) {
      if (item.model) item.model.stop();
      item.model = want ? PV.layers({url: want, plate: p.plate_idx}) : null;
      item.modelUrl = want;
      if (item.model) item.media.el.after(item.model.el);
      item.stage.classList.toggle("two", !!want);
    }
    if (item.model) item.model.layer(p.gcode_state === "PREPARE" ? 0 : p.layer || 0);
  }
  function dropItem(item) {
    if (item.media) item.media.stop();
    if (item.model) item.model.stop();
    item.root.remove();
  }

  // ---------- hero ----------
  function headOf(p) {
    const head = el("header", "hhead"), h = el("h1", "htitle"), who = el("div"), pr = el("span", "printer");
    if (p.print_id) {
      const a = el("a", null, p.name || "Print");
      a.href = "/print/" + p.print_id;
      h.append(a);
    } else h.textContent = p.name || "Print";
    pr.append(icon("printer"), p.printer || "Printer");
    if (p.plate_cnt > 1 && p.plate_idx) pr.append(` · plate ${p.plate_idx} of ${p.plate_cnt}`);
    who.append(pr, h);
    head.append(who, PV.badge(PV.state(p), "flat"));
    return head;
  }
  function bodyOf(p) {
    const body = el("div", "hbody"), job = el("div"), machine = el("div"), stats = el("div", "stats");
    stats.append(stat(`${p.percent ?? "–"}%`, "done"),
                 stat(`${p.layer ?? "–"}/${p.total_layers ?? "–"}`, "layer"),
                 stat(dur(p.remaining_min), "left"),
                 stat(PV.endClock(p.remaining_min) || "–", "done at"));
    for (const part of [progress(p.percent), stats, hmsList(p), infoRow(p)]) if (part) job.append(part);
    const t = temps(p), ams = amsList(p);
    if (t) machine.append(t);
    body.append(job, machine);
    if (ams) body.append(ams);
    return body;
  }
  function idleCard(p, item) {
    const card = el("article", "hidle");
    card.setAttribute("aria-label", p.printer || "Printer");
    const pic = item.pic || el("div", "pic");
    const url = p.printer_photo || null;
    if (pic.dataset.url !== (url || "")) {
      pic.replaceChildren(url ? Object.assign(el("img"), {src: url, alt: ""}) : icon("printer"));
      pic.dataset.url = url || "";
    }
    item.pic = pic;
    const who = el("div", "who");
    who.append(el("strong", null, p.printer || "Printer"), PV.badge(PV.state(p)));
    if ((p.gcode_state === "FINISH" || p.gcode_state === "FAILED") && p.name) {
      const last = el("span", "meta");
      if (p.print_id) {
        const a = el("a", "link", p.name);
        a.href = "/print/" + p.print_id;
        last.append("Last print: ", a);
      } else last.append(`Last print: ${p.name}`);
      who.append(last);
    }
    if (p.camera_off) {
      const note = el("span", "meta camoff");
      note.append(icon("alert", "bico"), "LAN Only Liveview is off on the printer");
      who.append(note);
    }
    card.append(pic, who);
    const t = temps(p);
    if (t) card.append(t);
    for (const part of [hmsList(p), amsList(p)]) if (part) card.append(part);
    return card;
  }

  const items = new Map();   // printer id → {root, and when it is printing: media, stage, head, body, model}
  function renderHero(data) {
    const printers = [...(data.printers || [])].sort((a, b) => isActive(b) - isActive(a));   // what is printing first
    hero.hidden = !printers.length;
    for (const [id, item] of items) {
      const p = printers.find(x => x.printer_id === id);
      if (p && isActive(p) === !!item.media) continue;
      dropItem(item);
      items.delete(id);
    }
    printers.forEach((p, i) => {
      const item = items.get(p.printer_id) || {};
      items.set(p.printer_id, item);
      if (isActive(p)) {
        if (!item.root) {
          item.root = el("article", "hmain");
          item.media = mediaBox(p.printer_id, p.camera);
          item.stage = el("div", "stage");
          item.stage.append(item.media.el);
          item.head = el("header");
          item.body = el("div");
          item.root.append(item.head, item.stage, item.body);
        }
        item.root.setAttribute("aria-label", `${p.printer}: ${p.name || "print"}`);
        chooseMedia(p, item.media);
        placeModel(item, p);
        const head = headOf(p), body = bodyOf(p);
        item.head.replaceWith(head);
        item.body.replaceWith(body);
        Object.assign(item, {head, body});
      } else {
        const card = idleCard(p, item);
        if (item.root) item.root.replaceWith(card);
        item.root = card;
      }
      // only moved when the order changed: moving it would interrupt turning the 3D model
      if (hero.children[i] !== item.root) hero.insertBefore(item.root, hero.children[i] || null);
    });
  }

  // ---------- detail page: live box for this print ----------
  function renderPage(data) {
    const id = Number(pageLive.dataset.print);
    const p = (data.printers || []).find(x => x.print_id === id && isActive(x));
    pageLive.hidden = !p;
    if (PV.pageLayer) PV.pageLayer(p ? p.layer || 0 : null);
    if (!p) return;
    const head = el("div", "hhead"), pr = el("span", "printer");
    pr.append(icon("printer"), p.printer || "Printer");
    head.append(pr, PV.badge(PV.state(p), "flat"));
    const parts = [head, progress(p.percent)];
    const line = [`${p.percent ?? "–"}%`, `layer ${p.layer ?? "–"}/${p.total_layers ?? "–"}`, `${dur(p.remaining_min)} left`];
    const clock = PV.endClock(p.remaining_min);
    if (clock) line.push(`done at ${clock}`);
    parts.push(el("p", "lb num", line.join(" · ")));
    for (const part of [temps(p), infoRow(p), hmsList(p)]) if (part) parts.push(part);
    pageLive.replaceChildren(...parts);
  }

  let missed = 0;   // polls in a row without an answer from the listener
  async function poll() {
    try {
      const data = await PV.fetchLive();
      missed = data.available ? 0 : missed + 1;
      if (data.available) {
        activePrints = new Set((data.printers || []).filter(p => p.print_id && isActive(p)).map(p => p.print_id));
      }
      PV.sideStatus(data);
      if (data.available || missed > 3) {   // one missed answer must not take a running video off the page
        if (hero) renderHero(data);
        if (pageLive) renderPage(data);
      }
    } catch (e) { /* quiet: try again later */ }
    setTimeout(poll, document.hidden ? 30000 : (pageLive && !hero ? 10000 : 5000));
  }
  poll();
})();
