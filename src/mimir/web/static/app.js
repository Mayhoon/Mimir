// Small behaviours HTMX doesn't cover: shortcuts, row selection, preview.

function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.classList.add("show");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("show"), 1600);
}

function typing() {
  const a = document.activeElement;
  return a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA" || a.tagName === "SELECT" || a.isContentEditable);
}

document.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
    const form = document.activeElement && document.activeElement.closest("form");
    if (form) { e.preventDefault(); form.requestSubmit(); }
    return;
  }
  if (e.key === "Escape" && !document.querySelector("dialog[open]")) {
    if (typing()) { document.activeElement.blur(); return; }
    document.getElementById("close-detail")?.click();
    return;
  }
  if (typing() || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "/") { const q = document.getElementById("q"); if (q) { e.preventDefault(); q.focus(); q.select(); } }
  if (e.key === "c") { document.getElementById("new-entry")?.click(); }
  if (e.key === "e") { document.getElementById("edit-entry")?.click(); }
  if (e.key === "j" || e.key === "k") {
    const rows = [...document.querySelectorAll(".row")];
    if (!rows.length) return;
    let i = rows.findIndex((r) => r.classList.contains("sel"));
    i = e.key === "j" ? Math.min(rows.length - 1, i + 1) : Math.max(0, i - 1);
    rows[i].click(); rows[i].scrollIntoView({ block: "nearest" });
  }
});

// Highlight the row whose entry is open.
document.addEventListener("click", (e) => {
  const row = e.target.closest(".row");
  if (!row) return;
  document.querySelectorAll(".row.sel").forEach((r) => r.classList.remove("sel"));
  row.classList.add("sel");
});
document.addEventListener("htmx:afterSwap", (e) => {
  const head = document.querySelector("#detail [data-entry]");
  if (!head) return;
  const id = head.dataset.entry;
  document.querySelectorAll(".row").forEach((r) => r.classList.toggle("sel", r.dataset.id === id));
});

// Editor: Write / Preview.
document.addEventListener("click", async (e) => {
  const tab = e.target.closest(".tabs-edit button");
  if (!tab) return;
  const form = tab.closest("form");
  form.querySelectorAll(".tabs-edit button").forEach((b) => b.classList.toggle("on", b === tab));
  const body = form.querySelector("#ed-body"), prev = form.querySelector("#ed-preview");
  const show = tab.dataset.tab === "preview";
  body.hidden = show; prev.hidden = !show;
  if (show) {
    const r = await fetch("/preview", { method: "POST", headers: { "Content-Type": "text/plain" }, body: body.value });
    prev.innerHTML = r.ok ? await r.text() : "<p>Preview failed.</p>";
  }
});

// The Krea page replaces its lists every few seconds. Prompts opened to be read
// stay open, and while text in there is marked, to copy it, nothing is replaced.
window.kreaOpen = window.kreaOpen || new Set();
document.addEventListener("toggle", (e) => {
  const id = e.target.dataset && e.target.dataset.keep;
  if (id) e.target.open ? window.kreaOpen.add(id) : window.kreaOpen.delete(id);
}, true);
document.addEventListener("htmx:beforeSwap", (e) => {
  const mark = window.getSelection();
  if (e.target.id === "krea-live" && !mark.isCollapsed && e.target.contains(mark.anchorNode)) e.detail.shouldSwap = false;
});
document.addEventListener("htmx:afterSwap", (e) => {
  if (e.target.id !== "krea-live") return;
  e.target.querySelectorAll("details[data-keep]").forEach((d) => { d.open = window.kreaOpen.has(d.dataset.keep); });
});
