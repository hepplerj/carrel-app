// Inbox table: Finder-style selection, a side panel that edits every selected row, rotation, import.
// Nothing is saved until import; each row's choices live here, keyed by its file path.
(() => {
  const table = document.querySelector(".inbox-table tbody");
  if (!table) return;
  const form = document.getElementById("inbox-fields");
  const inputs = [...form.elements].filter(el => el.name);
  const preview = document.getElementById("inbox-preview");
  const count = document.getElementById("inbox-count");
  const message = document.getElementById("inbox-message");
  const importOne = document.getElementById("import-one");
  const importEach = document.getElementById("import-each");
  const state = new Map();  // path -> {angle, fields}
  let anchor = null, focus = null;

  const rows = () => [...table.querySelectorAll("tr[data-path]")];
  const selected = () => rows().filter(tr => tr.classList.contains("selected"));
  for (const tr of rows()) {
    const fields = {};
    for (const el of inputs) fields[el.name] = tr.dataset[el.name] || "";
    state.set(tr.dataset.path, {angle: 0, fields});
  }

  function thumb(path, size) {
    return `/inbox/thumb?path=${encodeURIComponent(path)}${size ? `&size=${size}` : ""}`;
  }

  function show() {
    const sel = selected();
    for (const tr of rows()) {
      const s = state.get(tr.dataset.path);
      tr.querySelector(".inbox-thumb").style.transform = s.angle ? `rotate(${s.angle}deg)` : "";
      for (const td of tr.querySelectorAll("[data-cell]")) td.textContent = s.fields[td.dataset.cell];
      tr.classList.toggle("focused", tr === focus);
    }
    count.innerHTML = sel.length ? `<strong>${sel.length} selected</strong>` : "<strong>Nothing selected</strong>";
    for (const el of inputs) {
      if (document.activeElement === el) continue;
      const values = new Set(sel.map(tr => state.get(tr.dataset.path).fields[el.name]));
      el.value = values.size === 1 ? [...values][0] : "";
      el.placeholder = values.size > 1 ? "mixed" : "";
      el.disabled = !sel.length;
    }
    if (focus) {
      const src = thumb(focus.dataset.path, 1600);
      if (preview.getAttribute("src") !== src) preview.src = src;
      preview.style.transform = state.get(focus.dataset.path).angle ? `rotate(${state.get(focus.dataset.path).angle}deg)` : "";
    } else {
      preview.removeAttribute("src");
    }
    const ready = sel.length && sel.every(tr => !tr.dataset.blocked && ["archive", "collection"].every(
      f => state.get(tr.dataset.path).fields[f].trim()));
    importOne.disabled = importEach.disabled = !ready;
    importOne.textContent = sel.length > 1 ? `Import as one item (${sel.length} files)` : "Import as one item";
  }

  function select(tr, {shift, toggle}) {
    const all = rows();
    if (shift && anchor && all.includes(anchor)) {
      const [a, b] = [all.indexOf(anchor), all.indexOf(tr)].sort((x, y) => x - y);
      if (!toggle) for (const r of all) r.classList.remove("selected");
      for (const r of all.slice(a, b + 1)) r.classList.add("selected");
    } else if (toggle) {
      tr.classList.toggle("selected");
      anchor = tr;
    } else {
      for (const r of all) r.classList.remove("selected");
      tr.classList.add("selected");
      anchor = tr;
    }
    focus = tr;
    show();
  }

  table.addEventListener("click", e => {
    const tr = e.target.closest("tr[data-path]");
    if (!tr) return;
    e.preventDefault();
    select(tr, {shift: e.shiftKey, toggle: e.metaKey || e.ctrlKey});
  });
  table.addEventListener("mousedown", e => { if (e.shiftKey) e.preventDefault(); });  // no text selection

  document.addEventListener("keydown", e => {
    if (e.target.closest?.("input, textarea, select, summary, a")) return;
    const all = rows();
    if ((e.metaKey || e.ctrlKey) && e.key === "a") {
      e.preventDefault();
      for (const r of all) r.classList.add("selected");
      focus = focus || all[0];
      show();
    } else if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(e.key) && all.length) {
      e.preventDefault();
      const step = e.key === "ArrowUp" || e.key === "ArrowLeft" ? -1 : 1;
      const next = all[Math.min(Math.max(all.indexOf(focus) + step, 0), all.length - 1)] || all[0];
      select(next, {shift: e.shiftKey, toggle: false});
      next.scrollIntoView({block: "nearest"});
    }
  });

  form.addEventListener("input", e => {
    if (!e.target.name) return;
    for (const tr of selected()) state.get(tr.dataset.path).fields[e.target.name] = e.target.value;
    e.target.placeholder = "";
    show();
  });
  form.addEventListener("submit", e => e.preventDefault());

  function rotate(by) {
    for (const tr of selected()) {
      const s = state.get(tr.dataset.path);
      s.angle = ((s.angle + by) % 360 + 360) % 360;
    }
    show();
  }
  document.getElementById("rotate-left").addEventListener("click", () => rotate(-90));
  document.getElementById("rotate-right").addEventListener("click", () => rotate(90));

  async function doImport(oneItem) {
    const sel = selected();
    importOne.disabled = importEach.disabled = true;
    message.textContent = "Importing…";
    const body = {one_item: oneItem, rows: sel.map(tr => ({path: tr.dataset.path, ...state.get(tr.dataset.path)}))};
    try {
      const resp = await fetch("/inbox/import", {method: "POST", headers: {"Content-Type": "application/json"},
                                                 body: JSON.stringify(body)});
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || "Import failed");
      const next = rows()[rows().indexOf(sel[sel.length - 1]) + 1];
      for (const tr of sel) { state.delete(tr.dataset.path); tr.remove(); }
      message.innerHTML = `Imported ${data.items.length} item${data.items.length === 1 ? "" : "s"}: ` +
        data.items.map(i => `<a href="${i.url}">#${i.id}</a>`).join(", ");
      focus = anchor = null;
      if (next) select(next, {shift: false, toggle: false}); else show();
    } catch (err) {
      message.textContent = err.message;
      show();
    }
  }
  importOne.addEventListener("click", () => doImport(true));
  importEach.addEventListener("click", () => doImport(false));

  if (rows().length) select(rows()[0], {shift: false, toggle: false});
})();
