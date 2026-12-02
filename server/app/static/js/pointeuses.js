// TrueSight — page Pointeuses : liste par emplacement + création (super-administrateur).
// Données : GET /api/v1/pointeuses → {pointeuses:[{id,name,site:{id,name},ip,state,
//   last_success_at,holder,last_clock_offset_s,record_count,record_capacity,serial,
//   device_name,firmware,user_count,waiting_since,failing_since,blocked_message,...}]} ;
//   GET /api/v1/sites pour le formulaire. state : a_jour, en_retard, attente, echec,
//   bloquee, inactive.
(function () {
  "use strict";

  var REFRESH_MS = 15000;
  var body = document.getElementById("pt-body");
  var root = document.getElementById("pt-root");
  if (!body || !root) return;
  var isSuper = root.getAttribute("data-superadmin") === "1";

  function esc(s) {
    if (s === null || s === undefined) return "";
    return String(s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    var d = new Date(iso);
    return isNaN(d.getTime()) ? esc(iso) : d.toLocaleString("fr-FR");
  }

  function fmtRelative(iso) {
    if (!iso) return "—";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    var secs = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
    if (secs < 60) return "il y a " + secs + " s";
    if (secs < 3600) return "il y a " + Math.floor(secs / 60) + " min";
    if (secs < 86400) return "il y a " + Math.floor(secs / 3600) + " h";
    return "il y a " + Math.floor(secs / 86400) + " j";
  }

  // État en pastille ; la durée vient toujours d'une date (waiting_since / failing_since).
  function stateBadge(p) {
    switch (p.state) {
      case "a_jour":
        return '<span class="badge ok">À jour</span>';
      case "en_retard":
        // Pas d'alerte : personne n'a échoué, la synchro n'a simplement pas eu lieu.
        return '<span class="badge warn">En retard · ' + (p.last_success_at
          ? "dernière synchro réussie : " + esc(fmtDate(p.last_success_at))
          : "jamais synchronisée") + "</span>";
      case "attente":
        return '<span class="badge warn" title="' + esc(fmtDate(p.waiting_since)) + '">' +
          "En attente d'un PC depuis " + esc(fmtDate(p.waiting_since)) + "</span>";
      case "echec":
        return '<span class="badge danger" title="' + esc(fmtDate(p.failing_since)) + '">' +
          "En échec depuis " + esc(fmtDate(p.failing_since)) + "</span>";
      case "bloquee":
        return '<span class="badge danger" title="' + esc(p.blocked_message || "") + '">Bloquée : réglage</span>';
      case "inactive":
        return '<span class="badge off">Inactive</span>';
      default:
        return '<span class="badge off">' + esc(p.state || "—") + "</span>";
    }
  }

  function fmtOffset(s) {
    if (s === null || s === undefined) return "—";
    return (s > 0 ? "+" : "") + s + " s";
  }

  function fmtMemory(p) {
    if (!p.record_capacity) return "—";
    var pct = Math.round((p.record_count || 0) * 100 / p.record_capacity);
    var cls = pct >= 90 ? "danger" : (pct >= 75 ? "warn" : "ok");
    return '<span class="badge ' + cls + '">' + pct + " %</span>";
  }

  function render(rows) {
    var count = document.getElementById("pt-count");
    if (count) count.textContent = rows.length + (rows.length === 1 ? " pointeuse" : " pointeuses");
    if (!rows.length) {
      body.innerHTML = '<tr><td colspan="8" class="empty-cell">Aucune pointeuse.</td></tr>';
      return;
    }
    var html = "";
    var lastSite = null;
    rows.forEach(function (p) {
      var site = (p.site && p.site.name) || "Sans emplacement";
      if (site !== lastSite) {
        html += '<tr><td colspan="8" class="field-label" style="padding-top:14px">' + esc(site) + "</td></tr>";
        lastSite = site;
      }
      html +=
        '<tr class="clickable" data-href="/pointeuses/' + esc(p.id) + '">' +
        '<td><div class="host"><span class="dot ' + (p.state === "a_jour" ? "on" : (p.state === "inactive" ? "off" : "alert")) +
          '"></span><div class="nm">' + esc(p.name) + "</div></div></td>" +
        '<td class="mono text-dim">' + esc(p.ip) + (p.port && p.port !== 4370 ? ":" + esc(p.port) : "") + "</td>" +
        "<td>" + stateBadge(p) + "</td>" +
        '<td><span class="seen" title="' + esc(fmtDate(p.last_success_at)) + '">' + esc(fmtRelative(p.last_success_at)) + "</span></td>" +
        "<td>" + esc(p.holder ? p.holder.hostname : "—") + "</td>" +
        '<td class="mono text-dim">' + esc(fmtOffset(p.last_clock_offset_s)) + "</td>" +
        '<td class="mono text-dim">' + esc(p.record_count === null || p.record_count === undefined ? "—" : p.record_count) + "</td>" +
        "<td>" + fmtMemory(p) + "</td>" +
        "</tr>";
    });
    body.innerHTML = html;
    Array.prototype.forEach.call(body.querySelectorAll("tr.clickable"), function (tr) {
      tr.addEventListener("click", function () {
        window.location.href = tr.getAttribute("data-href");
      });
    });
  }

  async function load() {
    try {
      var resp = await fetch("/api/v1/pointeuses", { headers: { Accept: "application/json" } });
      if (resp.status === 401) { window.location.href = "/login"; return; }
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      var data = await resp.json();
      render(data.pointeuses || []);
    } catch (e) {
      body.innerHTML = '<tr><td colspan="8" class="empty-cell err-cell">Erreur de chargement</td></tr>';
    }
  }

  // --- Création (super-administrateur) ---
  var form = document.getElementById("pt-create");
  if (form && isSuper) {
    var msg = document.getElementById("pt-msg");
    var siteSel = document.getElementById("pt-site");

    fetch("/api/v1/sites", { headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : []; })
      .then(function (sites) {
        siteSel.innerHTML = sites.filter(function (s) { return s.id; }).map(function (s) {
          return '<option value="' + esc(s.id) + '">' + esc(s.name) + "</option>";
        }).join("");
      })
      .catch(function () { /* la liste reste vide : le serveur refusera sans emplacement */ });

    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      msg.textContent = "";
      msg.className = "form-msg";
      var tokenEl = document.getElementById("pt-token");
      // Adresse et jeton Odoo facultatifs : une pointeuse s'ajoute inactive, se teste,
      // puis reçoit son jeton et s'active depuis sa fiche.
      var payload = {
        name: document.getElementById("pt-name").value,
        site_id: siteSel.value,
        ip: document.getElementById("pt-ip").value,
        active: document.getElementById("pt-active").checked,
      };
      var url = document.getElementById("pt-url").value.trim();
      if (url !== "") payload.odoo_url = url;
      if (tokenEl.value.trim() !== "") payload.odoo_token = tokenEl.value;
      try {
        var resp = await fetch("/api/v1/pointeuses", {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify(payload),
        });
        var data = {};
        try { data = await resp.json(); } catch (_) { /* corps vide */ }
        if (!resp.ok) {
          msg.textContent = data.error || ("Erreur " + resp.status);
          msg.className = "form-msg err";
          return;
        }
        // Le jeton ne reste jamais dans la page.
        form.reset();
        tokenEl.value = "";
        msg.textContent = "Pointeuse ajoutée.";
        msg.className = "form-msg ok";
        load();
      } catch (e) {
        msg.textContent = "Erreur réseau";
        msg.className = "form-msg err";
      }
    });
  }

  load();
  setInterval(load, REFRESH_MS);
})();
