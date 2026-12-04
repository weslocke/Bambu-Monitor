/* Bambu Monitor — selecting videos on the Timelapses page. */
(function () {
  "use strict";
  const form = document.getElementById("videos");
  if (!form) return;
  const boxes = [...form.querySelectorAll('input[name="file"]')], picked = document.getElementById("picked");
  const size = n => n < 1048576 ? Math.ceil(n / 1024) + " KB" : n < 1073741824 ? Math.round(n / 1048576) + " MB" : (n / 1073741824).toFixed(1) + " GB";
  function show() {
    const on = boxes.filter(b => b.checked);
    picked.textContent = on.length ? `(${on.length} · ${size(on.reduce((s, b) => s + Number(b.dataset.size), 0))})` : "";
    boxes.forEach(b => b.closest("li").classList.toggle("on", b.checked));
  }
  form.addEventListener("change", show);
  form.querySelectorAll("[data-select]").forEach(button => button.addEventListener("click", () => {
    const what = button.dataset.select;
    boxes.forEach(b => {
      if (what === "all" || what === "none") b.checked = what === "all";
      else if (b.dataset.is.split(" ").includes(what)) b.checked = true;
    });
    show();
  }));
  show();   // the browser may restore earlier choices
})();
