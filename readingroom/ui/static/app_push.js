// The person's side of an app's push request (readingroom/app_pushes.py): show whether the staged batch is exactly what
// the app asked to push, and confirm (the room signs) or cancel (the paths are unstaged).
(function () {
  const id = window.APP_PUSH.id;
  const $ = (s) => document.querySelector(s);
  let lastRemoved = null;
  async function call(method, url) {
    const r = await fetch(url, { method, headers: { "Accept": "application/json" } });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || r.statusText);
    return j;
  }
  function problems(v) {
    const out = [];
    if (v.also_staged && v.also_staged.length) out.push("Also staged in this book, not part of this request: " + v.also_staged.join(", ") + ". Push or unstage those first.");
    if (v.identity_changed) out.push("The room now acts as another identity than the one this was staged under.");
    if (v.content_changed) out.push("The app changed what is staged since it asked; this request can no longer be pushed. It can ask again.");
    if (v.app_problem) out.push(v.app_problem + ".");
    if (v.problem) out.push(v.problem);
    if (v.error) out.push("Last attempt: " + v.error);
    return out;
  }
  // THE GRAPH LINE ("N items, E edges, M items with none"): an app's push needs no second confirmation, but you see how
  // well linked it is. Edges that point at nothing are refused when you confirm (the line says which).
  function graphLine(v) {
    const c = v.coverage;
    if (!c || !(c.items || (c.waiting_targets && c.waiting_targets.length))) return "";
    return "Graph: " + c.line + (c.without_edges ? ". Apps push without a second confirmation; these items have no edge." : "");
  }
  async function refresh() {
    const v = await call("GET", `/api/app-pushes/${encodeURIComponent(id)}`);
    $("#ap-status").textContent = v.status;
    const g = graphLine(v);
    $("#ap-graph").hidden = !g;
    $("#ap-graph").textContent = g;
    $("#ap-graph").style.color = (v.coverage && ((v.coverage.waiting_targets || []).length || v.coverage.without_edges)) ? "var(--danger)" : "";
    const p = problems(v);
    $("#ap-problem").hidden = p.length === 0;
    $("#ap-problem").textContent = p.join(" ");
    const open = v.status === "pending";
    $("#ap-actions").hidden = !open;
    $("#ap-confirm").disabled = !(open && v.ready);
    if (v.status === "landed") $("#ap-result").textContent = "Pushed ✓ " + (v.commit_kuri || "");
    if (v.status === "cancelled") $("#ap-result").textContent = lastRemoved === null
      ? "Cancelled." : `Cancelled; ${lastRemoved} staged change(s) removed.`;
    if (v.status === "superseded") $("#ap-result").textContent = "The app changed what it staged after asking, or asked again; this request is withdrawn.";
    if (v.status === "withdrawn") $("#ap-result").textContent = "Withdrawn: " + (v.error || "the app can no longer push here") + ".";
    if (v.status === "expired") $("#ap-result").textContent = "This request waited too long and expired.";
  }
  $("#ap-confirm").addEventListener("click", async () => {
    $("#ap-confirm").disabled = true;
    $("#ap-result").textContent = "Signing and pushing…";
    try { await call("POST", `/api/app-pushes/${encodeURIComponent(id)}/confirm`); }
    catch (e) { $("#ap-result").textContent = e.message; }
    refresh().catch((e) => { $("#ap-result").textContent = e.message; });
  });
  $("#ap-cancel").addEventListener("click", async () => {
    try { lastRemoved = (await call("POST", `/api/app-pushes/${encodeURIComponent(id)}/cancel`)).removed; }
    catch (e) { $("#ap-result").textContent = e.message; }
    refresh().catch((e) => { $("#ap-result").textContent = e.message; });
  });
  document.querySelectorAll(".ap-show").forEach((btn) => btn.addEventListener("click", async () => {
    const i = btn.dataset.i;
    const row = document.querySelector(`.ap-content[data-i="${i}"]`);
    const pre = row.querySelector("pre");
    try {
      const c = await call("GET", `/api/app-pushes/${encodeURIComponent(id)}/changes/${encodeURIComponent(i)}`);
      pre.textContent = c.text !== null && c.text !== undefined ? c.text
        : `(${c.size} bytes that are not shown as text: a picture, a large file or binary data)`;
    } catch (e) { pre.textContent = e.message; }
    row.hidden = false;
  }));
  refresh().catch((e) => { $("#ap-result").textContent = e.message; });
})();
