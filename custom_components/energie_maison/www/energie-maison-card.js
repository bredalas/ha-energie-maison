/*
 * Carte Lovelace « Énergie Maison » – chargée automatiquement par l'intégration.
 *   type: custom:energie-maison-card
 *   title: Énergie        (facultatif)
 *   jours: 30             (facultatif, 7 à 45)
 */
const PALETTE = {
  light: {
    electricite: "#257de0", electricite_hp: "#257de0", electricite_hc: "#f47230",
    gaz: "#00b894", total: "#6a4ce2", cout: "#f2a600", previous: "#b8b8b8",
  },
  dark: {
    electricite: "#338ced", electricite_hp: "#338ced", electricite_hc: "#e76624",
    gaz: "#00a888", total: "#9887ef", cout: "#d28e05", previous: "#5f5f5f",
  },
};

const TABS = [
  { key: "electricite", label: "Électricité", unit: "kWh" },
  { key: "gaz", label: "Gaz", unit: "kWh" },
  { key: "total", label: "Total", unit: "kWh" },
  { key: "cout", label: "Coût", unit: "€" },
];

const COMPARISONS = [
  ["mois_vs_mois_precedent", "vs mois dernier"],
  ["mois_vs_annee_precedente", "vs l'an dernier"],
  ["7j_vs_7j_precedents", "7 j vs 7 j préc."],
  ["annee_vs_annee_precedente", "Année vs N-1"],
];

const MONTHS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."];
const MONTHS_LONG = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"];
const DAYS = ["dim.", "lun.", "mar.", "mer.", "jeu.", "ven.", "sam."];

const fmt = (v, unit, digits) => {
  if (v === null || v === undefined || Number.isNaN(v)) return "–";
  const d = digits ?? (unit === "€" ? 2 : v >= 100 ? 0 : 1);
  return `${v.toLocaleString("fr-FR", { minimumFractionDigits: d, maximumFractionDigits: d })} ${unit}`;
};
const pctTxt = (p) => (p === null || p === undefined ? "–" : `${p > 0 ? "+" : ""}${p.toLocaleString("fr-FR", { maximumFractionDigits: 1 })} %`);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

function niceMax(v) {
  if (!v || v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  for (const m of [1, 2, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}

// Barre à bout arrondi (4 px) ancrée sur la ligne de base
function barPath(x, y, w, h, r = 4) {
  if (h <= 0) return "";
  r = Math.min(r, w / 2, h);
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}

class EnergieMaisonCard extends HTMLElement {
  setConfig(config) {
    this._config = { jours: 30, ...config };
    this._tab = this._tab || "electricite";
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }

  static getStubConfig() {
    return { title: "Énergie" };
  }

  getCardSize() {
    return 9;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const dark = !!hass.themes?.darkMode;
    if (first) {
      this._subscribe();
    } else if (dark !== this._dark) {
      this._render();
    }
  }

  // Données poussées par l'intégration à chaque mise à jour (abonnement websocket),
  // avec un rechargement de secours toutes les 10 minutes et au retour sur l'onglet.
  async _subscribe() {
    if (this._unsub || this._subscribing || !this._hass) return;
    this._subscribing = true;
    try {
      this._unsub = await this._hass.connection.subscribeMessage(
        (data) => {
          this._data = data;
          this._error = null;
          this._render();
        },
        { type: "energie_maison/subscribe" }
      );
    } catch (e) {
      this._unsub = null;
      await this._load();
    } finally {
      this._subscribing = false;
    }
  }

  connectedCallback() {
    if (this._hass) this._subscribe();
    this._poll = setInterval(() => this._load(), 10 * 60 * 1000);
    this._onVisible = () => {
      if (document.visibilityState === "visible") this._load();
    };
    document.addEventListener("visibilitychange", this._onVisible);
    if (!this._ro) {
      this._ro = new ResizeObserver(() => {
        const w = this.shadowRoot?.querySelector(".charts")?.clientWidth;
        if (w && Math.abs(w - (this._width || 0)) > 4) {
          this._width = w;
          this._render();
        }
      });
    }
    this._ro.observe(this);
  }

  disconnectedCallback() {
    this._ro?.disconnect();
    clearInterval(this._poll);
    document.removeEventListener("visibilitychange", this._onVisible);
    if (this._unsub) {
      Promise.resolve(this._unsub).then((u) => typeof u === "function" && u()).catch(() => {});
      this._unsub = null;
    }
  }

  async _load() {
    if (!this._hass) return;
    try {
      this._data = await this._hass.callWS({ type: "energie_maison/data" });
      this._error = null;
    } catch (e) {
      this._error = e.message || "Données indisponibles";
    }
    this._render();
  }

  _colors() {
    this._dark = !!this._hass?.themes?.darkMode;
    return this._dark ? PALETTE.dark : PALETTE.light;
  }

  _availableTabs() {
    const s = this._data?.series || {};
    return TABS.filter((t) => s[t.key] && s[t.key].dernier_jour);
  }

  _render() {
    if (!this.shadowRoot) return;
    const title = this._config?.title ?? "Énergie";
    const colors = this._colors();
    let body;
    if (this._error) body = `<div class="msg">${esc(this._error)}</div>`;
    else if (!this._data) body = `<div class="msg">Chargement…</div>`;
    else {
      const tabs = this._availableTabs();
      if (!tabs.find((t) => t.key === this._tab) && tabs.length) this._tab = tabs[0].key;
      const tab = TABS.find((t) => t.key === this._tab);
      body = `
        <div class="tabs" role="tablist">
          ${tabs.map((t) => `<button role="tab" aria-selected="${t.key === this._tab}" data-tab="${t.key}">${t.label}</button>`).join("")}
        </div>
        ${this._hero(tab)}
        <div class="charts">
          ${this._dailyChart(tab, colors)}
          ${this._monthlyChart(tab, colors)}
        </div>
        ${this._footer()}`;
    }
    this.shadowRoot.innerHTML = `<style>${STYLE}</style>
      <ha-card>
        <div class="head"><span class="title">${esc(title)}</span></div>
        <div class="content">${body}</div>
        <div class="tip" hidden></div>
      </ha-card>`;
    this.shadowRoot.querySelectorAll("[data-tab]").forEach((b) =>
      b.addEventListener("click", () => {
        this._tab = b.dataset.tab;
        this._render();
      })
    );
    this._bindTips();
  }

  _hero(tab) {
    const s = this._data.series[tab.key];
    const last = s.dernier_jour ? new Date(s.dernier_jour + "T12:00:00") : null;
    const month = last ? MONTHS_LONG[last.getMonth()] : "";
    const chips = COMPARISONS.map(([key, label]) => {
      const c = s.comparaisons?.[key];
      const t = c?.tendance;
      const cls = t === "hausse" ? "up" : t === "baisse" ? "down" : "flat";
      const arrow = t === "hausse" ? "▲" : t === "baisse" ? "▼" : t === "stable" ? "▶" : "";
      const word = t ? t : "pas assez de données";
      const title = c ? `${c.periode} : ${fmt(c.valeur, tab.unit)}\n${c.periode_reference} : ${fmt(c.reference, tab.unit)}\n${c.jours_compares} jour(s) comparé(s)` : "";
      return `<div class="chip ${c?.pourcentage == null ? "na" : cls}" title="${esc(title)}">
          <span class="chip-label">${label}</span>
          <span class="chip-val">${arrow ? `<span aria-hidden="true">${arrow}</span>` : ""} ${pctTxt(c?.pourcentage)}</span>
          <span class="chip-word">${word}</span>
        </div>`;
    }).join("");
    let extra = "";
    if (tab.key === "electricite" && this._data.part_hc_mois != null) {
      extra = ` · ${this._data.part_hc_mois.toLocaleString("fr-FR")} % en heures creuses`;
    }
    return `<div class="hero">
        <div class="big">${fmt(s.mois_en_cours, tab.unit)}</div>
        <div class="sub">en ${month}, données jusqu'au ${last ? last.toLocaleDateString("fr-FR", { weekday: "long", day: "numeric", month: "long" }) : "–"} inclus${extra}</div>
      </div>
      <div class="chips">${chips}</div>`;
  }

  _dailyChart(tab, colors) {
    const n = Math.max(7, Math.min(45, Number(this._config.jours) || 30));
    const split = tab.key === "electricite" && this._data.sources?.hc;
    const series = this._data.series;
    const days = (series[tab.key].quotidien || []).slice(-n);
    const hp = new Map(series.electricite_hp?.quotidien || []);
    const hc = new Map(series.electricite_hc?.quotidien || []);
    const W = this._width || 600, H = 190;
    const m = { l: 44, r: 8, t: 10, b: 24 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const max = niceMax(Math.max(0, ...days.map(([, v]) => v || 0)));
    const step = iw / days.length;
    const bw = Math.max(3, Math.min(22, step - 2));
    const y = (v) => m.t + ih - (v / max) * ih;
    const grid = [0, 0.5, 1].map((f) => {
      const yy = y(max * f);
      return `<line x1="${m.l}" x2="${W - m.r}" y1="${yy}" y2="${yy}" class="grid"/>
        <text x="${m.l - 6}" y="${yy + 4}" class="axis" text-anchor="end">${fmt(max * f, "", 0).trim()}</text>`;
    }).join("");
    const labelEvery = Math.ceil(days.length / Math.max(2, Math.floor(iw / 56)));
    let bars = "";
    days.forEach(([d, v], i) => {
      const x = m.l + i * step + (step - bw) / 2;
      const date = new Date(d + "T12:00:00");
      const dlabel = `${DAYS[date.getDay()]} ${date.getDate()} ${MONTHS[date.getMonth()]}`;
      if (v != null) {
        const vhc = hc.get(d), vhp = hp.get(d);
        if (split && vhc != null && vhp != null) {
          const hHc = (vhc / max) * ih;
          const hHp = (vhp / max) * ih;
          const base = m.t + ih;
          const gap = hHc > 0 && hHp > 2 ? 2 : 0;
          bars += gap
            ? `<rect x="${x}" y="${base - hHc}" width="${bw}" height="${hHc}" fill="${colors.electricite_hc}"/>`
            : `<path d="${barPath(x, base - hHc, bw, hHc)}" fill="${colors.electricite_hc}"/>`;
          bars += `<path d="${barPath(x, base - hHc - hHp, bw, Math.max(0, hHp - gap))}" fill="${colors.electricite_hp}"/>`;
        } else {
          bars += `<path d="${barPath(x, y(v), bw, m.t + ih - y(v))}" fill="${colors[tab.key]}"/>`;
        }
      }
      let tip = `<b>${dlabel}</b><br>${tab.label} : ${fmt(v, tab.unit)}`;
      if (split && hc.get(d) != null) tip += `<br><i class="sw" style="background:${colors.electricite_hp}"></i>Heures pleines : ${fmt(hp.get(d), "kWh")}<br><i class="sw" style="background:${colors.electricite_hc}"></i>Heures creuses : ${fmt(hc.get(d), "kWh")}`;
      bars += `<rect class="hit" x="${m.l + i * step}" y="${m.t}" width="${step}" height="${ih}" data-tip="${esc(tip)}"/>`;
      if (i % labelEvery === 0) bars += `<text x="${x + bw / 2}" y="${H - 6}" class="axis" text-anchor="middle">${date.getDate()}/${date.getMonth() + 1}</text>`;
    });
    const legend = split
      ? `<div class="legend"><span><i class="sw" style="background:${colors.electricite_hp}"></i>Heures pleines</span><span><i class="sw" style="background:${colors.electricite_hc}"></i>Heures creuses</span></div>`
      : "";
    return `<div class="chart"><div class="ctitle">${days.length} derniers jours <span class="unit">(${tab.unit})</span></div>${legend}
      <svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Consommation des ${days.length} derniers jours">${grid}${bars}
      <line x1="${m.l}" x2="${W - m.r}" y1="${m.t + ih}" y2="${m.t + ih}" class="base"/></svg></div>`;
  }

  _monthlyChart(tab, colors) {
    const s = this._data.series[tab.key];
    const monthly = s.mensuel || {};
    const ref = s.dernier_jour ? new Date(s.dernier_jour + "T12:00:00") : new Date();
    const year = ref.getFullYear();
    const rows = MONTHS.map((label, i) => {
      const k = (y) => `${y}-${String(i + 1).padStart(2, "0")}`;
      return { label, i, cur: monthly[k(year)] ?? null, prev: monthly[k(year - 1)] ?? null };
    });
    const W = this._width || 600, H = 200;
    const m = { l: 44, r: 8, t: 10, b: 24 };
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const max = niceMax(Math.max(0, ...rows.flatMap((r) => [r.cur || 0, r.prev || 0])));
    const step = iw / 12;
    const bw = Math.max(3, Math.min(18, (step - 6) / 2));
    const y = (v) => m.t + ih - (v / max) * ih;
    const grid = [0, 0.5, 1].map((f) => {
      const yy = y(max * f);
      return `<line x1="${m.l}" x2="${W - m.r}" y1="${yy}" y2="${yy}" class="grid"/>
        <text x="${m.l - 6}" y="${yy + 4}" class="axis" text-anchor="end">${fmt(max * f, "", 0).trim()}</text>`;
    }).join("");
    let bars = "";
    rows.forEach((r) => {
      const cx = m.l + r.i * step + step / 2;
      const xPrev = cx - bw - 1, xCur = cx + 1;
      if (r.prev != null) bars += `<path d="${barPath(xPrev, y(r.prev), bw, m.t + ih - y(r.prev))}" fill="${colors.previous}"/>`;
      if (r.cur != null) bars += `<path d="${barPath(xCur, y(r.cur), bw, m.t + ih - y(r.cur))}" fill="${colors[tab.key]}"/>`;
      let tip = `<b>${MONTHS_LONG[r.i]}</b><br><i class="sw" style="background:${colors[tab.key]}"></i>${year} : ${fmt(r.cur, tab.unit)}<br><i class="sw" style="background:${colors.previous}"></i>${year - 1} : ${fmt(r.prev, tab.unit)}`;
      if (r.cur != null && r.prev) {
        const p = ((r.cur - r.prev) / r.prev) * 100;
        const partial = r.i === ref.getMonth() ? " (mois en cours, incomplet)" : "";
        tip += `<br>Écart : ${pctTxt(Math.round(p * 10) / 10)}${partial}`;
      }
      bars += `<rect class="hit" x="${m.l + r.i * step}" y="${m.t}" width="${step}" height="${ih}" data-tip="${esc(tip)}"/>`;
      if (step > 30 || r.i % 2 === 0) bars += `<text x="${cx}" y="${H - 6}" class="axis" text-anchor="middle">${r.label}</text>`;
    });
    return `<div class="chart"><div class="ctitle">Par mois : ${year} vs ${year - 1} <span class="unit">(${tab.unit})</span></div>
      <div class="legend"><span><i class="sw" style="background:${colors[tab.key]}"></i>${year}</span><span><i class="sw" style="background:${colors.previous}"></i>${year - 1}</span></div>
      <svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Consommation mensuelle ${year} comparée à ${year - 1}">${grid}${bars}
      <line x1="${m.l}" x2="${W - m.r}" y1="${m.t + ih}" y2="${m.t + ih}" class="base"/></svg></div>`;
  }

  _footer() {
    const errs = Object.entries(this._data.erreurs || {}).filter(([, v]) => v);
    const parts = [];
    const s = this._data.series || {};
    const day = (d) => (d ? new Date(d + "T12:00:00").toLocaleDateString("fr-FR", { day: "numeric", month: "short" }) : null);
    const known = [["électricité", s.electricite?.dernier_jour], ["gaz", s.gaz?.dernier_jour]].filter(([, d]) => d);
    if (known.length) parts.push(`Données jusqu'au : ${known.map(([n, d]) => `${n} ${day(d)}`).join(", ")}`);
    if (this._data.mis_a_jour) parts.push(`vérifié le ${new Date(this._data.mis_a_jour).toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" })}`);
    if (this._data.option_tarifaire) parts.push(`Option : ${esc(this._data.option_tarifaire)}`);
    const errHtml = errs.map(([k, v]) => `<div class="err">⚠ ${esc(k)} : ${esc(v)}</div>`).join("");
    return `<div class="foot">${parts.join(" · ")}</div>${errHtml}`;
  }

  _bindTips() {
    const tip = this.shadowRoot.querySelector(".tip");
    const card = this.shadowRoot.querySelector("ha-card");
    this.shadowRoot.querySelectorAll(".hit").forEach((el) => {
      const show = (ev) => {
        tip.innerHTML = el.dataset.tip;
        tip.hidden = false;
        const rc = card.getBoundingClientRect();
        const re = el.getBoundingClientRect();
        let left = re.left - rc.left + re.width / 2 - tip.offsetWidth / 2;
        left = Math.max(4, Math.min(rc.width - tip.offsetWidth - 4, left));
        tip.style.left = `${left}px`;
        tip.style.top = `${re.top - rc.top - tip.offsetHeight + 4}px`;
        el.classList.add("on");
      };
      const hide = () => {
        tip.hidden = true;
        el.classList.remove("on");
      };
      el.addEventListener("mouseenter", show);
      el.addEventListener("mouseleave", hide);
      el.addEventListener("click", show);
    });
  }
}

const STYLE = `
  ha-card { position: relative; overflow: visible; }
  .head { padding: 16px 16px 0; }
  .title { font-size: 1.25em; font-weight: 500; color: var(--primary-text-color); }
  .content { padding: 8px 16px 16px; color: var(--primary-text-color); }
  .msg { padding: 24px 0; color: var(--secondary-text-color); text-align: center; }
  .tabs { display: flex; gap: 4px; flex-wrap: wrap; margin-bottom: 12px; }
  .tabs button { font: inherit; font-size: 0.9em; border: 1px solid var(--divider-color); background: none;
    color: var(--secondary-text-color); border-radius: 16px; padding: 4px 12px; cursor: pointer; }
  .tabs button[aria-selected="true"] { background: var(--primary-color); border-color: var(--primary-color); color: var(--text-primary-color, #fff); }
  .hero .big { font-size: 2em; font-weight: 600; line-height: 1.1; font-variant-numeric: tabular-nums; }
  .hero .sub { color: var(--secondary-text-color); font-size: 0.9em; margin-top: 2px; }
  .chips { display: grid; grid-template-columns: repeat(auto-fit, minmax(100px, 1fr)); gap: 8px; margin: 14px 0 6px; }
  .chip { border: 1px solid var(--divider-color); border-radius: 10px; padding: 8px 10px; display: flex; flex-direction: column; gap: 2px; }
  .chip-label { font-size: 0.78em; color: var(--secondary-text-color); }
  .chip-val { font-size: 1.15em; font-weight: 600; font-variant-numeric: tabular-nums; color: var(--primary-text-color); }
  .chip-word { font-size: 0.78em; }
  .chip.up .chip-val span, .chip.up .chip-word { color: var(--error-color, #db4437); }
  .chip.down .chip-val span, .chip.down .chip-word { color: var(--success-color, #43a047); }
  .chip.flat .chip-word, .chip.na .chip-word { color: var(--secondary-text-color); }
  .chart { margin-top: 16px; }
  .ctitle { font-weight: 500; font-size: 0.95em; }
  .unit { color: var(--secondary-text-color); font-weight: 400; }
  .legend { display: flex; gap: 14px; font-size: 0.8em; color: var(--secondary-text-color); margin: 4px 0 2px; }
  .sw { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
  svg { display: block; overflow: visible; }
  .grid { stroke: var(--divider-color); stroke-width: 1; opacity: 0.6; }
  .base { stroke: var(--secondary-text-color); stroke-width: 1; opacity: 0.5; }
  .axis { fill: var(--secondary-text-color); font-size: 11px; font-variant-numeric: tabular-nums; }
  .hit { fill: transparent; cursor: pointer; }
  .hit.on { fill: var(--primary-text-color); opacity: 0.06; }
  .foot { margin-top: 12px; font-size: 0.78em; color: var(--secondary-text-color); }
  .err { margin-top: 4px; font-size: 0.8em; color: var(--warning-color, #ffa600); }
  .tip { position: absolute; z-index: 5; pointer-events: none; background: var(--card-background-color, #fff);
    color: var(--primary-text-color); border: 1px solid var(--divider-color); border-radius: 8px; padding: 6px 9px;
    font-size: 0.82em; line-height: 1.45; box-shadow: 0 2px 8px rgba(0,0,0,.15); white-space: nowrap; }
`;

if (!customElements.get("energie-maison-card")) {
  customElements.define("energie-maison-card", EnergieMaisonCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "energie-maison-card",
    name: "Énergie Maison",
    description: "Électricité et gaz : heures creuses/pleines, graphiques et tendances en %.",
  });
}

/*
 * Carte « Heures creuses / heures pleines »
 *   type: custom:energie-maison-hc-card
 *   title: Heures creuses     (facultatif)
 *   entity: sensor.energie_maison_periode_tarifaire   (facultatif)
 */
const toMin = (hhmm) => {
  const [h, m] = String(hhmm).split(":").map(Number);
  return (h * 60 + m) % 1440;
};
const hhmm = (min) => `${String(Math.floor(min / 60) % 24).padStart(2, "0")}:${String(min % 60).padStart(2, "0")}`;
const dur = (min) => {
  const h = Math.floor(min / 60), m = min % 60;
  return m ? `${h} h ${String(m).padStart(2, "0")}` : `${h} h`;
};

// Plages HC fusionnées -> segments [début, fin[ sur 0..1440 (une plage qui passe minuit est coupée en deux)
function segmentsOf(plages) {
  const segs = [];
  for (const p of plages) {
    const s = toMin(p.debut), len = p.minutes ?? ((toMin(p.fin) - s + 1440) % 1440 || 1440);
    const e = s + len;
    if (e <= 1440) segs.push([s, e]);
    else { segs.push([s, 1440]); segs.push([0, e - 1440]); }
  }
  return segs.sort((a, b) => a[0] - b[0]);
}

// Créneaux HP = complément des HC, présentés comme des plages (une plage peut passer minuit)
function complement(plages) {
  if (!plages.length) return [{ debut: "00:00", fin: "00:00", minutes: 1440 }];
  const sorted = [...plages].sort((a, b) => toMin(a.debut) - toMin(b.debut));
  const out = [];
  for (let i = 0; i < sorted.length; i++) {
    const start = toMin(sorted[i].fin);
    const end = toMin(sorted[(i + 1) % sorted.length].debut);
    const len = (end - start + 1440) % 1440;
    if (len > 0) out.push({ debut: hhmm(start), fin: hhmm(end), minutes: len });
  }
  return out.sort((a, b) => toMin(a.debut) - toMin(b.debut));
}

class EnergieMaisonHcCard extends HTMLElement {
  setConfig(config) {
    this._config = { entity: "sensor.energie_maison_periode_tarifaire", title: "Heures creuses", ...config };
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }
  static getStubConfig() {
    return { title: "Heures creuses" };
  }
  getCardSize() {
    return 4;
  }
  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }
  set hass(hass) {
    const st = hass.states[this._config.entity];
    const key = `${st?.state}|${st?.last_updated}|${hass.themes?.darkMode}`;
    this._hass = hass;
    if (key !== this._key) {
      this._key = key;
      this._render();
    }
  }
  connectedCallback() {
    this._timer = setInterval(() => this._render(), 30000); // compte à rebours + curseur
    if (!this._ro) this._ro = new ResizeObserver(() => {
      const w = this.shadowRoot?.querySelector(".bar")?.clientWidth;
      if (w && Math.abs(w - (this._w || 0)) > 4) { this._w = w; this._render(); }
    });
    this._ro.observe(this);
  }
  disconnectedCallback() {
    clearInterval(this._timer);
    this._ro?.disconnect();
  }

  _render() {
    if (!this.shadowRoot || !this._config) return;
    const dark = !!this._hass?.themes?.darkMode;
    const C = dark ? PALETTE.dark : PALETTE.light;
    const cHc = C.electricite_hc, cHp = C.electricite_hp;
    const st = this._hass?.states[this._config.entity];
    let body;
    if (!this._hass) body = "";
    else if (!st || !st.attributes.plages) {
      body = `<div class="msg">Indiquez vos plages d'heures creuses dans les options de l'intégration Énergie Maison pour afficher leurs horaires.</div>`;
    } else {
      const a = st.attributes;
      const plages = a.plages || [];
      const hpSlots = complement(plages);
      const isHc = st.state === "Heures creuses";
      const now = new Date();
      const nowMin = now.getHours() * 60 + now.getMinutes();
      let left = "";
      if (a.prochain_changement) {
        const diff = Math.max(0, Math.round((new Date(a.prochain_changement) - now) / 60000));
        left = `jusqu'à ${a.jusqu_a} · encore ${dur(diff)}`;
      }
      const W = this._w || 480, H = 30, top = 4, barH = 22;
      const x = (m) => (m / 1440) * W;
      const segs = segmentsOf(plages);
      let rects = `<rect x="0" y="${top}" width="${W}" height="${barH}" rx="6" fill="${cHp}"/>`;
      for (const [s, e] of segs) {
        // 2 px de fond entre les couleurs, sauf aux extrémités de la frise
        const gl = s > 0 ? 1 : 0, gr = e < 1440 ? 1 : 0;
        const rx = s === 0 || e === 1440 ? 6 : 0;
        rects += `<rect x="${x(s) + gl}" y="${top}" width="${Math.max(0, x(e) - x(s) - gl - gr)}" height="${barH}" rx="${rx}" fill="${cHc}"/>`;
        if (s > 0) rects += `<rect x="${x(s) - 1}" y="${top}" width="2" height="${barH}" fill="var(--card-background-color, #fff)"/>`;
        if (e < 1440) rects += `<rect x="${x(e) - 1}" y="${top}" width="2" height="${barH}" fill="var(--card-background-color, #fff)"/>`;
      }
      const cx = x(nowMin);
      const marker = `<line x1="${cx}" x2="${cx}" y1="0" y2="${top + barH + 4}" stroke="var(--primary-text-color)" stroke-width="2"/>
        <circle cx="${cx}" cy="1.5" r="3" fill="var(--primary-text-color)"/>`;
      const ticks = [0, 6, 12, 18, 24].map((h) => {
        const anchor = h === 0 ? "start" : h === 24 ? "end" : "middle";
        return `<text x="${x(h * 60)}" y="${top + barH + 16}" class="axis" text-anchor="${anchor}">${h} h</text>`;
      }).join("");
      const totalHc = plages.reduce((s, p) => s + (p.minutes || 0), 0);
      const list = (slots, color, label) => `
        <div class="col">
          <div class="col-h"><i class="sw" style="background:${color}"></i>${label}</div>
          ${slots.map((p) => `<div class="slot ${this._inSlot(p, nowMin) ? "now" : ""}">
              <span class="t">${p.debut} → ${p.fin}</span><span class="d">${dur(p.minutes)}</span></div>`).join("")}
        </div>`;
      body = `
        <div class="hero">
          <div class="dot" style="background:${isHc ? cHc : cHp}">
            <ha-icon icon="${isHc ? "mdi:weather-night" : "mdi:white-balance-sunny"}"></ha-icon>
          </div>
          <div>
            <div class="state">${esc(st.state)}</div>
            <div class="sub">${esc(left)}${a.prochaine_periode ? ` · puis ${esc(a.prochaine_periode.toLowerCase())}` : ""}</div>
          </div>
        </div>
        <div class="bar">
          <svg viewBox="0 -2 ${W} ${H + 18}" width="100%" role="img"
            aria-label="Journée de 0 h à 24 h : heures creuses ${plages.map((p) => `${p.debut}-${p.fin}`).join(", ")}">
            ${rects}${marker}${ticks}
          </svg>
        </div>
        <div class="cols">
          ${list(plages, cHc, "Heures creuses")}
          ${list(hpSlots, cHp, "Heures pleines")}
        </div>
        <div class="foot">${dur(totalHc)} d'heures creuses par jour${a.source ? ` · plages : ${esc(a.source)}` : ""}</div>`;
    }
    this.shadowRoot.innerHTML = `<style>${HC_STYLE}</style>
      <ha-card>${this._config.title ? `<div class="head">${esc(this._config.title)}</div>` : ""}
      <div class="content">${body}</div></ha-card>`;
  }

  _inSlot(p, nowMin) {
    const s = toMin(p.debut), len = p.minutes;
    return ((nowMin - s + 1440) % 1440) < len;
  }
}

const HC_STYLE = `
  .head { padding: 16px 16px 0; font-size: 1.25em; font-weight: 500; color: var(--primary-text-color); }
  .content { padding: 12px 16px 16px; color: var(--primary-text-color); }
  .msg { color: var(--secondary-text-color); padding: 8px 0; }
  .hero { display: flex; align-items: center; gap: 12px; }
  .dot { width: 40px; height: 40px; border-radius: 50%; display: flex; align-items: center; justify-content: center; color: #fff; flex: none; }
  .dot ha-icon { --mdc-icon-size: 22px; }
  .state { font-size: 1.4em; font-weight: 600; line-height: 1.2; }
  .sub { color: var(--secondary-text-color); font-size: 0.9em; }
  .bar { margin: 14px 0 6px; }
  svg { display: block; overflow: visible; }
  .axis { fill: var(--secondary-text-color); font-size: 11px; }
  .cols { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-top: 8px; }
  .col-h { font-size: 0.85em; color: var(--secondary-text-color); margin-bottom: 4px; }
  .sw { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 6px; vertical-align: -1px; }
  .slot { display: flex; justify-content: space-between; padding: 4px 6px; border-radius: 6px; font-variant-numeric: tabular-nums; }
  .slot .d { color: var(--secondary-text-color); font-size: 0.9em; }
  .slot.now { background: var(--secondary-background-color, rgba(127,127,127,.12)); font-weight: 500; }
  .foot { margin-top: 10px; font-size: 0.8em; color: var(--secondary-text-color); }
`;

if (!customElements.get("energie-maison-hc-card")) {
  customElements.define("energie-maison-hc-card", EnergieMaisonHcCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "energie-maison-hc-card",
    name: "Énergie Maison – Heures creuses",
    description: "Horaires des heures creuses et pleines, période en cours et frise de la journée.",
  });
}
