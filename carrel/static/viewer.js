// Item page viewer: client-side page switching, keyboard arrows, zoom (Panzoom) and regions.
(() => {
  const root = document.getElementById("viewer");
  const img = root?.querySelector("#page-img");
  if (!img) return;
  const pos = root.querySelector("#pos"), full = root.querySelector("#full");
  const thumbs = [...root.querySelectorAll(".strip a")];
  const pz = Panzoom(img, { maxScale: 10, minScale: 1 });
  img.addEventListener("wheel", pz.zoomWithWheel);
  img.addEventListener("dblclick", () => (pz.getScale() > 1 ? pz.reset() : pz.zoomIn({ step: 1 })));
  img.addEventListener("dragstart", e => e.preventDefault());
  root.querySelector("#zoom-in").onclick = () => pz.zoomIn();
  root.querySelector("#zoom-out").onclick = () => pz.zoomOut();
  root.querySelector("#zoom-reset").onclick = () => pz.reset();

  let index = Math.max(thumbs.findIndex(a => a.classList.contains("current")), 0);
  function show(i) {
    if (i < 0 || i >= thumbs.length) return;
    index = i;
    const a = thumbs[i];
    img.src = full.href = a.dataset.full;
    img.alt = "Page " + (i + 1);
    pos.textContent = "Page " + (i + 1) + " of " + thumbs.length;
    const split = root.querySelector('#split-page input[name="page_id"]');
    if (split) split.value = a.dataset.pageId;
    const skip = root.querySelector("#skip-page");
    if (skip) {
      const skipped = a.dataset.skip === "1";
      skip.action = skip.dataset.action.replace(/\/0\/skip$/, "/" + a.dataset.pageId + "/skip");
      skip.querySelector('input[name="skip"]').value = skipped ? "0" : "1";
      skip.querySelector("button").textContent = skipped ? "Include this page" : "Skip this page";
      skip.querySelector(".skip-note").hidden = !skipped;
    }
    thumbs.forEach((t, j) => t.classList.toggle("current", j === i));
    a.scrollIntoView({ block: "nearest", inline: "nearest" });
    pz.reset({ animate: false });
    regionMode(false);
    const url = new URL(location.href);
    url.searchParams.set("page", i + 1);
    history.replaceState(null, "", url);
  }
  thumbs.forEach((a, i) => a.addEventListener("click", e => { e.preventDefault(); show(i); }));
  root.querySelector("#prev").onclick = () => show(index - 1);
  root.querySelector("#next").onclick = () => show(index + 1);
  addEventListener("keydown", e => {
    if (e.altKey || e.ctrlKey || e.metaKey || e.target.closest("input, textarea, select, [contenteditable]")) return;
    if (e.key === "ArrowLeft") show(index - 1);
    else if (e.key === "ArrowRight") show(index + 1);
    else if (e.key === "Escape") regionMode(false);
  });

  // Regions: in "Select region" mode the whole page is shown and dragging draws a rectangle
  // (in page pixels) to cut an article out, or to adjust a piece of one. Outside it, articles
  // already cut from a whole page show as outlines linking to them.
  const frame = root.querySelector(".frame"), layer = root.querySelector("#regions");
  const bar = root.querySelector("#region-bar"), selectBtn = root.querySelector("#select-region");
  let selecting = false, draft = null, start = null;
  const page = () => JSON.parse(thumbs[index].dataset.regions);
  function origin() {  // the image's content box on screen (object-fit: contain, then Panzoom)
    const b = img.getBoundingClientRect(), nw = img.naturalWidth, nh = img.naturalHeight;
    const k = Math.min(b.width / nw, b.height / nh);
    return { k, x: b.left + (b.width - nw * k) / 2, y: b.top + (b.height - nh * k) / 2 };
  }
  function draw() {
    layer.replaceChildren();
    const p = page();
    if (!img.naturalWidth || !(selecting || p.outlines)) return;
    const o = origin(), f = frame.getBoundingClientRect();
    const box = (r, cls, href) => {
      const el = document.createElement(href ? "a" : "div");
      if (href) el.href = href;
      el.className = "region " + cls;
      Object.assign(el.style, {
        left: o.x - f.left - frame.clientLeft + r.x * o.k + "px", top: o.y - f.top - frame.clientTop + r.y * o.k + "px",
        width: r.w * o.k + "px", height: r.h * o.k + "px" });
      layer.append(el);
      return el;
    };
    p.regions.forEach(r => (box(r, "", r.href).title = r.title));
    if (draft) box(draft, "draft");
  }
  function sync() {
    const ok = draft && draft.w >= 10 && draft.h >= 10;
    for (const k of "xywh") bar.elements[k].value = ok ? Math.round(draft[k]) : "";
    bar.querySelectorAll("[data-needs-region]").forEach(b => (b.disabled = !ok));
  }
  function regionMode(on) {
    if (!bar || on === selecting) return;
    const p = page();
    selecting = on;
    root.classList.toggle("selecting", on);
    bar.hidden = !on;
    bar.querySelectorAll("[data-for]").forEach(el => (el.hidden = el.dataset.for !== p.kind));
    draft = on && p.crop ? { ...p.crop } : null;
    img.src = on ? p.whole : thumbs[index].dataset.full;
    pz.reset({ animate: false });
    sync();
    draw();
  }
  function point(e) {
    const o = origin(), clamp = (v, max) => Math.min(Math.max(v, 0), max);
    return [clamp((e.clientX - o.x) / o.k, img.naturalWidth), clamp((e.clientY - o.y) / o.k, img.naturalHeight)];
  }
  if (bar) {
    const showButton = () => (selectBtn.hidden = page().kind === "none");
    showButton();
    thumbs.forEach(a => a.addEventListener("click", showButton));
    selectBtn.onclick = () => regionMode(!selecting);
    root.querySelector("#region-cancel").onclick = () => regionMode(false);
    img.addEventListener("load", draw);
    img.addEventListener("panzoomchange", draw);
    addEventListener("resize", draw);
    layer.addEventListener("wheel", e => selecting && pz.zoomWithWheel(e));
    layer.addEventListener("pointerdown", e => {
      if (!selecting) return;
      layer.setPointerCapture(e.pointerId);
      start = point(e);
    });
    layer.addEventListener("pointermove", e => {
      if (!start) return;
      const [x, y] = point(e);
      draft = { x: Math.min(x, start[0]), y: Math.min(y, start[1]), w: Math.abs(x - start[0]), h: Math.abs(y - start[1]) };
      draw();
    });
    layer.addEventListener("pointerup", () => { start = null; sync(); });
    bar.addEventListener("submit", e => {
      const b = e.submitter, p = page();
      if (b.dataset.url === "remove" && !confirm(p.last
          ? "Remove this region? It is the article's only region, so the article is deleted too."
          : "Remove this region?")) return e.preventDefault();
      bar.action = p.urls[b.dataset.url];
      if (bar.elements.article) bar.elements.article.disabled = !("add" in b.dataset);
    });
  }
})();
