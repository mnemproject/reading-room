// The Services panel (readingroom/services.py): list, look-before-install, update, switch back, uninstall.
(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const msg = (t) => { $("#sv-msg").textContent = t || ""; };

  async function call(method, url, form) {
    const r = await fetch(url, { method, body: form || undefined, headers: { "Accept": "application/json" } });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { const e = new Error(j.error || r.statusText); e.status = r.status; e.body = j; throw e; }
    return j;
  }

  function cell(tr, text, cls) {
    const td = document.createElement("td");
    if (cls) td.className = cls;
    td.textContent = text;
    tr.appendChild(td);
    return td;
  }

  function button(td, label, fn) {
    const b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.addEventListener("click", async () => {
      b.disabled = true;
      try { msg(await fn() || ""); await load(); } catch (e) { msg(e.message); } finally { b.disabled = false; }
    });
    td.appendChild(b);
  }

  // ---- your archive's services (arann, A6) --------------------------------------------------------------
  let arTimer = null;

  function arRow(box, v) {
    const card = document.createElement("div");
    card.className = "ar-card";
    const h = document.createElement("h3");
    h.className = "mono";
    h.textContent = v.archive;
    card.appendChild(h);
    if (!v.available) {
      const p = document.createElement("p");
      p.className = "note warn";
      p.textContent = v.note || "arann does not answer for this archive";
      card.appendChild(p);
    } else {
      const st = v.status;
      const t = document.createElement("table");
      t.className = "sv-table";
      t.innerHTML = "<thead><tr><th>Service</th><th>State</th><th>Port</th></tr></thead>";
      const tb = document.createElement("tbody");
      for (const s of st.services) {
        const tr = document.createElement("tr");
        cell(tr, s.name, "mono");
        cell(tr, s.state, s.state === "up" ? "ok" : "warn");
        cell(tr, (s.ports || []).join(", "), "mono");
        tb.appendChild(tr);
      }
      t.appendChild(tb);
      card.appendChild(t);
      const bar = document.createElement("p");
      const running = v.job && v.job.finished_at === null;
      for (const action of ["up", "down"]) {
        const b = document.createElement("button");
        b.type = "button";
        b.textContent = action === "up" ? "Start (arann up)" : "Stop (arann down)";
        b.disabled = running || (action === "up" && st.up);
        if (action === "down") b.className = "secondary";
        b.addEventListener("click", async () => {
          if (action === "down" && !confirm("Stop every service of " + v.archive + "? The room cannot read or push to it until it is started again.")) return;
          b.disabled = true;
          try {
            await call("POST", "/api/archives/" + encodeURIComponent(v.archive) + "/arann/" + action);
            $("#ar-msg").textContent = "arann " + action + " " + v.archive + " started…";
          } catch (e) { $("#ar-msg").textContent = e.message; }
          loadArann();
        });
        bar.appendChild(b);
        bar.appendChild(document.createTextNode(" "));
      }
      card.appendChild(bar);
    }
    if (v.job) {
      const j = document.createElement("p");
      j.className = "note";
      j.textContent = "arann " + v.job.action + ": " + (v.job.finished_at === null ? "running…"
        : (v.job.code === 0 ? "done" : "stopped (" + (v.job.code === null ? "no exit" : "exit " + v.job.code) + ")"));
      card.appendChild(j);
      if (v.job.output && v.job.finished_at !== null) {
        const pre = document.createElement("pre");
        pre.className = "mono";
        pre.textContent = v.job.output;
        card.appendChild(pre);
      }
    }
    box.appendChild(card);
    return v.job && v.job.finished_at === null;
  }

  async function loadArann() {
    clearTimeout(arTimer);
    let list;
    try { list = await call("GET", "/api/arann"); } catch (e) { return; }
    $("#ar-section").hidden = list.archives.length === 0;
    const box = $("#ar-list");
    let busy = false;
    const views = [];
    for (const a of list.archives) {
      try { views.push(await call("GET", "/api/archives/" + encodeURIComponent(a) + "/arann")); }
      catch (e) { views.push({ archive: a, available: false, note: e.message }); }
    }
    box.textContent = "";
    for (const v of views) busy = arRow(box, v) || busy;
    // while a job runs, follow it; otherwise refresh the picture now and then
    arTimer = setTimeout(loadArann, busy ? 2000 : 15000);
  }

  async function load() {
    const { services } = await call("GET", "/api/services");
    const tbody = $("#sv-list tbody");
    tbody.textContent = "";
    $("#sv-empty").hidden = services.length > 0;
    $("#sv-list").hidden = services.length === 0;
    for (const s of services) {
      const tr = document.createElement("tr");
      cell(tr, s.title);
      const a = document.createElement("a");
      a.href = s.url; a.textContent = s.host; a.rel = "noopener"; a.target = "_blank";
      cell(tr, "", "mono").appendChild(a);
      cell(tr, `${s.source.archive} / ${s.source.book}${s.source.folder}${s.source.ref ? " @ " + s.source.ref : ""}`, "mono");
      const prog = s.program ? ` · program: ${s.program.state}` : "";
      cell(tr, (s.state === "conflict" ? "conflict: an archive now has this name; close this app's tabs and rename it" : s.state) + prog);
      const act = cell(tr, "");
      button(act, "Check for update", async () => {
        const c = await call("GET", `/api/services/${s.id}/check`);
        if (!c.update) return `${s.title} is up to date.`;
        if (!confirm(`A newer version of ${s.title} is in the book. Update it?`)) return "";
        const f = new FormData(); f.set("version", c.available);      // exactly the version just checked
        try {
          await call("POST", `/api/services/${s.id}/update`, f);
        } catch (e) {
          if (e.status !== 428) throw e;                          // only "needs your yes" is asked again
          if (!confirm(`The new version of ${s.title} RUNS A PROGRAM on your computer, as you. Update it?`)) return "";
          f.set("consent", "yes");
          await call("POST", `/api/services/${s.id}/update`, f);
        }
        return `${s.title} updated; the previous version is kept.`;
      });
      if (s.kind === "command") {
        button(act, "Restart", async () => {
          await call("POST", `/api/services/${s.id}/start`);
          return `${s.title} restarted.`;
        });
        button(act, "Stop", async () => {
          await call("POST", `/api/services/${s.id}/stop`);
          return `${s.title} stopped; the next visit starts it again.`;
        });
      }
      if (s.previous) button(act, "Switch back", async () => {
        await call("POST", `/api/services/${s.id}/rollback`);
        return `${s.title} switched back.`;
      });
      button(act, "Rename", async () => {
        const name = prompt("New address (the part before .local)", s.name);
        if (!name || name === s.name) return "";
        const f = new FormData(); f.set("name", name);
        await call("POST", `/api/services/${s.id}/rename`, f);
        return `${s.title} is now at ${name}.local.`;
      });
      button(act, "Uninstall", async () => {
        if (!confirm(`Uninstall ${s.title}? Its files on this computer are removed; the book is not touched.`)) return "";
        await call("DELETE", `/api/services/${s.id}`);
        return `${s.title} uninstalled.`;
      });
      tbody.appendChild(tr);
    }
  }

  let pending = null, pendingVersion = null, pendingRuns = false;
  $("#sv-new").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    msg("Reading the book…");
    $("#sv-sheet").hidden = true;
    try {
      const form = new FormData(ev.target);
      const p = await call("POST", "/api/services/preview", form);
      pending = form;
      pendingVersion = p.version;
      $("#sv-sheet-title").textContent = p.manifest.title;
      $("#sv-sheet-what").textContent =
        `A ${p.manifest.kind} app from ${p.source.archive} / ${p.source.book}${p.source.folder}, version ${p.version.slice(0, 12)}…` +
        (p.installed ? ` (installed now: ${p.installed.version.slice(0, 12)}…)` : "");
      $("#sv-sheet-name").value = p.name;
      const notes = [];
      pendingRuns = p.runs_program;
      if (p.runs_program) {
        notes.push(p.adopted
          ? "This app RUNS A PROGRAM on your computer, as you. The archive's custodian adopted this version."
          : "This app runs a program, and this version is not adopted by the archive's custodian, so it cannot be installed" +
            (p.adopted_problem ? ` (${p.adopted_problem}).` : "."));
      }
      if (!p.name_free) notes.push(p.name_problem || "");
      if (p.name_used_before) notes.push("Another app used this address before; what it stored in your browser is cleared on the first visit.");
      $("#sv-sheet-problem").hidden = notes.length === 0;
      $("#sv-sheet-problem").textContent = notes.join(" ");
      $("#sv-sheet").hidden = false;
      msg("");
    } catch (e) { msg(e.message); }
  });

  $("#sv-sheet-install").addEventListener("click", async () => {
    if (!pending) return;
    const form = new FormData();
    for (const [k, v] of pending.entries()) form.set(k, v);
    form.set("name", $("#sv-sheet-name").value.trim());
    form.set("version", pendingVersion);                           // install exactly what was shown
    if (pendingRuns) {
      if (!confirm("This app will run a program on your computer as you. Install it?")) return;
      form.set("consent", "yes");
    }
    msg("Installing…");
    try {
      const rec = await call("POST", "/api/services/install", form);
      $("#sv-sheet").hidden = true;
      msg(`Installed at https://${rec.name}.local/`);
      await load();
    } catch (e) { msg(e.message); }
  });

  load().catch((e) => msg(e.message));
  loadArann();
})();
