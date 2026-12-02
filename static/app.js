'use strict';

/* Deux vues : #/nouvelles (offres fraîches, grille + actions) et
   #/candidatures (pipeline en colonnes, glisser-déposer). */

const LABELS = {
  new: 'Nouveau', shortlist: 'À postuler', applied: 'Postulé',
  interview: 'Entretien', rejected: 'Refusé', offer: 'Offre'
};
const PIPELINE = ['shortlist', 'applied', 'interview', 'rejected', 'offer'];
/* Colonnes dont les annonces sont sondées : une candidature déjà envoyée n'a
   plus besoin d'être en ligne, inutile de la vérifier. */
const LIVENESS_COLS = ['shortlist'];

const state = {
  offers: [], stats: null, sites: [], q: '',
  view: 'new', openId: null, logTimer: null, boardTimer: null,
  offerId: null, offerTimer: null, tabs: [], lastView: '#/nouvelles',
  showGone: false,   // les annonces marquées « disparue » sont masquées par défaut
  // ordre de la vue Nouvelles : 'score' (défaut) ou 'date' d'arrivée
  newSort: (localStorage.getItem('jobhunter.newSort') === 'date' ? 'date' : 'score'),
  alive: null        // lot de vérification en cours : { status, startedAt, since, ingested }
};

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function toast(msg, ms = 2600) {
  const t = $('#toast');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove('show'), ms);
}

function fmtDate(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  return isNaN(d) ? '' : d.toLocaleDateString('fr-FR', { day: '2-digit', month: 'short' });
}

function ago(iso) {
  if (!iso) return '';
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (isNaN(s)) return '';
  if (s < 90) return 'à l’instant';
  if (s < 3600) return 'il y a ' + Math.round(s / 60) + ' min';
  if (s < 86400) return 'il y a ' + Math.round(s / 3600) + ' h';
  if (s < 604800) return 'il y a ' + Math.round(s / 86400) + ' j';
  return fmtDate(iso);
}

function scoreHtml(s) {
  if (s === null || s === undefined) return '<span class="score none">—</span>';
  const k = s >= 75 ? 'hi' : s >= 60 ? 'mid' : 'lo';
  return `<span class="score ${k}">${s}</span>`;
}

/* Ce que le run a produit : un run peut n'avoir fait que le CV. */
function docsLabel(files) {
  const f = files || {};
  const parts = [];
  if (f.cv_pdf || f.cv_docx) parts.push('CV');
  if (f.lm_pdf || f.lm_docx) parts.push('Lettre');
  return parts.join(' + ');
}

function runChip(o) {
  const r = o.run;
  if (r && (r.state === 'running' || r.state === 'queued')) {
    return `<span class="running"><span class="dot"></span>${r.state === 'queued' ? 'en file' : 'génération'}</span>`;
  }
  if (r && r.state === 'failed') return '<span class="running" style="color:var(--bad)">échec</span>';
  if (r && r.state === 'interrupted') return '<span class="running" style="color:var(--warn)">interrompu</span>';
  const label = r && r.files ? docsLabel(r.files) : '';
  if (label) return `<span class="docs">${label}</span>`;
  return '';
}

function shortList(str, n = 4) {
  return (str || []).slice(0, n);
}

/* ---------------- lien de candidature ---------------- */

const APPLY_KIND = { site: "site de l’entreprise", ats: 'ATS', board: 'job board', manual: 'saisi à la main' };
const APPLY_CONF = { high: 'confiance élevée', medium: 'confiance moyenne', low: 'confiance faible' };
const FT_LABELS = {
  idle: 'pas de démarche demandée',
  queued: 'en file',
  awaiting_go: 'question posée sur Telegram, en attente de ta réponse',
  filling: 'agent au travail — approuve la connexion sur ton téléphone',
  done: 'trois démarches créées',
  partial: 'créées en partie',
  declined: 'refusé par toi',
  expired: 'expiré — pas de réponse dans les 30 minutes',
  blocked: 'impossible : bot Telegram non configuré',
  failed: 'échec',
};

function applyBusy(o) {
  return !!(o.apply && (o.apply.state === 'queued' || o.apply.state === 'running'));
}

function applyButton(o, cls) {
  if (!o.apply || !o.apply.url) return '';
  return `<a class="btn ${cls || ''} apply" href="${esc(o.apply.url)}" target="_blank"
             rel="noopener" data-act="link" draggable="false"
             title="${esc(o.apply.note || 'Lien de candidature')}">Postuler ↗</a>`;
}

function applyHint(o) {
  if (applyBusy(o)) return '<span class="running"><span class="dot"></span>recherche du lien…</span>';
  if (!o.apply || !o.apply.url) return '';
  return `<span class="apply-meta">${esc(APPLY_KIND[o.apply.kind] || '')}${
    APPLY_CONF[o.apply.confidence] ? ' · ' + esc(APPLY_CONF[o.apply.confidence]) : ''}</span>`;
}

/* ---------------- onglets internes (fiches d'offres) ---------------- */

const TABS_KEY = 'jobhunter.tabs';
const TABS_MAX = 8;

function loadTabs() {
  try {
    const raw = JSON.parse(localStorage.getItem(TABS_KEY) || '[]');
    if (!Array.isArray(raw)) return [];
    return raw
      .filter((t) => t && Number.isFinite(Number(t.id)))
      .map((t) => ({ id: Number(t.id), title: String(t.title || '') }))
      .slice(0, TABS_MAX);
  } catch (_) { return []; }
}

function saveTabs() {
  try { localStorage.setItem(TABS_KEY, JSON.stringify(state.tabs)); } catch (_) { /* mode privé */ }
}

function ensureTab(id, title) {
  let tab = state.tabs.find((t) => t.id === id);
  if (!tab) {
    tab = { id, title: title || 'Offre #' + id };
    state.tabs.unshift(tab);
    if (state.tabs.length > TABS_MAX) state.tabs.length = TABS_MAX;
    saveTabs();
  } else if (title && tab.title !== title) {
    tab.title = title;
    saveTabs();
  }
  return tab;
}

function closeTab(id) {
  const wasActive = state.view === 'offer' && state.offerId === id;
  state.tabs = state.tabs.filter((t) => t.id !== id);
  saveTabs();
  renderTabs();
  if (wasActive) location.hash = state.lastView || '#/nouvelles';
}

function renderTabs() {
  const el = $('#tabbar');
  if (!el) return;
  el.innerHTML = state.tabs.map((t) => `
    <a class="tab ${state.view === 'offer' && state.offerId === t.id ? 'active' : ''}"
       href="#/offre/${t.id}" title="${esc(t.title)}" data-tab="${t.id}">
      <span class="t">${esc(t.title)}</span>
      <span class="x" data-close="${t.id}" role="button" tabindex="0"
            aria-label="fermer l’onglet" title="fermer">×</span>
    </a>`).join('');
  el.querySelectorAll('[data-close]').forEach((x) => {
    x.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      closeTab(Number(x.dataset.close));
    });
  });
}

/* ---------------- routing ---------------- */

function route() {
  const h = location.hash.replace(/^#\/?/, '');
  const deep = h.match(/^offre\/(\d+)/);
  if (deep) {
    state.view = 'offer';
    state.offerId = Number(deep[1]);
    ensureTab(state.offerId);
    window.scrollTo(0, 0);
  } else {
    state.view = h.startsWith('candidatures') ? 'pipeline' : 'new';
    state.offerId = null;
    state.lastView = state.view === 'pipeline' ? '#/candidatures' : '#/nouvelles';
  }
  if (!location.hash) history.replaceState(null, '', '#/nouvelles');
  document.querySelectorAll('#nav a').forEach((a) =>
    a.classList.toggle('active', a.dataset.view === state.view));
  $('#viewNew').hidden = state.view !== 'new';
  $('#viewPipeline').hidden = state.view !== 'pipeline';
  $('#viewOffer').hidden = state.view !== 'offer';
  renderTabs();
  if (state.view === 'offer') {
    openOffer(state.offerId);
  } else {
    stopOffer();
    render();
  }
}

window.addEventListener('hashchange', route);

/* ---------------- data ---------------- */

async function load(quiet) {
  try {
    const r = await fetch('/api/board');
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const d = await r.json();
    state.offers = d.offers;
    state.stats = d.stats;
    render();
    schedule(activeRun());
  } catch (e) {
    if (!quiet) toast('Hub injoignable : ' + e.message, 4000);
  }
}

async function loadSites() {
  try {
    const r = await fetch('/api/sites');
    state.sites = await r.json();
  } catch (_) { state.sites = []; }
  renderSources();
}

function activeRun() {
  return state.offers.find((o) => (o.run && (o.run.state === 'running' || o.run.state === 'queued'))
    || applyBusy(o));
}

function schedule(active) {
  clearTimeout(state.boardTimer);
  state.boardTimer = setTimeout(() => load(true), active ? 4000 : 20000);
}

function matches(o) {
  if (!state.q) return true;
  const q = state.q.toLowerCase();
  return [o.title, o.company, o.location, o.contract, (o.matched || []).join(' ')]
    .join(' ').toLowerCase().includes(q);
}

/* ---------------- render ---------------- */

function renderSources() {
  const el = $('#sources');
  if (!el) return;
  el.innerHTML = state.sites.map((s) => `
    <a class="source" href="${esc(s.url)}" target="_blank" rel="noopener" title="Chercher sur ${esc(s.name)}">
      <span class="sq" style="background:${esc(s.color || '#b98cf0')}">${esc(s.short || s.name[0])}</span>
      ${esc(s.name)}<span class="ext">↗</span>
    </a>`).join('');
}

function renderStats() {
  const s = state.stats || { by_status: {} };
  /* Le compteur de l'onglet annonce ce qui est réellement affichable : les
     périmées (mortes ou trop vieilles) sont masquées et ne gonflent plus le
     badge. Repli sur les stats serveur tant que le board n'est pas chargé. */
  const all = Array.isArray(state.offers) ? state.offers : [];
  const n = all.length
    ? all.filter((o) => o.status === 'new' && !isExpired(o)).length
    : (s.by_status.new || 0);
  const badge = $('#badgeNew');
  badge.textContent = n;
  badge.classList.toggle('zero', n === 0);

  $('#stats').innerHTML = [
    ['à postuler', s.by_status.shortlist || 0, 'hot'],
    ['postulé', s.by_status.applied || 0, ''],
    ['entretien', s.by_status.interview || 0, ''],
    ['refus', s.by_status.rejected || 0, ''],
  ].map(([l, v, k]) => `<div class="stat ${k}">${l} <b>${v}</b></div>`).join('');
}

function render() {
  renderStats();
  if (state.view === 'new') renderNew(); else renderPipeline();
}

/* Résultat de « Rafraîchir + vérifier » : une seule puce, rien si l'annonce répond. */
function aliveChip(o) {
  if (o.url_state === 'gone') {
    return '<div class="chips"><span class="chip gap" title="l\'annonce ne répond plus">disparue</span></div>';
  }
  if (o.url_state === 'closed') {
    return '<div class="chips"><span class="chip gap" title="la page existe encore mais les candidatures sont fermées">candidatures closes</span></div>';
  }
  if (o.url_state === 'unknown') {
    return '<div class="chips"><span class="chip" title="le site refuse la vérification">non vérifiable</span></div>';
  }
  return '';
}

/* Périmée : disparue (404, redirection d'expiration), en ligne sans candidatures,
   ou trop vieille pour valoir une candidature. Dans tous les cas, plus rien à
   postuler — masquée par défaut, jamais supprimée. */
const EXPIRY_DAYS = 30;   // au-delà, une annonce « nouvelle » n'intéresse plus Paul
function ageDays(o) {
  if (!o.found_at) return 0;
  const t = new Date(o.found_at).getTime();
  return Number.isFinite(t) ? (Date.now() - t) / 86400000 : 0;
}
function isExpired(o) {
  return o.url_state === 'gone' || o.url_state === 'closed'
    || ageDays(o) > EXPIRY_DAYS;
}

/* Menu « Adapter » : une seule entrée visible, les choix dans un <details>.
   Les options viennent du serveur (o.tailor) : la recherche n'apparaît que si
   elle n'a jamais été faite, la lettre seule que si elle existe déjà. */
function adaptControl(o, primary) {
  const busy = o.run && (o.run.state === 'running' || o.run.state === 'queued');
  const t = o.tailor || {};
  const opts = (t.options && t.options.length) ? t.options
    : [{ key: 'both', label: 'CV + lettre', cv: true, letter: true, research: false }];
  const items = opts.map((it) => `
      <button class="adapt-item" data-tailor="cv:${it.cv ? 1 : 0};letter:${it.letter ? 1 : 0};research:${it.research ? 1 : 0}">
        ${esc(it.label)}
      </button>`).join('');
  const cls = primary ? 'btn primary' : 'btn small';
  return `<details class="adapt" data-id="${o.id}">
      <summary class="${cls}"${busy ? ' aria-disabled="true"' : ''}>
        ${busy ? 'en cours…' : '⚡ Adapter'}
      </summary>
      <div class="adapt-menu">${items}
        ${t.research_done ? `<div class="adapt-note">recherche entreprise déjà faite${t.has_cv ? '' : ''}</div>`
          : '<div class="adapt-note">aucune recherche entreprise : elle sera faite en même temps que la lettre</div>'}
      </div>
    </details>`;
}

function wireAdapt(root, id) {
  if (!root) return;
  root.querySelectorAll('.adapt-item').forEach((b) => {
    b.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      const m = /cv:(\d);letter:(\d);research:(\d)/.exec(b.dataset.tailor || '');
      if (!m) return;
      const det = b.closest('details');
      if (det) det.open = false;
      tailor(id, { cv: m[1] === '1', letter: m[2] === '1', research: m[3] === '1' });
    };
  });
}

function cardNew(o) {
  const gaps = shortList(o.gaps, 3).map((g) => `<span class="chip gap">${esc(g)}</span>`).join('');
  const chips = shortList(o.matched, 4).map((m) => `<span class="chip">${esc(m)}</span>`).join('');
  const busy = o.run && (o.run.state === 'running' || o.run.state === 'queued');
  return `
  <article class="card" data-id="${o.id}">
    <div class="card-top">
      ${scoreHtml(o.score)}
      ${runChip(o)}
      <span class="src">${esc(o.source || '')}</span>
    </div>
    <h3 title="${esc(o.title)}">${esc(o.title)}</h3>
    <div class="company">${esc(o.company || '—')}${o.location ? ' · ' + esc(o.location) : ''}</div>
    ${o.contract ? `<div class="meta">${esc(o.contract)}</div>` : ''}
    ${aliveChip(o)}
    ${chips || gaps ? `<div class="chips">${chips}${gaps}</div>` : ''}
    <div class="card-actions">
      ${adaptControl(o, false)}
      <button class="btn small keep" data-act="keep" title="Garder pour postuler">✓</button>
      <button class="btn small drop" data-act="drop" title="Supprimer l’offre">✕</button>
      <span class="spacer"></span>
      ${o.url ? `<a class="btn small ghost" href="${esc(o.url)}" target="_blank" rel="noopener"
                  data-act="link">offre ↗</a>` : ''}
    </div>
  </article>`;
}

function cardPipe(o) {
  const r = o.run;
  const doc = r && r.files && docsLabel(r.files)
    ? `<span class="docs">${docsLabel(r.files)}</span>` : runChip(o);
  return `
  <article class="card" draggable="true" data-id="${o.id}">
    <div class="card-top">
      ${scoreHtml(o.score)}
      ${doc}
      <span class="src">${esc(o.source || '')}</span>
    </div>
    <h3 title="${esc(o.title)}">${esc(o.title)}</h3>
    <div class="company">${esc(o.company || '—')}${o.location ? ' · ' + esc(o.location) : ''}</div>
    ${o.contract ? `<div class="meta">${esc(o.contract)}</div>` : ''}
    ${o.status === 'shortlist' ? aliveChip(o) : ''}
    <div class="card-foot">
      <span class="when">${o.status === 'applied' && o.applied_at
        ? 'postulé ' + fmtDate(o.applied_at) : 'trouvée ' + fmtDate(o.found_at)}</span>
      <span class="spacer"></span>
      ${applyBusy(o) ? '<span class="running"><span class="dot"></span>lien…</span>' : applyButton(o, 'small')}
    </div>
  </article>`;
}

/* Ordre de la vue Nouvelles. Tri purement client : aucune requête, aucune
   écriture. Un run d'ingestion pose le même found_at à la seconde près pour
   toutes ses annonces, d'où le départage par score puis par id — sans lui
   l'ordre changerait d'un rendu à l'autre. */
const NEW_SORT_LABELS = { score: 'score', date: 'date d’arrivée' };
function foundMs(o) {
  const t = Date.parse(o.found_at || '');
  return Number.isFinite(t) ? t : 0;
}
function sortNewOffers(items, mode) {
  const byScore = (a, b) => (b.score == null ? -1 : b.score) - (a.score == null ? -1 : a.score);
  const byDate = (a, b) => foundMs(b) - foundMs(a);
  const byId = (a, b) => b.id - a.id;
  const cmp = mode === 'date'
    ? (a, b) => byDate(a, b) || byScore(a, b) || byId(a, b)
    : (a, b) => byScore(a, b) || byDate(a, b) || byId(a, b);
  return items.slice().sort(cmp);
}

function renderNew() {
  const all = state.offers.filter((o) => o.status === 'new' && matches(o));
  const expired = all.filter(isExpired);
  const items = sortNewOffers(
    state.showGone ? all : all.filter((o) => !isExpired(o)), state.newSort);
  const el = $('#gridNew');
  $('#sortNew').value = state.newSort;

  // Le basculement n'apparaît que s'il y a quelque chose à révéler.
  const toggle = $('#toggleGone');
  toggle.hidden = expired.length === 0;
  toggle.textContent = state.showGone
    ? 'masquer les expirées'
    : `afficher les expirées (${expired.length})`;

  const hidden = state.showGone ? 0 : expired.length;
  const plural = (n) => (n > 1 ? 's' : '');
  $('#newHint').textContent = items.length
    ? `${items.length} offre${items.length > 1 ? 's' : ''} · triées par `
      + (NEW_SORT_LABELS[state.newSort] || 'score')
      + (hidden ? ` · ${hidden} expirée${plural(hidden)} masquée${plural(hidden)}` : '')
    : (hidden
        ? `aucune annonce vivante · ${hidden} expirée${plural(hidden)} masquée${plural(hidden)}`
        : 'rien de neuf pour l’instant');
  el.innerHTML = items.length ? items.map(cardNew).join('')
    : `<div class="empty big" style="grid-column:1/-1">
         <b>${hidden ? 'Plus aucune annonce en ligne.' : 'Aucune nouvelle offre.'}</b><br>
         ${hidden
           ? 'Les annonces qui restent ne sont plus ouvertes — « afficher les expirées » les montre.'
           : `Le cron de 9h remplit cette page tout seul, ou cherche à la main
         sur les job boards ci-dessus puis « + Offre ».`}
       </div>`;

  el.querySelectorAll('.card').forEach((c) => {
    const id = Number(c.dataset.id);
    c.addEventListener('click', (e) => {
      if (e.target.closest('.adapt')) { e.stopPropagation(); return; }
      const act = e.target.closest('[data-act]');
      if (act) {
        e.stopPropagation();
        const a = act.dataset.act;

        if (a === 'keep') return move(id, 'shortlist', 'Ajoutée au suivi → À postuler');
        if (a === 'drop') return deleteOffer(id);
        return; // link : laisser le navigateur suivre
      }
      openDrawer(id);
    });
  });
}

/* Bouton « vérifier » d'une colonne (voir LIVENESS_COLS). */
function colCheckBtn(st) {
  if (!LIVENESS_COLS.includes(st)) return '';
  const busy = !!state.alive && state.alive.status === st;
  // Libellé court : l'entête de colonne fait 215 px, « ↻ vérifier » le faisait
  // passer à deux lignes avec le compteur.
  const label = busy ? 'vérifie…' : 'vérifier';
  return `<button class="btn small ghost check" data-check="${st}" data-label="vérifier"
            title="Vérifier que chaque annonce de cette colonne répond encore"
            ${busy ? 'disabled' : ''}>${label}</button>`;
}

function renderPipeline() {
  const board = $('#board');
  board.innerHTML = PIPELINE.map((st) => {
    const list = state.offers.filter((o) => o.status === st && matches(o));
    return `
    <section class="col" data-status="${st}">
      <div class="col-head"><h2>${LABELS[st]}</h2><span class="count">${list.length}</span>${colCheckBtn(st)}</div>
      <div class="col-body" data-status="${st}">
        ${list.length ? list.map(cardPipe).join('') : '<div class="empty">—</div>'}
      </div>
    </section>`;
  }).join('');

  board.querySelectorAll('[data-check]').forEach((b) => {
    b.addEventListener('click', (e) => {
      e.stopPropagation();
      runAliveCheck(b.dataset.check, b);
    });
  });

  board.querySelectorAll('.card').forEach((el) => {
    el.addEventListener('click', (e) => {
      if (e.target.closest('[data-act]')) return; // lien « Postuler » : ne pas ouvrir le tiroir
      openDrawer(Number(el.dataset.id));
    });
    el.addEventListener('dragstart', (e) => {
      e.dataTransfer.setData('text/plain', el.dataset.id);
      el.classList.add('dragging');
    });
    el.addEventListener('dragend', () => el.classList.remove('dragging'));
  });

  board.querySelectorAll('.col').forEach((col) => {
    const st = col.dataset.status;
    col.addEventListener('dragover', (e) => { e.preventDefault(); col.classList.add('drag-over'); });
    col.addEventListener('dragleave', () => col.classList.remove('drag-over'));
    col.addEventListener('drop', async (e) => {
      e.preventDefault();
      col.classList.remove('drag-over');
      const id = Number(e.dataTransfer.getData('text/plain'));
      if (id) await move(id, st);
    });
  });
}

async function move(id, status, msg) {
  const o = state.offers.find((x) => x.id === id);
  if (!o || o.status === status) return;
  o.status = status;
  render();
  const r = await fetch('/api/offers/' + id, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ status })
  });
  if (!r.ok) toast('Changement de statut échoué');
  else if (msg) toast(msg);
  load(true);
}

/* La croix des « Nouvelles offres » supprime : une offre qu'on ne veut pas
   n'est pas un refus (la colonne Refusé = candidature qui n'a pas abouti). */
async function deleteOffer(id) {
  const o = state.offers.find((x) => x.id === id);
  if (!o) return;
  const ok = confirm('Supprimer « ' + o.title + ' » du hub ?\n\n'
    + 'Elle disparaît et ne sera plus réimportée par le cron.\n'
    + 'Pour noter un refus, passez-la dans le suivi puis glissez-la en Refusé.');
  if (!ok) return;
  const r = await fetch('/api/offers/' + id, { method: 'DELETE' });
  if (!r.ok) { toast('Suppression impossible'); return; }
  state.offers = state.offers.filter((x) => x.id !== id);
  if (state.openId === id) closeDrawer();
  render();
  toast('Offre supprimée');
  load(true);
}

/* ---------------- drawer ---------------- */

async function openDrawer(id) {
  state.openId = id;
  $('#drawerWrap').classList.add('open');
  $('#dBody').innerHTML = '<div class="empty">chargement…</div>';
  await refreshDrawer();
}

function closeDrawer() {
  state.openId = null;
  $('#drawerWrap').classList.remove('open');
  clearTimeout(state.logTimer);
}

async function refreshDrawer() {
  if (!state.openId) return;
  const id = state.openId;
  const r = await fetch('/api/offers/' + id);
  if (!r.ok) return;
  const o = await r.json();
  if (state.openId !== id) return;
  renderDrawer(o);
  const run = o.run;
  clearTimeout(state.logTimer);
  if (run && (run.state === 'running' || run.state === 'queued')) {
    state.logTimer = setTimeout(() => { pollLog(run.id); refreshDrawer(); }, 4000);
  }
}

function renderDrawer(o) {
  const busy = o.run && (o.run.state === 'running' || o.run.state === 'queued');
  $('#dTitle').textContent = o.title;
  $('#dExpand').href = '#/offre/' + o.id;
  $('#dSub').innerHTML = `${esc(o.company || '—')}${o.location ? ' · ' + esc(o.location) : ''}
     ${o.score != null ? ' · match ' + o.score + '/100' : ''}`;

  const opts = Object.keys(LABELS).map((s) =>
    `<option value="${s}" ${o.status === s ? 'selected' : ''}>${LABELS[s]}</option>`).join('');

  const run = o.run;
  let runHtml = '';
  if (run) {
    const st = run.state;
    const label = st === 'queued' ? 'en file d’attente' :
      st === 'running' ? `en cours depuis ${ago(run.started_at).replace('il y a ', '')}` :
      st === 'done' ? `terminé ${ago(run.finished_at)}` :
      st === 'interrupted' ? `interrompu ${ago(run.finished_at)} (relançable)` : `échec ${ago(run.finished_at)}`;
    const files = ['cv_pdf', 'lm_pdf', 'cv_docx', 'lm_docx']
      .filter((k) => run.files && run.files[k])
      .map((k) => {
        const name = { cv_pdf: 'CV (PDF)', lm_pdf: 'Lettre (PDF)', cv_docx: 'CV (DOCX)', lm_docx: 'Lettre (DOCX)' }[k];
        return `<a class="btn small" href="/api/offers/${o.id}/doc/${k}"
                   data-download="${esc((run.files || {})[k] || '')}">${name}</a>`;
      }).join('');
    const m = run.manifest || {};
    const summary = m.company_summary
      ? `<p style="font-size:12.5px;color:var(--muted);margin:12px 0 0;line-height:1.6">${esc(m.company_summary)}</p>` : '';
    const adapted = (m.adapted || []).length
      ? `<div class="chips" style="margin-top:10px">${m.adapted.map((a) => `<span class="chip">${esc(a)}</span>`).join('')}</div>` : '';
    runHtml = `
      <div class="runbox" style="margin-top:11px">
        <div class="state">
          ${busy ? '<span class="dot" style="color:var(--warn)"></span>' : ''}
          <span>Run #${run.id} — ${esc(label)}</span>
        </div>
        ${run.error ? `<div style="color:var(--bad);font-size:12px;margin-top:7px">${esc(run.error)}</div>` : ''}
        ${files ? `<div class="files" style="margin-top:11px">${files}</div>` : ''}
        ${summary}${adapted}
        ${busy ? '<pre class="logs" id="logs">chargement du log…</pre>'
               : `<div style="margin-top:11px"><button class="btn small ghost" onclick="toggleLog(${run.id})">voir le log</button></div>
                  <pre class="logs" id="logs" style="display:none"></pre>`}
      </div>`;
  }

  const tl = (o.events || []).map((e) => `
    <div class="tl"><span class="b ${e.kind === 'documents_ready' || e.kind === 'status' ? 'on' : ''}"></span>
      <div>${esc(e.message || e.kind)}<div class="d">${esc(e.kind)} · ${new Date(e.at).toLocaleString('fr-FR')}</div></div>
    </div>`).join('');

  $('#dBody').innerHTML = `
    <div>
      <p class="sect-title">Statut</p>
      <select id="dStatus">${opts}</select>
    </div>
    <div>
      <p class="sect-title">Adaptation</p>
      <div class="files">
        ${adaptControl(o, true)}
        ${applyButton(o)}
        ${o.url ? `<a class="btn" href="${esc(o.url)}" target="_blank" rel="noopener">offre ↗</a>` : ''}
      </div>
      <div class="apply-line">${applyHint(o)}</div>
      ${(!o.apply || !o.apply.url) && !applyBusy(o)
        ? '<div style="margin-top:8px"><button class="btn small ghost" id="dHunt">chercher le lien de candidature</button></div>'
        : ''}
      ${runHtml}
    </div>
    <div>
      <p class="sect-title">Détails</p>
      <dl class="kv">
        <dt>Entreprise</dt><dd>${esc(o.company || '—')}</dd>
        <dt>Lieu</dt><dd>${esc(o.location || '—')}</dd>
        <dt>Contrat</dt><dd>${esc(o.contract || '—')}</dd>
        <dt>Trouvée le</dt><dd>${esc(fmtDate(o.found_at))} · ${esc(o.source || '')}</dd>
        <dt>Postulé le</dt><dd>${o.applied_at ? esc(fmtDate(o.applied_at)) : '—'}</dd>
      </dl>
    </div>
    <div>
      <p class="sect-title">Notes</p>
      <textarea id="dNotes" placeholder="contact, salaire, relance prévue…">${esc(o.notes || '')}</textarea>
    </div>
    <div>
      <p class="sect-title">Description de l’offre</p>
      <div class="desc">${esc(o.description || 'aucune description enregistrée')}</div>
    </div>
    <div>
      <p class="sect-title">Historique</p>
      <div class="timeline">${tl || '<div class="empty">—</div>'}</div>
    </div>
    <div>
      <button class="btn small ghost" id="dDelete" style="color:var(--bad)">supprimer cette offre</button>
    </div>`;

  $('#dStatus').onchange = async (e) => {
    await fetch('/api/offers/' + o.id, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: e.target.value })
    });
    load(true); refreshDrawer();
  };
  $('#dNotes').onblur = async (e) => {
    await fetch('/api/offers/' + o.id, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ notes: e.target.value })
    });
    toast('Note enregistrée');
  };
  wireAdapt($('#dBody'), o.id);
  if ($('#dHunt')) $('#dHunt').onclick = () => hunt(o.id);
  $('#dDelete').onclick = async () => {
    if (!confirm('Supprimer « ' + o.title + ' » du hub ?\n\nElle ne sera plus réimportée par le cron. Pour la récupérer, il faudra la rajouter à la main.')) return;
    await fetch('/api/offers/' + o.id, { method: 'DELETE' });
    closeDrawer(); load(true); toast('Offre supprimée');
  };
}

async function hunt(id) {
  const r = await fetch(`/api/offers/${id}/apply-link`, { method: 'POST' });
  if (!r.ok) { toast('Recherche du lien impossible'); return; }
  const d = await r.json();
  toast(d.apply_state === 'queued' ? 'Recherche du lien de candidature lancée' : 'Recherche déjà en cours');
  load(true);
  if (state.openId === id) refreshDrawer();
  if (state.view === 'offer' && state.offerId === id) fetchOffer(id);
}

async function tailor(id, choice) {
  const c = choice || { cv: true, letter: true, research: false };
  const what = [c.cv ? 'le CV' : null, c.letter ? 'la lettre' : null,
                c.research ? 'la recherche entreprise' : null].filter(Boolean).join(' + ');
  const extra = c.research ? '\n\nL’agent commence par la recherche de l’entreprise (web).' : '';
  if (!confirm(`Adapter ${what} ?\n\nLe run travaille en arrière-plan, les fichiers arrivent dans la fiche de l’offre.${extra}`)) return;
  const r = await fetch(`/api/offers/${id}/tailor`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(c)
  });
  if (!r.ok) {
    let msg = 'Lancement impossible';
    try { const d = await r.json(); if (d.detail) msg = d.detail; } catch (_) { }
    toast(msg);
    return;
  }
  toast('Run lancé — tu peux fermer cette fenêtre, le hub continue.');
  refreshDrawer(); load(true);
}

async function pollLog(runId, elId) {
  const el = document.getElementById(elId || 'logs');
  if (!el || el.offsetParent === null) return;
  try {
    const r = await fetch(`/api/runs/${runId}/log?lines=40`);
    const d = await r.json();
    el.textContent = (d.lines || []).join('\n') || '(en attente de sortie)';
    el.scrollTop = el.scrollHeight;
  } catch (_) { /* silencieux */ }
}

async function toggleLog(runId, elId) {
  const el = document.getElementById(elId || 'logs');
  if (!el) return;
  el.style.display = '';
  const r = await fetch(`/api/runs/${runId}/log?lines=200`);
  const d = await r.json();
  el.textContent = (d.lines || []).join('\n') || '(log vide)';
}

/* ---------------- fiche d'une offre (onglet dédié) ---------------- */

/* Markdown minimal et sûr : on échappe d'abord, on ne reconnaît ensuite que
   les formes utilisées par le dossier entreprise (#, ##, listes, gras, liens).
   Aucune balise brute venue du fichier ne peut donc s'exécuter. */
function inlineMd(s) {
  return s
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener">$1</a>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
}

function md(text) {
  const lines = esc(text || '').split(/\r?\n/);
  const out = [];
  let para = [], list = null, items = [], gap = false;
  const closeP = () => {
    if (para.length) { out.push('<p>' + inlineMd(para.join(' ')) + '</p>'); para = []; }
  };
  const closeL = () => {
    if (list) {
      out.push(`<${list}>` + items.map((t) => '<li>' + inlineMd(t) + '</li>').join('') + `</${list}>`);
      list = null; items = [];
    }
  };
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) { closeP(); gap = true; continue; }
    const head = line.match(/^(#{1,6})\s+(.*)$/);
    if (head) {
      closeP(); closeL(); gap = false;
      const tag = head[1].length <= 2 ? 'h2' : 'h3';
      out.push(`<${tag}>${inlineMd(head[2])}</${tag}>`);
      continue;
    }
    if (/^(-{3,}|\*{3,})$/.test(line)) { closeP(); closeL(); gap = false; out.push('<hr>'); continue; }
    const ul = line.match(/^[-*]\s+(.*)$/);
    const ol = line.match(/^\d+\.\s+(.*)$/);
    if (ul || ol) {
      closeP();
      const kind = ul ? 'ul' : 'ol';
      if (list && list !== kind) closeL();
      list = kind;
      items.push((ul || ol)[1]);
      gap = false;
      continue;
    }
    if (line.startsWith('&gt;')) {
      closeP(); closeL(); gap = false;
      out.push('<blockquote>' + inlineMd(line.slice(4).trim()) + '</blockquote>');
      continue;
    }
    // retour à la ligne dans une puce : markdown le rend comme un espace
    if (list && !gap) { items[items.length - 1] += ' ' + line; continue; }
    closeL();
    gap = false;
    para.push(line);
  }
  closeP(); closeL();
  return out.join('');
}

function fmtSize(n) {
  if (!n) return '';
  return n >= 1048576 ? (n / 1048576).toFixed(1).replace('.', ',') + ' Mo'
    : Math.max(1, Math.round(n / 1024)) + ' Ko';
}

function stepsHtml(o) {
  const seq = ['new', 'shortlist', 'applied', 'interview', 'offer'];
  const i = seq.indexOf(o.status);
  return seq.map((s, k) => {
    const cls = o.status === 'rejected' ? 'step'
      : k === i ? 'step now' : i > k ? 'step done' : 'step';
    return `<span class="${cls}">${LABELS[s]}</span>`;
  }).join('') + (o.status === 'rejected' ? '<span class="step now bad">Refusé</span>' : '');
}

function ftPanel(o) {
  const ft = o.ft || { state: 'idle' };
  const busy = ft.state === 'queued' || ft.state === 'awaiting_go' || ft.state === 'filling';
  const withNote = ['declined', 'expired', 'failed', 'partial', 'blocked'].includes(ft.state);
  const note = withNote && ft.note
    ? `<p class="hint-line">${esc(ft.note.length > 220 ? ft.note.slice(0, 220) + '…' : ft.note)}</p>`
    : '';
  return `<div class="state"><span>${esc(FT_LABELS[ft.state] || ft.state)}</span></div>
    ${note}
    <button class="btn small ghost" id="oFt"${busy ? ' disabled' : ''}>${ft.state === 'done' ? 'refaire les démarches' : 'créer les démarches'}</button>`;
}

function applyPanel(o) {
  const a = o.apply || { state: 'idle' };
  let body = '';
  if (a.url) {
    body += `<a class="btn apply wide" href="${esc(a.url)}" target="_blank" rel="noopener">Postuler ↗</a>
      <div class="apply-line">${applyHint(o)}</div>
      ${a.note ? `<p class="hint-line" style="margin-top:8px">${esc(a.note)}</p>` : ''}`;
    if ((a.alternatives || []).length) {
      body += `<details class="alts"><summary>${a.alternatives.length} autre${a.alternatives.length > 1 ? 's' : ''} piste${a.alternatives.length > 1 ? 's' : ''}</summary>
        <ul class="md tight">${a.alternatives.map((x) => `<li><a href="${esc(x.url)}" target="_blank"
          rel="noopener">${esc(APPLY_KIND[x.kind] || 'lien')}</a>${x.note ? ' — ' + esc(x.note) : ''}</li>`).join('')}</ul></details>`;
    }
  } else if (applyBusy(o)) {
    body = `<div class="state"><span class="dot" style="color:var(--warn)"></span>
      <span>recherche du lien de candidature…</span></div>`;
  } else if (a.state === 'not_found') {
    body = `<p class="hint-line">${esc(a.note || 'Aucun lien de candidature vérifié trouvé.')} Colle le lien ci-dessous.</p>`;
  } else if (a.state === 'failed') {
    body = `<p class="hint-line">Recherche impossible : ${esc(a.note || 'erreur inconnue')}. Colle le lien ci-dessous.</p>`;
  } else {
    body = '<p class="hint-line">Pas encore de lien : la recherche démarre quand l’offre passe en « À postuler ».</p>';
  }
  return `${body}
    <details class="edit-link"><summary>corriger le lien</summary>
      <label class="f">URL de candidature
        <input type="text" id="oApplyUrl" value="${esc(a.url || '')}" placeholder="https://…">
      </label>
      <p class="hint-line" style="margin-top:6px">Enregistré à la sortie du champ. Vider le champ efface le lien.</p>
    </details>
    <div class="files" style="margin-top:10px">
      <button class="btn small ghost" id="oHunt">${a.url ? '↻ relancer la recherche' : 'chercher le lien'}</button>
    </div>`;
}

/* Télécharger un document. Un simple <a download> ne suffit pas sur téléphone :
   un iPhone en PWA plein écran ignore l'attribut et se contente d'afficher le
   PDF, sans aucune sauvegarde possible. On récupère donc le fichier en mémoire
   puis on choisit la voie qui écrit vraiment sur l'appareil. */
function filenameFromDisposition(cd) {
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd || '');
  if (!m) return '';
  try { return decodeURIComponent(m[1]); } catch (e) { return m[1]; }
}

async function downloadDoc(url, fallbackName) {
  let resp;
  try {
    resp = await fetch(url, { credentials: 'same-origin' });
  } catch (e) {
    window.location.href = url;   // réseau capricieux : laisser le navigateur essayer
    return;
  }
  if (!resp.ok) { toast('Téléchargement impossible (' + resp.status + ')'); return; }
  const blob = await resp.blob();
  const name = fallbackName || filenameFromDisposition(resp.headers.get('content-disposition')) || 'document';
  const file = new File([blob], name, { type: blob.type || 'application/octet-stream' });

  // iPhone installé sur l'écran d'accueil : pas de gestionnaire de
  // téléchargement, seul le partage natif écrit dans Fichiers.
  const iosStandalone = window.navigator.standalone === true;
  if (iosStandalone && navigator.canShare && navigator.canShare({ files: [file] })) {
    try {
      await navigator.share({ files: [file], title: name });
      return;
    } catch (e) {
      if (e && e.name === 'AbortError') return;   // l'utilisateur a fermé le partage
    }
  }

  const href = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = href;
  a.download = name;
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 60000);
  toast('Téléchargé · ' + name);
}

function docRow(o, d) {
  return `
    <div class="doc">
      <span class="ext">${esc(d.ext)}</span>
      <span class="name" title="${esc(d.filename)}">${esc(d.label)}</span>
      <span class="size">${fmtSize(d.size)}</span>
      <a class="btn small" href="/api/offers/${o.id}/doc/${d.kind}"
         data-download="${esc(d.filename)}"
         title="télécharger ${esc(d.filename)}">↓ télécharger</a>
      ${d.ext === 'pdf' ? `<a class="btn small ghost"
          href="/api/offers/${o.id}/doc/${d.kind}?inline=true" target="_blank"
          rel="noopener" title="aperçu dans le navigateur">aperçu ↗</a>` : ''}
    </div>`;
}

function openOffer(id) {
  const el = $('#detail');
  if (!el || !id) return;
  if (!el.dataset.id || Number(el.dataset.id) !== id) {
    el.dataset.id = String(id);
    el.innerHTML = '<div class="empty">chargement…</div>';
  }
  fetchOffer(id);
}

async function fetchOffer(id) {
  let r;
  try {
    r = await fetch('/api/offers/' + id);
  } catch (e) {
    $('#detail').innerHTML = '<div class="empty">Hub injoignable.</div>';
    return;
  }
  if (!r.ok) {
    $('#detail').innerHTML = `<div class="empty big"><b>Offre introuvable.</b><br>
      Elle a peut-être été supprimée. <a href="#/nouvelles">Retour aux nouvelles offres</a></div>`;
    document.title = 'jobhunter';
    return;
  }
  const o = await r.json();
  if (state.view !== 'offer' || state.offerId !== id) return;
  renderOffer(o);
  const tab = state.tabs.find((t) => t.id === id);
  if (!tab || tab.title !== o.title) {
    ensureTab(id, o.title);
    renderTabs();
  }
  clearTimeout(state.offerTimer);
  const busy = o.run && (o.run.state === 'running' || o.run.state === 'queued');
  state.offerTimer = setTimeout(() => fetchOffer(id), busy || applyBusy(o) ? 4000 : 30000);
  if (busy) pollLog(o.run.id, 'oLogs');
}

function renderOffer(o) {
  document.title = o.title + ' — jobhunter';
  const run = o.run;
  const busy = run && (run.state === 'running' || run.state === 'queued');
  const m = (run && run.manifest) || {};
  const research = o.research;

  const opts = Object.keys(LABELS).map((s) =>
    `<option value="${s}" ${o.status === s ? 'selected' : ''}>${LABELS[s]}</option>`).join('');

  const rf = o.research_from || null;
  const borrowed = rf && rf.borrowed
    ? `<p class="hint-line">Reprise du dossier écrit pour une autre offre de la même
         entreprise (${esc(rf.dir)}).</p>`
    : '';
  const researchHtml = research
    ? `${borrowed}${research.kind === 'summary'
        ? '<p class="hint-line">Résumé du manifest — le dossier de recherche complet n\'a pas été conservé pour ce run.</p>'
        : ''}
       <div class="md">${md(research.markdown)}</div>
       ${research.truncated ? '<p class="hint-line">Dossier tronqué à l\'affichage.</p>' : ''}`
    : `<div class="empty">Aucune recherche entreprise : « ⚡ Adapter » puis
         « CV + lettre (avec recherche) » ou « Recherche entreprise seule ».</div>`;

  const adapted = (m.adapted || []).map((a) => `<li>${esc(a)}</li>`).join('');
  const gaps = (m.gaps || []).map((g) => `<li>${esc(g)}</li>`).join('');

  let runHtml = '<div class="empty">Aucun run d\'adaptation.</div>';
  if (run) {
    const label = run.state === 'queued' ? 'en file d’attente'
      : run.state === 'running' ? `en cours depuis ${ago(run.started_at).replace('il y a ', '')}`
      : run.state === 'done' ? `terminé ${ago(run.finished_at)}`
      : run.state === 'interrupted' ? `interrompu ${ago(run.finished_at)} (relançable)`
      : `échec ${ago(run.finished_at)}`;
    runHtml = `
      <div class="runbox">
        <div class="state">
          ${busy ? '<span class="dot" style="color:var(--warn)"></span>' : ''}
          <span>Run #${run.id} — ${esc(label)}</span>
        </div>
        ${run.error ? `<div class="err">${esc(run.error)}</div>` : ''}
        ${busy ? '<pre class="logs" id="oLogs">chargement du log…</pre>'
               : `<div style="margin-top:11px"><button class="btn small ghost" onclick="toggleLog(${run.id}, 'oLogs')">voir le log</button></div>
                  <pre class="logs" id="oLogs" style="display:none"></pre>`}
      </div>`;
  }

  const docs = (o.documents || []).length
    ? o.documents.map((d) => docRow(o, d)).join('')
    : '<div class="empty">Aucun document. Lance une adaptation.</div>';

  const tl = (o.events || []).map((e) => `
    <div class="tl"><span class="b ${e.kind === 'documents_ready' || e.kind === 'status' ? 'on' : ''}"></span>
      <div>${esc(e.message || e.kind)}<div class="d">${esc(e.kind)} · ${new Date(e.at).toLocaleString('fr-FR')}</div></div>
    </div>`).join('');

  const backHref = o.status === 'new' ? '#/nouvelles' : '#/candidatures';
  const backLabel = o.status === 'new' ? '← retour aux nouvelles offres' : '← retour au suivi';

  $('#detail').innerHTML = `
    <div class="detail-top">
      <a class="back" href="${backHref}">${backLabel}</a>
      <div class="detail-head">
        <div class="detail-title">
          <div class="card-top">
            ${scoreHtml(o.score)}
            ${runChip(o)}
          </div>
          <h1>${esc(o.title)}</h1>
          <div class="company">${esc(o.company || '—')}${o.location ? ' · ' + esc(o.location) : ''}${o.contract ? ' · ' + esc(o.contract) : ''}</div>
        </div>
        <div class="detail-actions">
          <label class="f">Statut<select id="oStatus">${opts}</select></label>
          ${adaptControl(o, true)}
          ${applyButton(o)}
          ${o.url ? `<a class="btn" href="${esc(o.url)}" target="_blank" rel="noopener">offre ↗</a>` : ''}
        </div>
      </div>
      <div class="steps">${stepsHtml(o)}</div>
    </div>

    <div class="detail-body">
      <div class="detail-main">
        <section class="panel">
          <p class="sect-title">Entreprise</p>
          ${researchHtml}
        </section>

        <section class="panel">
          <p class="sect-title">Ce qui a été adapté</p>
          ${adapted ? `<ul class="md tight">${adapted}</ul>` : '<div class="empty">Rien à afficher tant qu\'aucun run n\'a abouti.</div>'}
          ${gaps ? `<p class="sub-title">Écarts assumés</p><ul class="md tight">${gaps}</ul>` : ''}
        </section>

        <section class="panel">
          <p class="sect-title">Description de l’offre</p>
          <div class="desc tall">${esc(o.description || 'aucune description enregistrée')}</div>
        </section>

        <section class="panel">
          <p class="sect-title">Notes</p>
          <textarea id="oNotes" placeholder="contact, salaire, relance prévue…">${esc(o.notes || '')}</textarea>
        </section>

        <section class="panel">
          <p class="sect-title">Historique</p>
          <div class="timeline">${tl || '<div class="empty">—</div>'}</div>
        </section>
      </div>

      <aside class="detail-rail">
        <section class="panel">
          <p class="sect-title">Candidature</p>
          ${applyPanel(o)}
        </section>

        <section class="panel">
          <p class="sect-title">Documents</p>
          <div class="doc-list">${docs}</div>
        </section>

        <section class="panel">
          <p class="sect-title">Génération</p>
          ${runHtml}
        </section>

        <section class="panel">
          <p class="sect-title">France Travail</p>
          ${ftPanel(o)}
        </section>

        <section class="panel">
          <p class="sect-title">Détails</p>
          <dl class="kv">
            <dt>Entreprise</dt><dd>${esc(o.company || '—')}</dd>
            <dt>Lieu</dt><dd>${esc(o.location || '—')}</dd>
            <dt>Contrat</dt><dd>${esc(o.contract || '—')}</dd>
            <dt>Trouvée le</dt><dd>${esc(fmtDate(o.found_at))} · ${esc(o.source || '')}</dd>
            <dt>Postulé le</dt><dd>${o.applied_at ? esc(fmtDate(o.applied_at)) : '—'}</dd>
            ${o.url ? `<dt>Lien</dt><dd><a href="${esc(o.url)}" target="_blank" rel="noopener">${esc(o.url.length > 48 ? o.url.slice(0, 48) + '…' : o.url)}</a></dd>` : ''}
          </dl>
        </section>

        <section class="panel">
          <button class="btn small ghost danger" id="oDelete">supprimer cette offre</button>
        </section>
      </aside>
    </div>`;

  $('#oStatus').onchange = async (e) => {
    await fetch('/api/offers/' + o.id, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: e.target.value })
    });
    load(true); fetchOffer(o.id);
  };
  $('#oNotes').onblur = async (e) => {
    await fetch('/api/offers/' + o.id, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ notes: e.target.value })
    });
    toast('Note enregistrée');
  };
  wireAdapt($('#detail'), o.id);
  $('#oHunt').onclick = () => hunt(o.id);
  $('#oApplyUrl').onblur = async (e) => {
    const url = e.target.value.trim();
    if (url === (o.apply && o.apply.url ? o.apply.url : '')) return;
    await fetch('/api/offers/' + o.id, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ apply_url: url })
    });
    toast(url ? 'Lien de candidature enregistré' : 'Lien de candidature effacé');
    load(true); fetchOffer(o.id);
  };
  $('#oFt').onclick = async () => {
    if (!confirm('Envoyer la question sur Telegram pour créer les trois démarches France Travail ?'
                 + '\n\nRien ne sera écrit dans ton espace avant ton « go ».')) return;
    const r = await fetch('/api/offers/' + o.id + '/ft-demarches', { method: 'POST' });
    const j = await r.json().catch(() => ({}));
    if (j.ft_state === 'blocked') toast('Bot Telegram non configuré : rien envoyé');
    else if (j.ft_state && j.ft_state !== 'failed') toast('Question envoyée sur Telegram');
    else toast('Demande impossible');
    load(true); fetchOffer(o.id);
  };
  $('#oDelete').onclick = async () => {
    if (!confirm('Supprimer « ' + o.title + ' » du hub ?\n\nElle ne sera plus réimportée par le cron. Pour la récupérer, il faudra la rajouter à la main.')) return;
    await fetch('/api/offers/' + o.id, { method: 'DELETE' });
    load(true); toast('Offre supprimée');
    closeTab(o.id);
  };
}

function stopOffer() {
  clearTimeout(state.offerTimer);
  state.offerTimer = null;
  document.title = 'jobhunter';
}

/* ---------------- ajout manuel ---------------- */

function openModal() { $('#modalWrap').classList.add('open'); $('#fTitle').focus(); }
function closeModal() {
  $('#modalWrap').classList.remove('open');
  ['#fTitle', '#fCompany', '#fLocation', '#fContract', '#fUrl', '#fDesc'].forEach((s) => $(s).value = '');
}

async function saveOffer() {
  const body = {
    title: $('#fTitle').value.trim(),
    company: $('#fCompany').value.trim() || null,
    location: $('#fLocation').value.trim() || null,
    contract: $('#fContract').value.trim() || null,
    url: $('#fUrl').value.trim() || null,
    description: $('#fDesc').value.trim() || null,
    source: 'manuel'
  };
  if (!body.title) { toast('Il faut au moins un intitulé'); return; }
  const r = await fetch('/api/offers', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
  });
  const d = await r.json();
  if (!r.ok) { toast(d.detail || d.error || 'ajout impossible'); return; }
  if (d.dismissed) { toast('Cette offre avait été supprimée — rétablis-la en la recréant ici.'); return; }
  closeModal(); load(true);
  toast(d.created ? 'Offre ajoutée' : 'Offre déjà présente — complétée');
  openDrawer(d.id);
}

/* ---------------- wiring ---------------- */

$('#add').onclick = openModal;
$('#mCancel').onclick = closeModal;
$('#mSave').onclick = saveOffer;
$('#modalWrap').addEventListener('click', (e) => { if (e.target.id === 'modalWrap') closeModal(); });
$('#dClose').onclick = closeDrawer;
$('#dExpand').onclick = () => closeDrawer();   // l'ancre fait le reste : la fiche s'ouvre dans un onglet interne
$('#drawerWrap').addEventListener('click', (e) => { if (e.target.id === 'drawerWrap') closeDrawer(); });
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { closeDrawer(); closeModal(); }
});
$('#q').addEventListener('input', (e) => { state.q = e.target.value.trim(); render(); });
document.addEventListener('click', (e) => {
  const a = e.target.closest('a[data-download]');
  if (!a) return;
  e.preventDefault();
  const box = a.closest('details');
  if (box) box.open = false;
  downloadDoc(a.href, a.dataset.download || '');
});
$('#toggleGone').onclick = () => { state.showGone = !state.showGone; renderNew(); };
$('#sortNew').onchange = (e) => {
  state.newSort = e.target.value === 'date' ? 'date' : 'score';
  localStorage.setItem('jobhunter.newSort', state.newSort);
  renderNew();
};
$('#refresh').onclick = async () => {
  await fetch('/api/ingest', { method: 'POST' });
  await load();
  toast('À jour');
};

/* « Vérifier » (vue Nouvelles, et colonne À postuler) : le serveur sonde les
   annonces en tâche de fond ; on recharge le board jusqu'à la fin du lot. */
const ALIVE_LABEL = $('#checkAlive').textContent;
const ALIVE_POLL_MS = 2500;
const ALIVE_MAX_MS = 90000;
let aliveTimer = null;

const isHttp = (u) => /^https?:\/\//i.test(String(u || '').trim());

function aliveBatch(status) {
  // Offres concernées par le lot : ce statut, avec une URL http(s).
  return state.offers.filter((o) => o.status === status && isHttp(o.url));
}

/* Le board est reconstruit à chaque chargement : on relit le bouton du DOM au
   lieu de garder une référence sur un élément remplacé. */
function aliveButton(status) {
  return status === 'new' ? $('#checkAlive')
    : document.querySelector('.col[data-status="' + status + '"] [data-check]');
}

function aliveSummary(batch, incomplete) {
  const run = state.alive || {};
  const done = batch.filter((o) => o.url_checked_at && o.url_checked_at >= run.startedAt);
  const gone = done.filter((o) => o.url_state === 'gone').length;
  const closed = done.filter((o) => o.url_state === 'closed').length;
  const unknown = done.filter((o) => o.url_state === 'unknown').length;
  const parts = [];
  if (run.ingested) parts.push(`${run.ingested} nouvelle${run.ingested > 1 ? 's' : ''}`);
  parts.push(`${gone} disparue${gone > 1 ? 's' : ''}`);
  if (closed) parts.push(`${closed} close${closed > 1 ? 's' : ''}`);
  parts.push(`${unknown} non vérifiable${unknown > 1 ? 's' : ''}`);
  if (incomplete) parts.push(`${batch.length - done.length} sans réponse à temps`);
  return parts.join(', ');
}

function stopAliveCheck(message) {
  clearTimeout(aliveTimer);
  aliveTimer = null;
  const run = state.alive;
  state.alive = null;
  const b = run && aliveButton(run.status);
  if (b) {
    b.disabled = false;
    b.textContent = b.dataset.label || ALIVE_LABEL;
  }
  if (message) toast(message, 4000);
}

async function pollAlive() {
  const run = state.alive;
  if (!run) return;
  await load(true);
  if (!state.alive) return;   // arrêté pendant le chargement (changement de vue)
  const batch = aliveBatch(run.status);
  const pending = batch.some((o) => !o.url_checked_at || o.url_checked_at < run.startedAt);
  const late = Date.now() - run.since > ALIVE_MAX_MS;
  if (!pending || late) {
    stopAliveCheck(aliveSummary(batch, pending));
    return;
  }
  aliveTimer = setTimeout(pollAlive, ALIVE_POLL_MS);
}

async function runAliveCheck(status, b) {
  if (state.alive) return;
  if (b) { b.disabled = true; b.textContent = 'vérification…'; }
  let d;
  try {
    const r = await fetch('/api/offers/check-alive?status=' + encodeURIComponent(status),
      { method: 'POST' });
    d = await r.json();
    if (!r.ok) throw new Error(d.detail || d.error || 'HTTP ' + r.status);
  } catch (e) {
    if (b) { b.disabled = false; b.textContent = b.dataset.label || ALIVE_LABEL; }
    toast('Vérification impossible : ' + e.message, 4000);
    return;
  }
  state.alive = { status, startedAt: d.started_at || '', since: Date.now(), ingested: d.ingested || 0 };
  if (!d.running) {
    await load(true);
    stopAliveCheck(d.ingested ? aliveSummary(aliveBatch(status), false) : 'Aucune offre à vérifier');
    return;
  }
  pollAlive();
}

$('#checkAlive').onclick = () => runAliveCheck('new', $('#checkAlive'));

// Quitter la vue concernée arrête le suivi (la vérification continue côté serveur).
window.addEventListener('hashchange', () => {
  const run = state.alive;
  if (!run) return;
  const view = run.status === 'new' ? 'new' : 'pipeline';
  if (state.view !== view) stopAliveCheck();
});

// CV de référence (version longue) : bouton de l'en-tête, masqué si le serveur
// n'annonce aucun fichier. Ce document n'appartient à aucune candidature.
function referenceCvHtml(files) {
  return files.map((f) => {
    const ext = (f.ext || '').toUpperCase();
    return `<a href="/api/reference-cv/${encodeURIComponent(f.kind)}" download="${f.filename}"
              data-download="${esc(f.filename)}">
      <span>${f.label || ext}</span>
      <span class="sz">${fmtSize(f.size)} · ${ext}</span>
    </a>`;
  }).join('');
}

async function loadReferenceCv() {
  const box = $('#refCvBox');
  if (!box) return;
  try {
    const r = await fetch('/api/reference-cv');
    const d = await r.json();
    const files = (d && d.files) || [];
    if (!files.length) { box.hidden = true; return; }
    $('#refCvMenu').innerHTML = referenceCvHtml(files);
    box.hidden = false;
    // Un clic ailleurs referme le menu : <details> ne le fait pas seul.
    document.addEventListener('click', (e) => {
      if (box.open && !box.contains(e.target)) box.open = false;
    });
  } catch (e) {
    box.hidden = true;
  }
}

state.tabs = loadTabs();
route();
loadSites();
load();
loadReferenceCv();
