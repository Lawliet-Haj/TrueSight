// TrueSight — fiche d'une pointeuse : état, réglages, PC candidats, 50 tentatives, actions.
// Données : GET /api/v1/pointeuses/<id> ; PATCH (réglages), POST /token, DELETE (super-admin) ;
// POST /sync-now, /test, /unblock (admin). Aucun secret ne revient de l'API :
// les champs jeton et Comm Key sont des champs mot de passe, jamais pré-remplis.
(function () {
  "use strict";

  var REFRESH_MS = 15000;
  var root = document.getElementById("pt-root");
  if (!root) return;
  var isSuper = root.getAttribute("data-superadmin") === "1";
  var pid = root.getAttribute("data-id");
  var base = "/api/v1/pointeuses/" + encodeURIComponent(pid);

  var formFilled = false; // les réglages ne sont posés qu'une fois : l'actualisation ne doit pas écraser une saisie
  var sitesLoaded = null;

  function $(id) { return document.getElementById(id); }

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
  function setMsg(el, text, ok) {
    el.textContent = text;
    el.className = "form-msg " + (ok ? "ok" : "err");
  }
  async function jsonOf(resp) {
    try { return await resp.json(); } catch (_) { return {}; }
  }
  function send(method, url, payload) {
    var opt = { method: method, headers: { Accept: "application/json" } };
    if (payload !== undefined) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(payload);
    }
    return fetch(url, opt);
  }

  function stateLabel(p) {
    switch (p.state) {
      case "a_jour": return '<span class="badge ok">À jour</span>';
      case "en_retard":
        // Pas d'alerte : personne n'a échoué, la synchro n'a simplement pas eu lieu.
        return '<span class="badge warn">En retard · ' + (p.last_success_at
          ? "dernière synchro réussie : " + esc(fmtDate(p.last_success_at))
          : "jamais synchronisée") + "</span>";
      case "attente": return '<span class="badge warn">En attente d\'un PC depuis ' + esc(fmtDate(p.waiting_since)) + "</span>";
      case "echec": return '<span class="badge danger">En échec depuis ' + esc(fmtDate(p.failing_since)) + "</span>";
      case "bloquee": return '<span class="badge danger">Bloquée : réglage</span>';
      case "inactive": return '<span class="badge off">Inactive</span>';
      default: return '<span class="badge off">' + esc(p.state || "—") + "</span>";
    }
  }

  function kv(k, v) { return '<div class="kv"><dt>' + esc(k) + "</dt><dd>" + v + "</dd></div>"; }

  function renderState(p) {
    var mem = "—";
    if (p.record_capacity) {
      mem = esc(p.record_count) + " / " + esc(p.record_capacity) + " (" +
        Math.round((p.record_count || 0) * 100 / p.record_capacity) + " %)";
    } else if (p.record_count !== null && p.record_count !== undefined) {
      mem = esc(p.record_count);
    }
    var html = kv("État", stateLabel(p));
    if (p.state === "bloquee" && p.blocked_message) html += kv("Motif", esc(p.blocked_message));
    if (!p.has_token || !p.odoo_url) {
      html += kv("Synchro", '<span class="badge warn">' + esc(!p.has_token
        ? "Aucun jeton Odoo : la pointeuse ne se synchronise pas"
        : "Aucune adresse Odoo : la pointeuse ne se synchronise pas") + "</span>");
    }
    html += kv("Dernière synchro réussie", esc(fmtDate(p.last_success_at)));
    html += kv("PC titulaire", esc(p.holder ? p.holder.hostname : "—"));
    html += kv("Écart d'horloge", esc(p.last_clock_offset_s === null || p.last_clock_offset_s === undefined ? "—" : p.last_clock_offset_s + " s"));
    html += kv("Pointages en mémoire", mem);
    // Ce que la pointeuse a dit d'elle-même (test de lecture ou synchro).
    html += kv("N° de série", esc(dash(p.serial)));
    html += kv("Modèle", esc(dash(p.device_name)));
    html += kv("Firmware", esc(dash(p.firmware)));
    html += kv("Personnes", esc(dash(p.user_count)));
    html += kv("Dernier test de lecture", lastTest(p.last_test));
    $("pd-state").innerHTML = html;
  }

  function dash(v) { return v === null || v === undefined || v === "" ? "—" : v; }

  function lastTest(t) {
    if (!t) return "—";
    var res;
    if (t.status === "running") res = '<span class="badge info">En cours</span>';
    else if (t.status === "ok") res = '<span class="badge ok">Réussi</span>';
    else res = '<span class="badge danger">' + esc(t.error_kind || t.status) + "</span>";
    var html = res + " " + esc(fmtDate(t.finished_at || t.started_at));
    if (t.hostname) html += " · " + esc(t.hostname);
    if (t.message) html += '<div class="text-dim">' + esc(t.message) + "</div>";
    return html;
  }

  var ROLE = { titulaire: "Titulaire", candidat: "Candidat", en_pause: "En pause" };
  function renderCands(p) {
    var c = p.candidates || [];
    $("pd-cand-count").textContent = c.length + (c.length === 1 ? " PC" : " PC");
    $("pd-cands").innerHTML = c.length ? c.map(function (a) {
      var pausedNow = a.pause_until && new Date(a.pause_until).getTime() > Date.now();
      return "<tr><td>" + esc(a.hostname) + "</td>" +
        '<td><span class="badge ' + (a.role === "titulaire" ? "ok" : (a.role === "en_pause" ? "warn" : "off")) + '">' + esc(ROLE[a.role] || a.role) + "</span></td>" +
        "<td>" + (pausedNow ? '<span class="badge warn">' + esc(fmtDate(a.pause_until)) + "</span>" : "—") + "</td>" +
        '<td class="text-dim">' + esc(fmtDate(a.last_ok_at)) + "</td>" +
        '<td class="mono text-dim">' + esc(a.last_fail_kind || "—") + "</td></tr>";
    }).join("") : '<tr><td colspan="5" class="empty-cell">Aucun PC candidat en ligne sur ce réseau.</td></tr>';

    var off = p.off_network_online || [];
    var el = $("pd-offnet");
    if (off.length) {
      el.hidden = false;
      el.textContent = "PC en ligne hors du réseau de la pointeuse : " + off.join(", ");
    } else {
      el.hidden = true;
    }
  }

  var KIND = { sync: "Synchro", test: "Test" };
  function renderTents(p) {
    var t = p.tentatives || [];
    $("pd-tents").innerHTML = t.length ? t.map(function (x) {
      var ok = x.status === "ok";
      var res = ok ? '<span class="badge ok">OK</span>'
        : '<span class="badge danger">' + esc(x.error_kind || x.status) + "</span>";
      var dur = x.duration_s === null || x.duration_s === undefined ? "—" : x.duration_s + " s";
      return "<tr><td>" + esc(fmtDate(x.started_at)) + "</td>" +
        "<td>" + esc(x.hostname || "—") + "</td>" +
        "<td>" + esc(KIND[x.kind] || x.kind || "—") + "</td>" +
        "<td>" + res + "</td>" +
        '<td class="mono">' + esc(dash(x.record_count)) + "</td>" +
        '<td class="mono">' + esc(x.sent === null || x.sent === undefined ? "—" : x.sent) + "</td>" +
        '<td class="mono">' + esc(x.created === null || x.created === undefined ? "—" : x.created) + "</td>" +
        '<td class="mono">' + esc(x.already === null || x.already === undefined ? "—" : x.already) + "</td>" +
        '<td class="mono">' + esc(x.anomalies === null || x.anomalies === undefined ? "—" : x.anomalies) + "</td>" +
        '<td class="mono text-dim">' + esc(dur) + "</td>" +
        '<td class="text-dim">' + esc(x.message || "") + "</td></tr>";
    }).join("") : '<tr><td colspan="11" class="empty-cell">Aucune tentative.</td></tr>';
  }

  function fillForm(p) {
    $("f-name").value = p.name || "";
    $("f-ip").value = p.ip || "";
    $("f-port").value = p.port === null || p.port === undefined ? "" : p.port;
    $("f-url").value = p.odoo_url || "";
    $("f-interval").value = p.interval_min === null || p.interval_min === undefined ? "" : p.interval_min;
    $("f-clock").value = p.clock_threshold_s === null || p.clock_threshold_s === undefined ? "" : p.clock_threshold_s;
    $("f-alert").value = p.alert_after_min === null || p.alert_after_min === undefined ? "" : p.alert_after_min;
    $("f-setclock").checked = !!p.set_clock;
    $("f-active").checked = !!p.active;
    $("f-comm").value = "";
    $("f-comm-state").textContent = p.has_comm_key ? "(définie)" : "(aucune)";
    $("f-comm-clear").checked = false;
    $("f-comm-clear-wrap").hidden = !p.has_comm_key;
    $("t-token").value = "";
    $("t-state").textContent = p.has_token ? "(défini)" : "(non défini)";
    fillSites(p.site && p.site.id);
    formFilled = true;
  }

  function fillSites(current) {
    var sel = $("f-site");
    function paint(sites) {
      sel.innerHTML = sites.filter(function (s) { return s.id; }).map(function (s) {
        return '<option value="' + esc(s.id) + '"' + (s.id === current ? " selected" : "") + ">" + esc(s.name) + "</option>";
      }).join("");
    }
    if (sitesLoaded) { paint(sitesLoaded); return; }
    fetch("/api/v1/sites", { headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : []; })
      .then(function (s) { sitesLoaded = s; paint(s); })
      .catch(function () { /* liste vide */ });
  }

  function render(p) {
    $("pd-missing").hidden = true;
    $("pd-main").hidden = false;
    $("pd-title").textContent = p.name;
    $("pd-sub").textContent = ((p.site && p.site.name) || "Sans emplacement") + " · " + p.ip + ":" + p.port;
    $("pd-unblock").hidden = p.state !== "bloquee";
    renderState(p);
    renderCands(p);
    renderTents(p);
    if (!formFilled) fillForm(p);
  }

  async function load() {
    try {
      var resp = await fetch(base, { headers: { Accept: "application/json" } });
      if (resp.status === 401) { window.location.href = "/login"; return; }
      if (resp.status === 404) {
        $("pd-main").hidden = true;
        $("pd-actions").hidden = true;
        $("pd-missing").hidden = false;
        $("pd-sub").textContent = "";
        return;
      }
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      render(await resp.json());
    } catch (e) {
      $("pd-sub").textContent = "Erreur de chargement";
    }
  }

  // --- Actions (admin) ---
  var DONE = {
    "sync-now": "Synchronisation demandée.",
    "test": "Test demandé.",
    "unblock": "Pointeuse remise en route.",
  };
  Array.prototype.forEach.call(document.querySelectorAll("#pd-actions [data-act]"), function (btn) {
    btn.addEventListener("click", async function () {
      var act = btn.getAttribute("data-act");
      var msg = $("pd-act-msg");
      btn.disabled = true;
      try {
        var resp = await send("POST", base + "/" + act);
        var data = await jsonOf(resp);
        if (!resp.ok) setMsg(msg, data.error || ("Erreur " + resp.status), false);
        else { setMsg(msg, DONE[act] || "Fait.", true); load(); }
      } catch (e) {
        setMsg(msg, "Erreur réseau", false);
      } finally {
        btn.disabled = false;
      }
    });
  });

  // --- Réglages / jeton / suppression (super-administrateur) ---
  var form = $("pd-form");
  var tokenForm = $("pd-token-form");
  if (!isSuper) {
    form.hidden = true;
    tokenForm.hidden = true;
    $("pd-ro").hidden = false;
  } else {
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var msg = $("f-msg");
      var payload = {
        name: $("f-name").value,
        site_id: $("f-site").value,
        ip: $("f-ip").value,
        set_clock: $("f-setclock").checked,
        active: $("f-active").checked,
      };
      // Adresse Odoo vide : laissée telle quelle (jamais effacée par mégarde).
      var url = $("f-url").value.trim();
      if (url !== "") payload.odoo_url = url;
      [["port", "f-port"], ["interval_min", "f-interval"],
       ["clock_threshold_s", "f-clock"], ["alert_after_min", "f-alert"]].forEach(function (k) {
        var v = $(k[1]).value;
        if (v !== "") payload[k[0]] = Number(v);
      });
      var comm = $("f-comm").value;
      if ($("f-comm-clear").checked) payload.comm_key = "";       // retirée
      else if (comm.trim() !== "") payload.comm_key = comm.trim(); // vide = inchangée
      try {
        var resp = await send("PATCH", base, payload);
        var data = await jsonOf(resp);
        if (!resp.ok) { setMsg(msg, data.error || ("Erreur " + resp.status), false); return; }
        $("f-comm").value = "";
        $("f-comm-clear").checked = false;
        setMsg(msg, "Réglages enregistrés.", true);
        formFilled = false;
        load();
      } catch (e) {
        setMsg(msg, "Erreur réseau", false);
      }
    });

    tokenForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var msg = $("t-msg");
      var tokEl = $("t-token");
      try {
        var resp = await send("POST", base + "/token", { odoo_token: tokEl.value });
        var data = await jsonOf(resp);
        if (!resp.ok) { setMsg(msg, data.error || ("Erreur " + resp.status), false); return; }
        tokEl.value = "";
        setMsg(msg, "Jeton changé.", true);
        formFilled = false;
        load();
      } catch (e) {
        setMsg(msg, "Erreur réseau", false);
      }
    });

    $("f-delete").addEventListener("click", async function () {
      if (!window.confirm("Supprimer cette pointeuse et son historique de tentatives ?")) return;
      var msg = $("f-msg");
      try {
        var resp = await send("DELETE", base);
        var data = await jsonOf(resp);
        if (!resp.ok) { setMsg(msg, data.error || ("Erreur " + resp.status), false); return; }
        window.location.href = "/pointeuses";
      } catch (e) {
        setMsg(msg, "Erreur réseau", false);
      }
    });
  }

  load();
  setInterval(load, REFRESH_MS);
})();
