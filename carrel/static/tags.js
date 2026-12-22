// Fuzzy suggestions for the tag inputs. Event delegation, so htmx swaps of #tags need no re-wiring.
// The same suggestions serve the creator and recipient chips (several names, kept as "A; B").
(() => {
  const INPUTS = ".tag-add input[name=name], .tag-add input.chip-add";
  // Every entity name by kind, asked for once, when a tag or name box is first used on a page with tags.
  // (They used to ride in the page: about 780 KB of every item page and of every tag click's answer.)
  let byKind = {}, loading = null, chipNames = null;
  const load = () => loading ??= !document.querySelector("[data-kind]") ? Promise.resolve()
    : fetch("/entities/names").then(r => r.json()).then(names => { byKind = names; }).catch(() => {});
  const namesFor = inp => {
    if (!inp.classList.contains("chip-add")) {  // the names of its kind that this item doesn't have yet
      const kind = inp.closest("[data-kind]").dataset.kind;
      const has = new Set([...document.querySelectorAll(`[data-kind=${kind}] .tag a`)].map(a => a.textContent));
      return (byKind[kind] || []).filter(n => !has.has(n));
    }
    // People and organizations, plus earlier senders and recipients.
    chipNames ??= [...new Set([
      ...JSON.parse(document.getElementById("past-names")?.textContent || "[]"),
      ...(byKind.person || []), ...(byKind.organization || [])])];
    return chipNames;
  };
  function addChip(inp) {
    const name = inp.value.replace(/;/g, " ").trim(), box = inp.closest(".name-chips"), hidden = box.querySelector("input[type=hidden]");
    inp.value = "";
    if (!name || hidden.value.split(";").map(n => n.trim()).includes(name)) return;
    const chip = document.createElement("span");
    chip.className = "tag";
    chip.innerHTML = '<span></span><button type="button" title="Remove">×</button>';
    chip.firstChild.textContent = name;
    chip.lastChild.setAttribute("aria-label", `Remove ${name}`);
    inp.parentElement.before(chip);
    syncChips(box);
  }
  function syncChips(box) {
    const hidden = box.querySelector("input[type=hidden]");
    hidden.value = [...box.querySelectorAll(".tag > span")].map(s => s.textContent).join("; ");
    hidden.dispatchEvent(new Event("input", {bubbles: true}));  // the unsaved-changes guard
  }
  document.addEventListener("click", e => {
    const button = e.target.closest(".name-chips .tag button");
    if (!button) return;
    const box = button.closest(".name-chips");
    button.parentElement.remove();
    syncChips(box);
    box.querySelector(".chip-add").focus();
  });
  // Typed but not added when the form is saved: add it.
  document.addEventListener("submit", e => e.target.querySelectorAll(".chip-add").forEach(i => i.value.trim() && addChip(i)), true);
  let list = null, active = -1, input = null, lastKind = null;
  const close = () => { list?.remove(); list = null; active = -1; };
  function score(name, q) {  // subsequence match; prefix and word-start hits score higher, then shorter wins
    const n = name.toLowerCase();
    let at = 0, s = n.startsWith(q) ? 20 : 0, prev = -2;
    for (const ch of q) {
      const j = n.indexOf(ch, at);
      if (j < 0) return -1;
      s += (j === 0 ? 10 : /\W/.test(n[j - 1]) ? 5 : 0) + (j === prev + 1 ? 2 : 0);
      prev = j; at = j + 1;
    }
    return s - n.length / 100;
  }
  function render(inp) {
    close();
    input = inp;
    const q = inp.value.trim().toLowerCase();
    if (!q) return;
    const taken = inp.classList.contains("chip-add") ? new Set(inp.closest(".name-chips").querySelector("input[type=hidden]").value.split(";").map(n => n.trim())) : new Set();
    const hits = namesFor(inp).filter(n => !taken.has(n)).map(n => [score(n, q), n]).filter(h => h[0] >= 0)
      .sort((a, b) => b[0] - a[0]).slice(0, 8);
    if (!hits.length) return;
    list = document.createElement("ul");
    list.className = "suggest";
    list.setAttribute("role", "listbox");
    hits.forEach(([, name]) => {
      const li = document.createElement("li");
      li.textContent = name;
      li.onmousedown = e => { e.preventDefault(); inp.value = name; pick(inp); };
      list.append(li);
    });
    inp.parentElement.append(list);
  }
  function pick(inp) {
    close();
    if (inp.classList.contains("chip-add")) addChip(inp);
    else inp.form.requestSubmit();
  }
  function move(step) {
    const items = [...list.children];
    items[active]?.classList.remove("active");
    active = (active + step + items.length + 2) % (items.length + 1) - 1;  // -1 = nothing highlighted
    items[active]?.classList.add("active");
  }
  document.addEventListener("focusin", e => { if (e.target.matches(INPUTS)) load(); });
  document.addEventListener("input", e => { if (e.target.matches(INPUTS)) load().then(() => render(e.target)); });
  document.addEventListener("keydown", e => {
    const inp = e.target;
    if (!inp.matches(INPUTS)) return;
    const chips = inp.classList.contains("chip-add");
    if (e.key === "Escape") close();
    else if (list && (e.key === "ArrowDown" || e.key === "ArrowUp")) { e.preventDefault(); move(e.key === "ArrowDown" ? 1 : -1); }
    else if (e.key === "Enter" || (chips && e.key === ";")) {
      if (list && active >= 0) inp.value = list.children[active].textContent;
      if (chips) { e.preventDefault(); pick(inp); }  // a chip, not a save of the whole form
    } else if (chips && e.key === "Backspace" && !inp.value) {  // backspace in an empty box takes the last name off
      const last = inp.parentElement.previousElementSibling;
      if (last?.classList.contains("tag")) { last.remove(); syncChips(inp.closest(".name-chips")); }
    }
  });
  document.addEventListener("focusout", e => { if (e.target === input) close(); });
  document.addEventListener("htmx:beforeRequest", e => { lastKind = e.detail.elt.matches(".tag-add") ? e.detail.elt.closest("[data-kind]").dataset.kind : null; });
  // Replacing #tags removes the element the browser anchors scrolling to, so it re-anchors and the
  // page jumps; keep the reader exactly where they were.
  let keepY = null;
  document.addEventListener("htmx:beforeSwap", e => { if (e.detail.target.id === "tags") keepY = window.scrollY; });
  document.addEventListener("htmx:afterSwap", () => { if (keepY !== null) window.scrollTo(0, keepY); });
  document.addEventListener("htmx:afterSettle", () => {
    if (keepY !== null) { window.scrollTo(0, keepY); keepY = null; }
    close();
    if (lastKind) document.querySelector(`[data-kind="${lastKind}"] input[name=name]`)?.focus({ preventScroll: true });
    lastKind = null;
  });
})();
