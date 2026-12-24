"use strict";
// Web de Tendencias. Vista "Equipos": porcentajes por equipo y mercado (data/rates.json, generado
// por trends_web/export_rates.py). Vista "Partidos": fichas de partido mp-v1 de los próximos días
// (data/previews.json, exportado de match_previews por sports-agent). Sin dependencias. Todo el
// texto entra por textContent.

const SPLITS = [["all", "Todos"], ["home", "En casa"], ["away", "Fuera"]];
const LABELS = { encima: "por encima", debajo: "por debajo", en_linea: "en línea con la liga",
                 insuficiente: "muestra insuficiente", sin_liga: "sin media de liga" };
const DIV_NAMES = { SP1: "LaLiga", SP2: "Segunda", I1: "Serie A", E0: "Premier", F1: "Ligue 1",
                    P1: "Primeira", D1: "Bundesliga", N1: "Eredivisie", E1: "Championship",
                    I2: "Serie B", F2: "Ligue 2", D2: "2. Bundesliga",
                    // Femenino (mp-w1, Highlightly)
                    WLF: "Liga F", WSL: "WSL", WFBL: "Frauen-Bundesliga", WSA: "Serie A fem.",
                    WD1: "D1 Arkema",
                    // Baloncesto (bp-v1)
                    EUR: "Euroliga",
                    // Europa (mp-e1)
                    CL: "Champions League", EL: "Europa League", ECL: "Conference League" };

const state = { view: "teams", div: null, split: 0, market: null, sort: -1, desc: false, byGap: false,
                day: null, match: null, sport: "football" };
let DATA = null;
let PREV = null;          // data/previews.json
let PREV_ERROR = null;
let TEAMS_META = "";

const $ = (id) => document.getElementById(id);
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v);
  }
  for (const k of kids) if (k != null) n.append(k);
  return n;
}
const pct = (p) => (p == null ? "—" : `${Math.round(p * 100)} %`);
const pts = (p, l) => (p == null || l == null ? null : Math.round((p - l) * 100));
const signed = (x) => (x > 0 ? `+${x}` : `${x}`);
const num = (x) => (x == null ? "—" : Number(x).toLocaleString("es-ES", { maximumFractionDigits: 2 }));

// Nombre de pantalla en español ("Ath Bilbao" → "Athletic"): lo pone export_rates.py desde
// shared/team_display_names.py; un rates.json antiguo sin "name" enseña el del CSV.
const teamName = (t) => t.name || t.team;

function marketMeta(key) { return DATA.markets.find((m) => m.key === key); }
// Ambos marcan / portería a cero: sí/no (línea 0,5 sobre 1/0) → columna "Sí" en vez de "+0,5".
const lineHead = (m, ln) => (m.binary ? "Sí" : `+${ln}`);

function readHash() {
  const raw = decodeURIComponent(location.hash.slice(1));
  if (raw === "partidos" || raw.startsWith("partidos/")) {
    state.view = "matches";
    const rest = raw.slice("partidos/".length);
    // #partidos/AAAA-MM-DD = ese día (enlace del resumen de Telegram); si no, id de una ficha
    if (/^\d{4}-\d{2}-\d{2}$/.test(rest)) { state.day = rest; state.match = null; }
    else state.match = rest || null;
    return;
  }
  state.view = "teams";
  if (!DATA) return;
  const [div, split, market] = raw.split("/");
  if (div && DATA.leagues[div]) state.div = div;
  const s = SPLITS.findIndex(([k]) => k === split);
  if (s >= 0) state.split = s;
  if (market && marketMeta(market)) state.market = market;
}
function writeHash() {
  const h = state.view === "matches"
    ? `#partidos${state.match ? "/" + state.match : ""}`
    : `#${state.div}/${SPLITS[state.split][0]}/${state.market}`;
  // history.state se conserva: marca la entrada que añadió openMatch (para cerrar con "atrás").
  if (location.hash !== h) history.replaceState(history.state, "", h);
}

// Ficha abierta desde la lista = una entrada nueva en el historial, para que el botón atrás del
// móvil la cierre. Cambiar de ficha con otra abierta no añade entradas.
function openMatch(id) {
  if (!state.match) history.pushState({ ficha: true }, "", `#partidos/${encodeURIComponent(id)}`);
  state.match = id;
  render();
  scrollToMatch();
}
// Cerrar (botón, Escape o pulsar fuera): si la entrada es de openMatch, se vuelve atrás (lo mismo
// que el botón atrás); si se entró con un enlace directo a la ficha, se cierra sin salir de la web.
function closeMatch() {
  if (!state.match) return;
  if (history.state && history.state.ficha) { history.back(); return; }
  state.match = null;
  render();
}

function pills(container, items, isOn, onPick) {
  container.replaceChildren(...items.map(([value, label]) =>
    el("button", { class: "pill", role: "tab", "aria-selected": String(isOn(value)), text: label,
                   onclick: () => onPick(value) })));
}

function renderControls() {
  pills($("leagues"), Object.entries(DATA.leagues).map(([d, l]) => [d, l.name]),
        (d) => d === state.div, (d) => { state.div = d; closeTeam(); render(); });
  pills($("splits"), SPLITS.map(([k, l], i) => [i, l]), (i) => i === state.split,
        (i) => { state.split = i; render(); });
  for (const [scope, id] of [["equipo", "markets-team"], ["partido", "markets-match"]]) {
    pills($(id), DATA.markets.filter((m) => m.scope === scope).map((m) => [m.key, m.label]),
          (k) => k === state.market, (k) => { state.market = k; state.sort = -1; render(); });
  }
}

// Un solo porcentaje por celda. El modelo mezcla por dentro la temporada anterior (decisión del
// usuario, 19-nov-2026: no se enseña); la muestra que se ve es la de esta temporada.
function cellNode(c) {
  if (!c || c[0] == null) return el("div", { class: "cell vacia", text: "sin datos" });
  const [p, pl, nCur, , , label] = c;
  const gap = pts(p, pl);
  return el("div", { class: `cell ${label}`, title: LABELS[label] || "" },
    el("span", { class: "p", text: pct(p) }),
    el("span", { class: "l" },
      `liga ${pct(pl)}`,
      gap == null ? null : el("span", { class: "gap", text: ` · ${signed(gap)} pts` })),
    el("span", { class: "n", text: `${nCur} partidos esta temporada` }),
    label === "insuficiente" ? el("span", { class: "n", text: "muestra insuficiente" }) : null);
}

function sortKey(team, lineIdx) {
  const c = team.r[state.market][lineIdx][state.split];
  if (!c || c[0] == null) return -Infinity;
  if (c[5] === "insuficiente") return -1e9 + (c[0] || 0);   // al final, sin mezclarse
  return state.byGap ? (pts(c[0], c[1]) ?? -Infinity) : c[0];
}

function renderTable() {
  const lg = DATA.leagues[state.div];
  const m = marketMeta(state.market);
  $("table-title").textContent =
    `${lg.name} · ${m.label} ${m.scope === "partido" ? "(total del partido)" : "(del equipo)"} · ` +
    `${SPLITS[state.split][1]} · ` +
    (m.binary ? "% de partidos" : "más de…");

  const teams = [...lg.teams];
  if (state.sort < 0) {
    teams.sort((a, b) => teamName(a).localeCompare(teamName(b), "es"));
  } else {
    teams.sort((a, b) => sortKey(b, state.sort) - sortKey(a, state.sort));
  }

  const head = el("tr", {},
    el("th", {}, el("button", { text: "Equipo", "data-active": String(state.sort < 0),
                                onclick: () => { state.sort = -1; render(); } })),
    ...m.lines.map((ln, i) => el("th", {},
      el("button", { text: lineHead(m, ln), "data-active": String(state.sort === i),
                     "aria-label": `${m.binary ? m.label : "Más de " + ln}: ordenar de mayor a menor`,
                     onclick: () => { state.sort = i; render(); } }))));
  const body = teams.map((t) => el("tr", {},
    el("td", {},
      el("button", { class: "team", text: teamName(t), onclick: () => openTeam(t) }),
      el("span", { class: "team-sub", text: teamSub(t) })),
    ...m.lines.map((_, i) => el("td", {}, cellNode(t.r[state.market][i][state.split])))));
  $("grid").replaceChildren(el("thead", {}, head), el("tbody", {}, ...body));
}

function teamSub(t) { return `${t.mc} partidos esta temporada`; }

function openTeam(t) {
  const sec = $("team");
  const blocks = DATA.markets.map((m) => el("div", {},
    el("h3", { text: `${m.label} ${m.scope === "partido" ? "(total del partido)" : "(del equipo)"}` }),
    el("div", { class: "table-wrap" }, el("table", {},
      el("thead", {}, el("tr", {}, el("th", { text: m.binary ? "" : "Más de" }),
                         ...SPLITS.map(([, l]) => el("th", { text: l })))),
      el("tbody", {}, ...m.lines.map((ln, i) => el("tr", {},
        el("td", { text: lineHead(m, ln) }),
        ...SPLITS.map((_, s) => el("td", {}, cellNode(t.r[m.key][i][s]))))))))));
  sec.replaceChildren(
    el("button", { class: "pill close", text: "Cerrar", onclick: closeTeam }),
    el("h2", { text: teamName(t) }),
    el("p", { class: "muted", text: `${DATA.leagues[state.div].name} · ${teamSub(t)}` }),
    ...blocks);
  sec.hidden = false;
  sec.scrollIntoView({ behavior: "smooth", block: "start" });
}
function closeTeam() { $("team").hidden = true; }

// ── Vista "Partidos": fichas de partido ─────────────────────────────────────
const STAT_NAMES = { corners: "Córners", cards: "Tarjetas", fouls: "Faltas", shots: "Remates",
                     sot: "Remates a puerta", goals: "Goles",
                     // Mitades (17-dic): solo las fichas de las 8 ligas las traen; el resto no pinta su tarjeta.
                     ht_goals: "Goles 1ª parte", h2_goals: "Goles 2ª parte" };
const HALF_STATS = ["ht_goals", "h2_goals"];
const ZERO_HALF_OK = (stat) => stat === "goals" || HALF_STATS.includes(stat);   // "marca" en la línea 0,5
// Jugadores (pp-v1): mercados en orden de columna de la tabla. Mercados nuevos (17-dic): marca o asiste,
// tarjeta, faltas cometidas / recibidas y paradas (solo el portero, última fila). Solo salen las
// columnas que algún jugador trae, así que con los nuevos apagados la tabla no cambia.
const PP_MARKETS = ["shots_player", "sot_player", "off_player", "goals_player", "assists_player",
                    "ga_player", "cards_player", "fouls_c_player", "fouls_d_player", "saves_player"];
const PP_MK_SHORT = { shots_player: "Rem", sot_player: "Puerta", off_player: "Fuera", goals_player: "Goles", assists_player: "Asist",
                      ga_player: "G+A", cards_player: "Tarjeta", fouls_c_player: "Faltas", fouls_d_player: "Faltas rec.",
                      saves_player: "Paradas" };
// Jugadores de la NBA, la Euroliga y la ACB (np-v1, np_players): puntos, rebotes, asistencias y triples.
const NP_MARKETS = ["pts_player", "reb_player", "ast_player", "fg3m_player"];
const NP_MK_SHORT = { pts_player: "Pts", reb_player: "Reb", ast_player: "Asist", fg3m_player: "Triples" };
// Baloncesto (bp-v1, match_previews_basket): sus propias estadísticas, en este orden.
const BASKET_STAT_NAMES = { pts: "Puntos", reb: "Rebotes", ast: "Asistencias", fg3m: "Triples" };
const isBasket = (m) => m.group === "basket";
const statNames = (m) => (isBasket(m) ? BASKET_STAT_NAMES : STAT_NAMES);
const MP_TAGS = { "ventaja medida": "ventaja", "solo referencia": "referencia", "medido en backtest": "backtest",
                  "muestra insuficiente": "insuficiente" };
const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;
const dayKey = (iso) => new Date(iso).toLocaleDateString("sv-SE");          // AAAA-MM-DD local
const dayLabel = (k) => new Date(`${k}T12:00:00`).toLocaleDateString("es-ES",
  { weekday: "short", day: "numeric", month: "short" });
const hhmm = (iso) => new Date(iso).toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit" });
const isWomen = (m) => m.group === "women";
const isCup = (m) => m.group === "cups";
const isUefa = (m) => m.group === "uefa";
function sportMatches() {
  if (!PREV) return [];
  return state.sport === "basket" ? PREV.matches.filter(isBasket) : PREV.matches.filter((m) => !isBasket(m));
}
const leagueName = (div) => DIV_NAMES[div] || div;
const groupTitle = (m) => (isWomen(m) ? `Femenino · ${leagueName(m.div)}`
  : isCup(m) ? `Copas · ${m.cup || "copa"}`
  : isUefa(m) ? `Europa · ${m.comp_name || leagueName(m.div)}`
  : isBasket(m) ? `Baloncesto · ${m.league_name || leagueName(m.div)}` : leagueName(m.div));
// Una copa no se mezcla con su liga; Europa y el baloncesto, en su propio grupo.
const groupKey = (m) => (isCup(m) ? `cup:${m.cup}` : isUefa(m) ? `uefa:${m.div}` : isBasket(m) ? `basket:${m.div}` : m.div);
// Línea destacada: como mucho UNA por mercado y lado (local, visitante, total), la que más se
// separa de la liga, y solo si llega a STANDOUT_PTS puntos (los que se ven en la ficha) en un
// mercado con ventaja medida (block.highlight, que ya es falso con muestra insuficiente).
// Las líneas de un mismo mercado se encienden juntas: contarlas todas inflaría la marca.
const STANDOUT_PTS = 10;
function standoutLine(block) {
  if (!block.highlight) return null;
  let best = null;
  for (const [ln, pm, pl, , extra] of block.lines) {
    if (extra) continue;                    // añadida por la ficha: sin ★ (24-dic, medición ⭐)
    const gap = pts(pm, pl);
    if (gap != null && Math.abs(gap) >= STANDOUT_PTS && (!best || Math.abs(gap) > Math.abs(best.gap)))
      best = { ln, gap };
  }
  return best;
}
const standoutCount = (m) => Object.values(m.stats).filter((s) => s.available)
  .reduce((n, s) => n + Object.values(s.blocks).filter((b) => standoutLine(b)).length, 0);
const standoutText = (n) => `${n} ${n === 1 ? "línea destacada" : "líneas destacadas"}`;

function mpTag(label) { return el("span", { class: `tag ${MP_TAGS[label] || ""}`, text: label }); }

function renderDays() {
  const days = [...new Set(sportMatches().map((m) => dayKey(m.kickoff_utc)))];
  if (!days.includes(state.day)) state.day = days[0] || null;
  pills($("days"), days.map((d) => [d, dayLabel(d)]), (d) => d === state.day,
        (d) => { state.day = d; state.match = null; render(); });
}

function renderMatchList() {
  const list = $("match-list");
  if (PREV_ERROR) { list.replaceChildren(el("p", { class: "muted", text: PREV_ERROR })); return; }
  const allSport = sportMatches();
  if (!allSport.length) {
    list.replaceChildren(el("p", { class: "muted",
      text: `No hay fichas para los próximos ${PREV.days} días (parón o jornada sin calcular).` }));
    return;
  }
  const todays = allSport.filter((m) => dayKey(m.kickoff_utc) === state.day);
  const byDiv = new Map();
  // Primero las ligas masculinas, después "Europa", "Copas", "Femenino" y al final "Baloncesto",
  // cada una en orden de hora.
  const men = todays.filter((x) => !isWomen(x) && !isCup(x) && !isBasket(x) && !isUefa(x));
  for (const m of [...men, ...todays.filter(isUefa), ...todays.filter(isCup), ...todays.filter(isWomen),
                   ...todays.filter(isBasket)])
    byDiv.set(groupKey(m), [...(byDiv.get(groupKey(m)) || []), m]);
  list.replaceChildren(...safeGroups([...byDiv], (div, ms) => el("div", { class: "match-group" },
    el("h3", { text: groupTitle(ms[0]) }),
    ...ms.map((m) => {
      const n = standoutCount(m);
      return el("button", { class: `match-row${m.id === state.match ? " on" : ""}`,
                            onclick: () => openMatch(m.id) },
        el("span", { class: "ko", text: hhmm(m.kickoff_utc) }),
        el("span", { class: "teams", text: `${m.home} – ${m.away}` }),
        m.low_sample ? mpTag("muestra insuficiente")
          : n ? el("span", { class: "tag ventaja", text: standoutText(n) }) : null);
    }))));
}

function sampleText(m, side) {
  const s = m.sample[side] || {};
  return `${m[side]}: ${s.n_cur ?? "—"} partidos esta temporada`;
}

// Línea principal (P(más) más cercana al 50 %): la exporta sports-agent; si falta, se calcula.
function mainLine(block) {
  if (block.main != null) {
    const hit = block.lines.find(([ln]) => ln === block.main);
    if (hit) return hit;
  }
  return block.lines.reduce((b, l) => (!b || Math.abs(l[1] - 0.5) < Math.abs(b[1] - 0.5) ? l : b), null);
}

function linesTable(title, block) {
  const best = standoutLine(block);
  return el("div", { class: "block" },
    el("p", { class: "block-title" }, `${title} `, mpTag(block.label)),
    el("table", { class: "lines" },
      el("thead", {}, el("tr", {}, ...["Más de", "Modelo", "Liga", "Dif.", "Muestra liga"]
        .map((t) => el("th", { text: t })))),
      el("tbody", {}, ...block.lines.map(([ln, pm, pl, nl]) => {
        const gap = pts(pm, pl);
        const cls = gap == null || Math.abs(gap) < 5 ? "" : gap > 0 ? "up" : "down";
        const star = Boolean(best) && best.ln === ln;
        return el("tr", { class: [block.highlight ? "hl" : "", star ? "star" : ""].join(" ").trim(),
                          title: star ? `Destacada: modelo a ${STANDOUT_PTS} puntos o más de la liga` : "" },
          el("td", { text: `${star ? "★ " : ""}+${ln}` }),
          el("td", { class: "pm", text: pct(pm) }),
          el("td", { text: pct(pl) }),
          el("td", { class: `gap ${cls}`, text: gap == null ? "—" : `${signed(gap)} pts` }),
          el("td", { class: "muted", text: nl == null ? "—" : num(nl) }));
      }))));
}

// ── Ficha "Duelo" (propuesta C, 19-nov-2026) ─────────────────────────────────
// Escudos: círculo de color con iniciales (nada de logos reales). El color sale del nombre.
// Nombre e iniciales llegan ya en previews.json (shared/team_display_names.py: m.home/m.away de
// pantalla y m.badges); initials() es el respaldo para un previews.json antiguo y sigue el mismo
// criterio que badge_initials() en Python (lo comprueba trends_web/tests/initials.test.mjs).
const BADGE_COLORS = ["#B42318", "#1D4ED8", "#7C3AED", "#B45309", "#0F766E", "#334155", "#BE185D", "#4D7C0F"];
function badgeColor(name, avoid) {
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  let c = BADGE_COLORS[h % BADGE_COLORS.length];
  if (c === avoid) c = BADGE_COLORS[(h + 3) % BADGE_COLORS.length];
  return c;
}
function initials(name) {
  let w = name.replace(/[^\p{L}\p{N} ]/gu, " ").split(/\s+/).filter(Boolean);
  if (!w.length) return "?";
  if (w.length > 1) {                       // sin partículas en minúscula: "Sporting de Portugal" → SP
    const big = w.filter((x) => x !== x.toLowerCase() || x === x.toUpperCase());
    if (big.length) w = big;
  }
  return (w.length === 1 ? w[0].slice(0, 3) : w.slice(0, 3).map((x) => x[0]).join("")).toUpperCase();
}

// Píldoras "Tendencias del partido" (lo mismo en Telegram). Criterio del 17-dic-2026 (decisión del
// usuario): salen TODOS los mercados por equipo, tengan o no "ventaja medida"; la ⭐ es solo la marca
// de "validado en backtest" (label "ventaja medida") al lado de la que la tenga. En cada mercado y
// equipo, la línea MÁS ALTA con el modelo entre el 60 % y el 90 %, sin las de 0,5 salvo "marca"
// (goles y mitades); como mucho 5, de mayor a menor %. Muestra insuficiente: ninguna.
const PILL_MIN = 0.60, PILL_MAX = 0.90, PILL_MAX_N = 5;
const PILL_NOUN = { corners: "córners", cards: "tarjetas", fouls: "faltas", shots: "remates",
                    sot: "remates a puerta", goals: "goles",
                    ht_goals: "goles en la 1ª parte", h2_goals: "goles en la 2ª parte",
                    pts: "puntos", reb: "rebotes", ast: "asistencias", fg3m: "triples" };
const STAR_LEGEND = "⭐ = validado en backtest: el modelo acierta más que la media de la liga";
const HALF_WHEN = { ht_goals: " en la 1ª parte", h2_goals: " en la 2ª parte" };
function pillBody(team, stat, ln) {
  if (ln === 0.5 && ZERO_HALF_OK(stat))
    return stat === "goals" ? [`${team} `, el("b", { text: "marca" }), " al menos 1 gol"]
      : [`${team} `, el("b", { text: "marca" }), HALF_WHEN[stat]];
  return [`${team} más de `, el("b", { text: num(ln) }), ` ${PILL_NOUN[stat]}`];
}
// Sin ⭐ (24-dic, medición de las ⭐, decisión del usuario): la línea añadida por la ficha (no se
// validó en backtest) y los rebotes de baloncesto hasta recalibrarlos (aciertan 63 % con 73 % previsto).
const NO_STAR_BASKET = new Set(["reb"]);
const pillStar = (m, stat, blk, extra) =>
  blk.label === "ventaja medida" && !extra && !(isBasket(m) && NO_STAR_BASKET.has(stat));
function matchPills(m) {
  if (m.low_sample) return [];
  const out = [];
  for (const stat of Object.keys(statNames(m))) {
    const s = m.stats[stat];
    if (!s || !s.available) continue;
    for (const side of ["home", "away"]) {
      const blk = s.blocks[side] || {};
      const ok = (blk.lines || []).filter(([ln, pm]) => pm >= PILL_MIN && pm <= PILL_MAX && (ln !== 0.5 || ZERO_HALF_OK(stat)));
      if (!ok.length) continue;
      const [ln, pm, , , extra] = ok.reduce((x, y) => (y[0] > x[0] ? y : x));
      out.push({ side, body: pillBody(m[side], stat, ln), p: pm, star: pillStar(m, stat, blk, extra) });
    }
  }
  return out.sort((a, b) => b.p - a.p).slice(0, PILL_MAX_N);
}
// Un fallo al montar el baloncesto o Europa no puede tumbar la lista: ese grupo se cambia por un
// aviso y el resto (fútbol, copas, femenino) se pinta igual. Los grupos de fútbol, como siempre.
const BASKET_FAIL = "No se pudieron mostrar las fichas de baloncesto.";
const UEFA_FAIL = "No se pudieron mostrar las fichas de Europa.";
function safeGroups(groups, build) {
  const out = [];
  for (const [key, ms] of groups) {
    if (!isBasket(ms[0]) && !isUefa(ms[0])) { out.push(build(key, ms)); continue; }
    try { out.push(build(key, ms)); }
    catch (e) {
      console.warn(isUefa(ms[0]) ? "fichas de Europa:" : "fichas de baloncesto:", e);
      out.push(el("p", { class: "warn", text: isUefa(ms[0]) ? UEFA_FAIL : BASKET_FAIL }));
    }
  }
  return out;
}

function sideLine(block) {
  const ml = mainLine(block);
  return ml ? [`+${num(ml[0])}`, pct(ml[1])] : ["—", "—"];
}

function marketCard(m, k, colors) {
  const s = m.stats[k];
  if (!s || !s.available) return el("section", { class: "mcard" },
    el("h3", { text: statNames(m)[k] }), el("p", { class: "muted", text: "Sin datos de la liga." }));
  const [eh, ea, et] = s.exp;
  const [lh, la] = s.league_mean;
  const star = ["total", "home", "away"].some((b) => s.blocks[b] && standoutLine(s.blocks[b]));
  const [hl, hp] = sideLine(s.blocks.home), [al, ap] = sideLine(s.blocks.away), [tl, tp] = sideLine(s.blocks.total);
  const share = eh + ea > 0 ? Math.round((eh / (eh + ea)) * 100) : 50;
  return el("section", { class: "mcard" },
    el("div", { class: "mrow" },
      el("div", { class: "side" },
        el("span", { class: "exp", text: num(Number(eh).toFixed(1)) }),
        el("span", { class: "ln" }, `${hl} · `, el("strong", { text: hp }))),
      el("div", { class: "mid" },
        el("h3", { text: `${statNames(m)[k]}${star ? " ★" : ""}`,
                   title: star ? "Alguna línea de este mercado está destacada (ver más líneas)" : "" }),
        el("span", { class: "ln" }, `Total ${num(Number(et).toFixed(1))} · ${tl} `, el("strong", { text: tp }))),
      el("div", { class: "side right" },
        el("span", { class: "exp", text: num(Number(ea).toFixed(1)) }),
        el("span", { class: "ln" }, `${al} · `, el("strong", { text: ap })))),
    el("div", { class: "bar", role: "img", "aria-label": `Reparto del esperado: ${m.home} ${share} %, ${m.away} ${100 - share} %` },
      el("span", { style: `width:${share}%;background:${colors[0]}` }),
      el("span", { style: `width:${100 - share}%;background:${colors[1]}` })),
    el("details", { class: "more" },
      el("summary", { text: "Más líneas" }),
      el("p", { class: "muted", text: `Media de la liga: ${m.home} ${num(lh)} · ${m.away} ${num(la)} · total ${num(lh + la)}` }),
      el("div", { class: "blocks" },
        linesTable("Total del partido", s.blocks.total),
        linesTable(m.home, s.blocks.home), linesTable(m.away, s.blocks.away))));
}

function teamSide(name, n, color, badge) {
  return el("div", { class: "duel-team" },
    el("div", { class: "badge", "aria-hidden": "true", style: `background:${color}`, text: badge || initials(name) }),
    el("div", { class: "duel-name", text: name }),
    el("div", { class: "duel-sub", text: `${n ?? "—"} partidos esta temporada` }));
}

// ── Sección "Jugadores" (pp-v1): tabla por equipo con hasta 5 jugadores ──────
function ppPlayerTable(teamName, players, markets = PP_MARKETS, short = PP_MK_SHORT) {
  if (!players || !players.length) return null;
  // Columnas activas: mercados que al menos un jugador tiene dato
  const activeMks = markets.filter((mk) => players.some((pl) => pl.stats && pl.stats[mk]));
  if (!activeMks.length) return null;
  // ¿Tiene ventaja medida? — edge es igual para todos los jugadores en el mismo partido
  const edge = (mk) => players.some((pl) => pl.stats && pl.stats[mk] && pl.stats[mk].edge);
  return el("div", { class: "pp-team" },
    el("h3", { class: "pp-team-name", text: teamName }),
    el("div", { class: "pp-scroll" },
      el("table", { class: "pp-table" },
        el("thead", {},
          el("tr", {},
            el("th", { text: "Jugador" }),
            el("th", { class: "pp-date-col", text: "Últ." }),
            ...activeMks.map((mk) => el("th", { class: "pp-stat-col" },
              edge(mk) ? "⭐ " : null, short[mk])))),
        el("tbody", {},
          ...players.map((pl) => el("tr", { class: pl.low_sample ? "pp-low" : "" },
            el("td", { class: "pp-name", text: pl.name + (pl.exp_min != null ? ` · ${Math.round(pl.exp_min)}'` : "") +
                                              (pl.doubt ? " · duda" : "") }),
            el("td", { class: "pp-date muted", text: pl.last_date ? pl.last_date.slice(5) : "—" }),
            ...activeMks.map((mk) => {
              const s = pl.stats && pl.stats[mk];
              if (!s) return el("td", { class: "muted", text: "—" });
              const lineStr = `+${num(s.line)}`;
              return el("td", { class: `pp-stat${s.edge && !pl.low_sample && !pl.doubt ? " pp-edge" : ""}`,
                                title: s.lam != null ? `λ ${s.lam}` : `media ${num(s.mu)}` },
                `${lineStr} · ${pct(s.p)}`);
            })))))));
}

function playerSection(m) {
  const nba = isBasket(m);
  const pp = nba ? m.np_players : m.pp_players;
  if (!pp || (!pp.home?.length && !pp.away?.length)) return null;
  const mk = nba ? [NP_MARKETS, NP_MK_SHORT] : [PP_MARKETS, PP_MK_SHORT];
  const home = ppPlayerTable(m.home, pp.home, ...mk);
  const away = ppPlayerTable(m.away, pp.away, ...mk);
  if (!home && !away) return null;
  return el("section", { class: "pp-section", "aria-label": "Jugadores" },
    el("div", { class: "pp-head" },
      el("h2", { text: "Jugadores" }),
      el("span", { class: "muted", text: nba
        ? `⭐ = ventaja medida en backtest (${m.div === "ACB" ? "2025/26" : "2024/25"} a la actual) · minutos esperados · línea con el % de más más cercano ` +
          "al 50 % · " + (m.div === "NBA"
            ? "fuera los lesionados de ESPN; «duda» = día a día (sin ⭐)"
            : "sin parte de lesionados: mira la fecha de su último partido") + " · media al pasar el cursor"
        : (isCup(m) || isUefa(m))
        ? "Solo referencia, sin ⭐ (sin medir en Europa ni en copas) · cada jugador con su liga y el rival con la suya · " +
          "quién juega sale de sus últimos partidos: en copa puede haber rotaciones · % de más de la línea"
        : "⭐ = ventaja medida en backtest · % de más de la línea · λ y línea al pasar el cursor" })),
    el("div", { class: "pp-teams" }, ...[home, away].filter(Boolean)));
}

function renderMatch() {
  const sec = $("match");
  const m = PREV && PREV.matches.find((x) => x.id === state.match);
  if (!m) { sec.hidden = true; return; }
  const ko = new Date(m.kickoff_utc);
  const c1 = badgeColor(m.home), c2 = badgeColor(m.away, c1);
  const pills = m.low_sample ? [] : matchPills(m);
  sec.replaceChildren(...[    // replaceChildren pintaría un null como texto "null"
    el("div", { class: "duel" },
      el("button", { class: "pill close", text: "Cerrar", "aria-label": "Cerrar la ficha", onclick: closeMatch }),
      el("div", { class: "duel-grid" },
        teamSide(m.home, (m.sample.home || {}).n_cur, c1, (m.badges || [])[0]),
        el("div", { class: "duel-mid" },
          el("div", { class: "duel-sub", text: groupTitle(m) }),
          el("div", { class: "duel-time", text: hhmm(m.kickoff_utc) }),
          el("div", { class: "duel-sub", text: ko.toLocaleDateString("es-ES", { weekday: "long", day: "numeric", month: "short" }) })),
        teamSide(m.away, (m.sample.away || {}).n_cur, c2, (m.badges || [])[1]))),
    isWomen(m) ? el("p", { class: "warn",
      text: `Fútbol femenino (modelo ${m.model_version}, datos de Highlightly): sin ⭐ hasta 50 partidos graduados en directo con IC95 entero bajo 0, como en copas.` }) : null,
    isCup(m) ? el("p", { class: "warn",
      text: `Copa (modelo de clubes, ${m.model_version}): cada equipo con su fuerza en ${leagueName(m.div)}. ` +
            "\"Medido en backtest\" en córners, faltas, goles, remates y a puerta por equipo; sin estrellas hasta medirlo en directo." }) : null,
    isUefa(m) ? el("p", { class: "warn",
      text: `Europa (modelo ${m.model_version}, ${m.comp_name || leagueName(m.div)}): cada equipo con su fuerza en su liga ` +
            "y lo jugado en Europa, frente a la media de la competición. Un equipo sin liga con datos sale con " +
            "muestra insuficiente. ⭐ solo en los mercados con ventaja medida en el backtest de 2020/21 a 2026/27." }) : null,
    isBasket(m) ? el("p", { class: "warn",
      text: `Baloncesto (modelo ${m.model_version}, ${m.league_name || leagueName(m.div)}): por 100 posesiones, con ritmo, ` +
            "casa/fuera y prórroga (los puntos la cuentan). ⭐ solo en los mercados con ventaja medida en el backtest " +
            "frente a la media de la liga y a la del equipo." }) : null,
    m.low_sample ? el("p", { class: "warn",
      text: "Muestra insuficiente: algún equipo tiene pocos partidos esta temporada. Se calcula, pero no se resalta." }) : null,
    el("section", { class: "trends", "aria-label": "Tendencias del partido" },
      el("div", { class: "trends-head" },
        el("h2", { text: "Tendencias del partido" }),
        el("span", { class: "muted", text: `${STAR_LEGEND}. De más a menos probable` })),
      pills.length
        ? el("div", { class: "pills" }, ...pills.map((x) => el("span", { class: x.star ? "tpill star" : "tpill",
            title: x.star ? "Validado en backtest: en este mercado el modelo acierta más que la media de la liga"
              : "Sin validar en backtest: solo referencia" },
            el("span", { class: "dot", "aria-hidden": "true", style: `background:${x.side === "home" ? c1 : c2}` }),
            el("span", {}, x.star ? "⭐ " : null, ...x.body), el("strong", { text: pct(x.p) }))))
        : el("p", { class: "muted", text: m.low_sample ? "Sin tendencias: muestra insuficiente."
            : "Ningún mercado por equipo entre el 60 % y el 90 % en este partido." })),
    el("p", { class: "hint", text: "Número esperado de cada equipo, su línea y el % de que haya MÁS. En el centro, el total del partido." }),
    ...Object.keys(statNames(m)).filter((k) => !HALF_STATS.includes(k) || m.stats[k])
      .map((k) => marketCard(m, k, [c1, c2])),
    playerSection(m),
    el("p", { class: "hint", text: `Datos hasta ${m.data_cutoff || "—"}. Solo estadísticas del modelo. Sin cuotas ni recomendaciones.` }),
  ].filter(Boolean));
  sec.hidden = false;
}
function scrollToMatch() { $("match").scrollIntoView({ behavior: "smooth", block: "start" }); }

function renderView() {
  const teams = state.view === "teams";
  $("view-teams").hidden = !teams;
  $("view-matches").hidden = teams;
  $("tab-teams").setAttribute("aria-selected", String(teams));
  $("tab-matches").setAttribute("aria-selected", String(!teams));
  $("meta").textContent = teams ? TEAMS_META
    : PREV ? `${sportMatches().length} fichas · próximos ${PREV.days} días` : "";
}

function renderSportTabs() {
  document.querySelectorAll("button.sport").forEach((b) => {
    const active = (b.id === "tab-sport-basket") === (state.sport === "basket");
    b.classList.toggle("on", active);
    if (active) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
}

function render() {
  if (state.sport === "basket" && state.view === "teams") state.view = "matches";
  renderSportTabs();
  renderView();
  if (state.view === "teams") {
    if (DATA) { renderControls(); renderTable(); }
  } else if (PREV || PREV_ERROR) {
    if (PREV) {
      const sel = sportMatches().find((x) => x.id === state.match);
      if (sel) state.day = dayKey(sel.kickoff_utc); else state.match = null;
      renderDays();
    }
    renderMatchList();
    renderMatch();
  }
  writeHash();
}

async function load(path) {
  const res = await fetch(path, { cache: "no-cache" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function main() {
  const [rates, previews] = await Promise.allSettled([load("data/rates.json"), load("data/previews.json")]);
  if (rates.status === "fulfilled") {
    DATA = rates.value;
    state.div = Object.keys(DATA.leagues).find((d) => DATA.leagues[d].teams.length) || "SP1";
    state.market = DATA.markets[0].key;
    const through = Object.values(DATA.leagues).map((l) => l.data_through).filter(Boolean).sort();
    TEAMS_META = `Partidos hasta ${through[through.length - 1] || "—"} · ` +
      `${Object.values(DATA.leagues).reduce((n, l) => n + l.teams.length, 0)} equipos en 8 ligas`;
    $("generated").textContent = `Generado el ${DATA.generated_at.replace("T", " ")} UTC.`;
    $("gap-pts").textContent = String(Math.round(DATA.league_gap * 100));
  } else {
    TEAMS_META = `No se pudieron cargar los datos (${rates.reason.message}).`;
  }
  if (previews.status === "fulfilled") {
    PREV = previews.value;
    $("min-cur").textContent = String(PREV.min_cur);
    $("mp-version").textContent = PREV.model_version;
    $("mp-generated").textContent = `Exportado el ${PREV.generated_at.slice(0, 16).replace("T", " ")} UTC.`;
  } else {
    PREV_ERROR = `No se pudieron cargar las fichas (${previews.reason.message}).`;
  }
  readHash();
  const sfb = $("tab-sport-football"), sbb = $("tab-sport-basket");
  if (sfb) sfb.addEventListener("click", () => { state.sport = "football"; render(); });
  if (sbb) sbb.addEventListener("click", () => { state.sport = "basket"; state.view = "matches"; state.match = null; render(); });
  $("by-gap").addEventListener("change", (e) => { state.byGap = e.target.checked; render(); });
  $("tab-teams").addEventListener("click", () => { state.view = "teams"; render(); });
  $("tab-matches").addEventListener("click", () => { state.view = "matches"; render(); });
  window.addEventListener("hashchange", () => { readHash(); render(); });
  window.addEventListener("popstate", () => { readHash(); render(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && state.view === "matches" && state.match) closeMatch();
  });
  // Pulsar fuera de la ficha la cierra; otra fila de la lista cambia de ficha en vez de cerrar.
  document.addEventListener("click", (e) => {
    if (state.view !== "matches" || !state.match || !e.target.isConnected) return;
    if ($("match").contains(e.target) || e.target.closest(".match-row")) return;
    closeMatch();
  });
  render();
}

main();
