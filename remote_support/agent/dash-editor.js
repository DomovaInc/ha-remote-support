"use strict";
// Family dashboards editor, shared by the Remote Support panel (owner) and the support portal (staff).
// The same file is copied to both; tests check that the copies match.
//   DashEditor.mount(element, {get, save, preview, publish})   each returns a Promise of the JSON reply
(function () {
  const KINDS = {light: "Light or switch", climate: "Thermostat", temperature: "Temperature", humidity: "Humidity",
    air: "Air quality", climate_extra: "Thermostat setting", blind: "Blind", garage: "Garage door", lock: "Lock",
    door: "Door or window", water: "Water leak", motion: "Motion", camera: "Camera", media: "TV or speaker",
    appliance: "Appliance"};
  const LANGS = {en: "English", fr: "Français"};
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const STYLE = `
.de{font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.de .bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.de .bar .grow{flex:1}
.de button{font:inherit;border:1px solid var(--de-line,#d0d7de);background:var(--de-card,#fff);color:inherit;border-radius:8px;padding:6px 12px;cursor:pointer}
.de button.primary{background:#0b72c4;border-color:#0b72c4;color:#fff}
.de button.small{padding:2px 8px;font-size:12px}
.de input,.de select{font:inherit;border:1px solid var(--de-line,#d0d7de);border-radius:6px;padding:4px 6px;background:var(--de-card,#fff);color:inherit;min-width:0}
.de .card{border:1px solid var(--de-line,#d0d7de);border-radius:12px;padding:12px;margin-bottom:12px;background:var(--de-card,#fff)}
.de .floorhead{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.de .floorhead strong{font-size:16px}
.de table{width:100%;border-collapse:collapse}
.de td,.de th{padding:3px 4px;text-align:left;vertical-align:middle}
.de th{font-size:12px;color:var(--de-muted,#5f6670);font-weight:600}
.de td input{width:100%}
.de .eid{font-size:11px;color:var(--de-muted,#5f6670);word-break:break-all}
.de .note{font-size:12px;color:var(--de-muted,#5f6670)}
.de .msg{padding:8px 10px;border-radius:8px;margin-bottom:10px}
.de .msg.ok{background:#e6f4ea;color:#1e6b34}.de .msg.bad{background:#fdecea;color:#a3271d}
.de .pages{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px}
.de .pages div{border:1px solid var(--de-line,#d0d7de);border-radius:8px;padding:8px}
.de .langs{display:flex;gap:16px;flex-wrap:wrap}
.de .langs label{display:flex;gap:6px;align-items:center}
.de .apps{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 10px}
.de .apps button{display:flex;flex-direction:column;align-items:flex-start;text-align:left;min-width:150px}
.de .apps button small{font-size:11px;color:var(--de-muted,#5f6670)}
.de .apps button.made{border-color:#0b72c4}
.de .tag{font-size:11px;border-radius:6px;padding:1px 6px;background:#e7f0fb;color:#0b5394;margin-left:4px}
@media (prefers-color-scheme:dark){.de{--de-card:#1b1f24;--de-line:#2c323a;--de-muted:#9aa3ad}.de .msg.ok{background:#173a22;color:#9fe0b0}.de .msg.bad{background:#3d1714;color:#f5a8a0}}`;

  function mount(el, api) {
    if (!document.getElementById("de-css")) {
      const st = document.createElement("style"); st.id = "de-css"; st.textContent = STYLE; document.head.appendChild(st);
    }
    const S = {data: null, spec: null, msg: null, preview: null, adding: "", busy: false, dirty: false};
    const inv = () => Object.fromEntries((S.data?.inventory?.entities || []).map((e) => [e.entity_id, e]));
    const used = () => new Set([...S.spec.floors.flatMap((f) => f.items), ...(S.spec.house || [])].map((i) => i.entity));
    const say = (text, ok = true) => { S.msg = {text, ok}; draw(); };
    const changed = () => { S.dirty = true; S.preview = null; };

    async function load() {
      try {
        S.data = await api.get();
        S.spec = JSON.parse(JSON.stringify(S.data.spec || S.data.suggestion));
        S.dirty = !S.data.spec;
        draw();
      } catch (e) { el.innerHTML = `<div class="de"><div class="msg bad">${esc(e.message)}</div></div>`; }
    }
    async function run(fn, done, failed) {
      if (S.busy) return;
      S.busy = true; draw();
      try { const r = await fn(); S.busy = false; done(r); }
      catch (e) { S.busy = false; if (!(failed && failed(e))) say(e.message, false); }
    }
    const published = (r) => { S.data.published = r.published; S.data.spec = S.spec; S.dirty = false; say(`Published: ${r.paths.map((p) => "/" + p).join(", ")}. Open them from the Home Assistant sidebar.`); };
    // Dashboards Remote Support did not make: the owner's page (opts.takeOver) may replace them, support never.
    const taken = (e) => {
      if (!api.takeOver || !/already exists? and Remote Support did not create/.test(e.message)) return false;
      S.msg = {text: e.message, ok: false, takeover: true, many: /dashboards at/.test(e.message)}; draw(); return true;
    };

    // Integrations: each one added becomes a page of its own (WLED has a card made for it).
    function appsCard() {
      const sp = S.spec, all = S.data.inventory.integrations || [], defs = S.data.app_defaults || {};
      const byId = Object.fromEntries(all.map((a) => [a.domain, a]));
      const added = sp.integrations || [], have = new Set(added.map((a) => a.domain));
      const chip = (a) => `<button class="${defs[a.domain]?.made_for ? "made" : ""}" data-a="aadd" data-e="${esc(a.domain)}" ${S.busy ? "disabled" : ""}>
          <span>${esc(a.name)}${defs[a.domain]?.made_for ? '<span class="tag">own card</span>' : ""}</span>
          <small>${a.devices.length} device${a.devices.length === 1 ? "" : "s"}</small></button>`;
      const group = (title, list) => list.length ? `<p class="note" style="margin:8px 0 0">${title}</p><div class="apps">${list.map(chip).join("")}</div>` : "";
      const spare = all.filter((a) => !have.has(a.domain));
      return `<div class="card"><div class="floorhead"><strong>Integrations</strong>
          <span class="note">Add one to give it its own page and a button on Home, with a box per device.</span></div>
        ${added.length ? `<table><thead><tr><th>Page</th><th>English</th><th>Français</th><th></th><th></th></tr></thead><tbody>
          ${added.map((a, ai) => `<tr><td>${esc(byId[a.domain]?.name || a.domain)}${defs[a.domain]?.made_for ? '<span class="tag">own card</span>' : ""}
              <div class="eid">${byId[a.domain] ? esc(byId[a.domain].devices.map((d) => d.name).join(", ")) : "not in Home Assistant any more"}</div></td>
            <td><input data-app="${ai}" data-k="en" value="${esc(a.en || "")}" maxlength="40"></td>
            <td><input data-app="${ai}" data-k="fr" value="${esc(a.fr || "")}" maxlength="40"></td>
            <td style="white-space:nowrap"><button class="small" data-a="aup" data-i="${ai}" ${ai ? "" : "disabled"}>↑</button><button class="small" data-a="adown" data-i="${ai}" ${ai < added.length - 1 ? "" : "disabled"}>↓</button></td>
            <td><button class="small" data-a="adel" data-i="${ai}" title="Remove this page">✕</button></td></tr>`).join("")}
          </tbody></table>` : ""}
        ${group("Built into Home Assistant", spare.filter((a) => !a.custom))}
        ${group("Custom integrations (HACS)", spare.filter((a) => a.custom))}
        ${all.length ? (spare.length ? "" : `<p class="note">Every integration with devices already has a page.</p>`) : `<p class="note">No integration with devices to show.</p>`}
        <p class="note">WLED gets brightness, colour, effects, presets, palette and speed. Other integrations show their devices' controls and readings, not their settings.</p></div>`;
    }

    function draw() {
      if (!S.spec) { el.innerHTML = `<div class="de note">Loading…</div>`; return; }
      const sp = S.spec, I = inv(), pub = S.data.published;
      const floorOpts = (sel) => sp.floors.map((f) => `<option value="${esc(f.id)}"${f.id === sel ? " selected" : ""}>${esc(f.en || f.fr || f.id)}</option>`).join("");
      const kindOpts = (sel) => Object.entries(KINDS).map(([k, v]) => `<option value="${k}"${k === sel ? " selected" : ""}>${esc(v)}</option>`).join("");
      const spare = (S.data.inventory.entities || []).filter((e) => !used().has(e.entity_id) && e.kind &&
        (!S.adding || (e.name + " " + e.entity_id).toLowerCase().includes(S.adding.toLowerCase())));
      el.innerHTML = `<div class="de">
        ${S.msg ? `<div class="msg ${S.msg.ok ? "ok" : "bad"}">${esc(S.msg.text)}${S.msg.takeover ? ` <button class="small" data-a="takeover">Replace ${S.msg.many ? "them" : "it"} with these dashboards</button>` : ""}</div>` : ""}
        <div class="bar">
          <span class="grow note">${pub ? `Published ${esc((pub.at || "").slice(0, 16).replace("T", " "))} by ${esc(pub.by)}` : "Not published yet"}${S.dirty ? " · <strong>unsaved changes</strong>" : ""}</span>
          <button data-a="suggest" ${S.busy ? "disabled" : ""}>Start again from Home Assistant</button>
          <button data-a="preview" ${S.busy ? "disabled" : ""}>Preview</button>
          <button data-a="save" ${S.busy ? "disabled" : ""}>Save</button>
          <button data-a="publish" class="primary" ${S.busy ? "disabled" : ""}>${S.busy ? "…" : "Publish"}</button>
        </div>
        <div class="card"><div class="langs">${Object.entries(LANGS).map(([l, name]) => `<label>
            <input type="checkbox" data-lang="${l}" ${sp.languages.includes(l) ? "checked" : ""}> ${name}
            <input data-title="${l}" value="${esc(sp.title?.[l] || "")}" placeholder="Dashboard name" maxlength="40" style="width:140px" ${sp.languages.includes(l) ? "" : "disabled"}>
            <span class="note">/</span><input data-path="${l}" value="${esc(sp.url_path?.[l] || "")}" placeholder="home-${l}" maxlength="40" style="width:100px" ${sp.languages.includes(l) ? "" : "disabled"}></label>`).join("")}</div>
          <p class="note">One dashboard per language, at its own address. Each person picks theirs from the Home Assistant sidebar.</p></div>
        ${S.preview ? `<div class="card"><strong>Preview</strong>${Object.values(S.preview).map((d) => `<p style="margin:8px 0 4px"><strong>${esc(d.title)}</strong></p>
            <div class="pages">${d.pages.map((p) => `<div><strong>${esc(p.title)}</strong><br><span class="note">${p.groups.filter(Boolean).map(esc).join(" · ")}</span></div>`).join("")}</div>`).join("")}</div>` : ""}
        ${sp.floors.map((f, fi) => `<div class="card">
          <div class="floorhead"><strong>${esc(f.en || f.id)}</strong>
            <input data-floor="${fi}" data-k="en" value="${esc(f.en || "")}" placeholder="English name" maxlength="40">
            <input data-floor="${fi}" data-k="fr" value="${esc(f.fr || "")}" placeholder="Nom français" maxlength="40">
            <button class="small" data-a="fup" data-i="${fi}" ${fi ? "" : "disabled"}>↑</button>
            <button class="small" data-a="fdown" data-i="${fi}" ${fi < sp.floors.length - 1 ? "" : "disabled"}>↓</button>
            ${f.items.length ? "" : `<button class="small" data-a="fdel" data-i="${fi}">Remove floor</button>`}</div>
          ${f.items.length ? `<table><thead><tr><th>English</th><th>Français</th><th>Type</th><th>Floor</th><th></th><th></th></tr></thead><tbody>
            ${f.items.map((it, ii) => `<tr>
              <td><input data-item="${fi}.${ii}" data-k="en" value="${esc(it.en || "")}" maxlength="60"><div class="eid">${esc(it.entity)}${I[it.entity] ? "" : " · not in Home Assistant any more"}</div></td>
              <td><input data-item="${fi}.${ii}" data-k="fr" value="${esc(it.fr || "")}" maxlength="60"></td>
              <td><select data-item="${fi}.${ii}" data-k="kind">${kindOpts(it.kind)}</select></td>
              <td><select data-item="${fi}.${ii}" data-k="floor">${floorOpts(f.id)}</select></td>
              <td style="white-space:nowrap"><button class="small" data-a="iup" data-i="${fi}.${ii}" ${ii ? "" : "disabled"}>↑</button><button class="small" data-a="idown" data-i="${fi}.${ii}" ${ii < f.items.length - 1 ? "" : "disabled"}>↓</button></td>
              <td><button class="small" data-a="idel" data-i="${fi}.${ii}" title="Hide from the dashboards">✕</button></td></tr>`).join("")}
          </tbody></table>` : `<p class="note">No devices on this floor.</p>`}</div>`).join("")}
        ${appsCard()}
        <div class="card"><div class="floorhead"><strong>Add devices</strong>
            <input data-a="search" value="${esc(S.adding)}" placeholder="Search" style="flex:1;min-width:140px">
            <button class="small" data-a="fadd">New floor</button></div>
          ${spare.length ? `<table><tbody>${spare.slice(0, 60).map((e) => `<tr><td>${esc(e.name)}<div class="eid">${esc(e.entity_id)} · ${esc(KINDS[e.kind] || e.kind)}</div></td>
              <td style="width:1%;white-space:nowrap"><select data-addto="${esc(e.entity_id)}">${floorOpts(sp.floors.find((f) => f.id === e.floor)?.id)}</select>
              <button class="small" data-a="iadd" data-e="${esc(e.entity_id)}">Add</button></td></tr>`).join("")}</tbody></table>
              ${spare.length > 60 ? `<p class="note">${spare.length - 60} more: search to narrow the list.</p>` : ""}`
            : `<p class="note">Every device of a known type is already on the dashboards.</p>`}
          <p class="note">The French name starts as a guess from the English one: check it before publishing.</p></div>
      </div>`;
      wire();
    }

    function wire() {
      const sp = S.spec;
      el.querySelectorAll("[data-lang]").forEach((c) => c.onchange = () => {
        const l = c.dataset.lang;
        sp.languages = c.checked ? [...new Set([...sp.languages, l])].sort() : sp.languages.filter((x) => x !== l);
        sp.title = sp.title || {}; sp.url_path = sp.url_path || {};
        if (c.checked) { sp.title[l] = sp.title[l] || (l === "fr" ? "Maison" : "Home"); sp.url_path[l] = sp.url_path[l] || `home-${l}`; }
        changed(); draw();
      });
      el.querySelectorAll("[data-title]").forEach((i) => i.oninput = () => { sp.title[i.dataset.title] = i.value; changed(); });
      el.querySelectorAll("[data-path]").forEach((i) => i.oninput = () => { sp.url_path[i.dataset.path] = i.value.trim(); changed(); });
      el.querySelectorAll("[data-floor]").forEach((i) => i.oninput = () => { sp.floors[+i.dataset.floor][i.dataset.k] = i.value; changed(); });
      el.querySelectorAll("[data-app]").forEach((i) => i.oninput = () => { sp.integrations[+i.dataset.app][i.dataset.k] = i.value; changed(); });
      el.querySelectorAll("[data-item]").forEach((i) => {
        const [fi, ii] = i.dataset.item.split(".").map(Number);
        const ev = i.tagName === "SELECT" ? "onchange" : "oninput";
        i[ev] = () => {
          const it = sp.floors[fi].items[ii];
          if (i.dataset.k === "floor") {
            sp.floors[fi].items.splice(ii, 1);
            sp.floors.find((f) => f.id === i.value).items.push(it);
            changed(); draw();
          } else { it[i.dataset.k] = i.value; changed(); }
        };
      });
      const search = el.querySelector('[data-a="search"]');
      if (search) search.oninput = () => { S.adding = search.value; draw(); const s2 = el.querySelector('[data-a="search"]'); s2.focus(); s2.setSelectionRange(s2.value.length, s2.value.length); };
      el.querySelectorAll("button[data-a]").forEach((b) => b.onclick = () => act(b.dataset.a, b.dataset.i, b.dataset.e));
    }

    function act(a, i, e) {
      const sp = S.spec;
      const [fi, ii] = String(i || "").split(".").map(Number);
      const swap = (arr, x, y) => { [arr[x], arr[y]] = [arr[y], arr[x]]; changed(); draw(); };
      if (a === "fup") return swap(sp.floors, fi, fi - 1);
      if (a === "fdown") return swap(sp.floors, fi, fi + 1);
      if (a === "iup") return swap(sp.floors[fi].items, ii, ii - 1);
      if (a === "idown") return swap(sp.floors[fi].items, ii, ii + 1);
      if (a === "idel") { sp.floors[fi].items.splice(ii, 1); changed(); return draw(); }
      if (a === "fdel") { sp.floors.splice(fi, 1); changed(); return draw(); }
      if (a === "aup") return swap(sp.integrations, fi, fi - 1);
      if (a === "adown") return swap(sp.integrations, fi, fi + 1);
      if (a === "adel") { sp.integrations.splice(fi, 1); changed(); return draw(); }
      if (a === "aadd") {
        const it = (S.data.inventory.integrations || []).find((x) => x.domain === e), d = S.data.app_defaults?.[e] || {};
        sp.integrations = [...(sp.integrations || []), {domain: e, en: d.en || it.name, fr: d.fr || it.name}];
        changed(); return draw();
      }
      if (a === "fadd") {
        let n = 1; while (sp.floors.some((f) => f.id === `floor-${n}`)) n++;
        sp.floors.push({id: `floor-${n}`, en: `Floor ${n}`, fr: `Étage ${n}`, items: []}); changed(); return draw();
      }
      if (a === "iadd") {
        const ent = inv()[e], to = el.querySelector(`[data-addto="${CSS.escape(e)}"]`)?.value;
        const fl = sp.floors.find((f) => f.id === to) || sp.floors[0];
        if (!fl) return say("Add a floor first.", false);
        const sugg = S.data.suggestion.floors.flatMap((f) => f.items).find((x) => x.entity === e);
        fl.items.push({entity: e, kind: ent.kind, en: ent.name, fr: sugg?.fr || ent.name}); changed(); return draw();
      }
      if (a === "suggest") {
        if (!confirm("Replace this list with a fresh suggestion from Home Assistant? Unsaved changes are lost.")) return;
        S.spec = JSON.parse(JSON.stringify(S.data.suggestion)); changed(); return draw();
      }
      if (a === "preview") return run(() => api.preview(sp), (r) => { S.preview = r.outline; S.msg = r.dropped?.length ? {text: `Not in Home Assistant any more, left out: ${r.dropped.join(", ")}`, ok: false} : null; draw(); });
      if (a === "save") return run(() => api.save(sp), (r) => { S.spec = r.spec; S.data.spec = r.spec; S.dirty = false; say("Saved. Publish to update the dashboards in Home Assistant."); });
      if (a === "publish") {
        if (!confirm(`Publish ${sp.languages.map((l) => sp.title[l]).join(" and ")} to Home Assistant now?`)) return;
        return run(() => api.publish(sp), published, taken);
      }
      if (a === "takeover") {
        if (!confirm("Replace the existing dashboards at these addresses? Whatever is on them now is overwritten.")) return;
        return run(() => api.publish(sp, {take_over: true}), published);
      }
    }
    load();
  }
  window.DashEditor = {mount};
})();
