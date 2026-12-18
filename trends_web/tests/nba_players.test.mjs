// Jugadores de la NBA en la web (np_players): node --test trends_web/tests/nba_players.test.mjs
// Se evalúan ppPlayerTable y playerSection de app.js con un el() de mentira (sin DOM). Nombres inventados.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync(new URL("../site/app.js", import.meta.url), "utf8");
const pick = (re) => { const m = src.match(re); assert.ok(m, `no está en app.js: ${re}`); return m[0]; };
const code = [
  pick(/const PP_MARKETS = [\s\S]*?const NP_MK_SHORT = [^\n]*\n/),
  pick(/function ppPlayerTable[\s\S]*?(?=\nfunction renderMatch)/),
].join("\n");
const el = (tag, props = {}, ...kids) => ({ tag, props, text: props.text, kids: kids.flat().filter((k) => k != null) });
const num = (x) => String(x).replace(".", ",");
const pct = (p) => `${Math.round(p * 100)} %`;
const isBasket = (m) => m.group === "basket";
const isCup = () => false, isUefa = () => false;
const api = new Function("el", "num", "pct", "isBasket", "isCup", "isUefa",
  `${code}; return { playerSection };`)(el, num, pct, isBasket, isCup, isUefa);

const texts = (n) => (n == null ? [] : typeof n === "string" ? [n] : [n.text || "", ...(n.kids || []).flatMap(texts)]);

const row = (name, over = {}) => ({ name, last_date: "2026-12-08", exp_min: 33.6, low_sample: false, doubt: false,
  stats: { pts_player: { mu: 24.1, line: 23.5, p: 0.53, edge: true }, reb_player: { mu: 6.2, line: 6.5, p: 0.47, edge: true },
           ast_player: { mu: 4.0, line: 3.5, p: 0.55, edge: false }, fg3m_player: { mu: 2.4, line: 2.5, p: 0.44, edge: true } },
  ...over });

test("NBA: columnas Pts/Reb/Asist/Triples, minutos, duda y ⭐ por mercado", () => {
  const m = { group: "basket", div: "NBA", home: "Zorros", away: "Lobos",
              np_players: { home: [row("Ana Uno"), row("Bea Dos", { doubt: true })], away: [row("Ceci Tres")] } };
  const t = texts(api.playerSection(m)).join("|");
  for (const s of ["Jugadores", "Pts", "Reb", "Asist", "Triples", "Ana Uno · 34'", "Bea Dos · 34' · duda", "+23,5 · 53 %"]) {
    assert.ok(t.includes(s), `falta ${s} en ${t}`);
  }
  assert.ok(!t.includes("Rem"));                                   // nada de columnas de fútbol
  assert.ok(t.includes("lesionados de ESPN"));
});

test("Euroliga: misma tabla, sin lesionados de ESPN (no hay parte) y con aviso de la fecha", () => {
  const m = { group: "basket", div: "EUR", home: "Zorros", away: "Lobos", np_players: { home: [row("Ana Uno")], away: [] } };
  const t = texts(api.playerSection(m)).join("|");
  assert.ok(t.includes("Pts") && t.includes("Ana Uno · 34'") && t.includes("+23,5 · 53 %"));
  assert.ok(!t.includes("lesionados de ESPN") && t.includes("sin parte de lesionados"));
});

test("ACB: como la Euroliga (sin lesionados) y ⭐ medida desde 2025/26", () => {
  const m = { group: "basket", div: "ACB", home: "Zorros", away: "Lobos", np_players: { home: [], away: [row("Ana Uno")] } };
  const t = texts(api.playerSection(m)).join("|");
  assert.ok(t.includes("Pts") && t.includes("Ana Uno · 34'") && t.includes("+23,5 · 53 %"));
  assert.ok(!t.includes("lesionados de ESPN") && t.includes("sin parte de lesionados"));
  assert.ok(t.includes("(2025/26 a la actual)") && !t.includes("2024/25"));
  const eur = texts(api.playerSection({ ...m, div: "EUR" })).join("|");
  assert.ok(eur.includes("(2024/25 a la actual)"));
});

test("NBA sin np_players: sin sección; el fútbol sigue leyendo pp_players", () => {
  assert.equal(api.playerSection({ group: "basket", home: "A", away: "B" }), null);
  assert.equal(api.playerSection({ group: "basket", home: "A", away: "B", pp_players: { home: [row("X")] } }), null);
  const foot = { group: "men", home: "A", away: "B", pp_players: { home: [{ name: "Fut", last_date: "2026-12-01", stats: {
    shots_player: { lam: 2.1, line: 1.5, p: 0.6, edge: true } } }] } };
  const t = texts(api.playerSection(foot)).join("|");
  assert.ok(t.includes("Rem") && t.includes("Fut") && !t.includes("Fut ·"));
});

test("Fútbol, mercados nuevos pp-v1: columnas G+A/Tarjeta/Faltas/Faltas rec./Paradas, ⭐ solo en las validadas", () => {
  const s = (line, p, edge) => ({ lam: 1.2, line, p, edge });
  const field = { name: "Delantera", last_date: "2026-12-01", low_sample: false, stats: {
    shots_player: s(1.5, 0.55, true), ga_player: s(0.5, 0.41, true), cards_player: s(0.5, 0.18, false),
    fouls_c_player: s(0.5, 0.62, true), fouls_d_player: s(1.5, 0.47, true) } };
  const gk = { name: "Portera", last_date: "2026-12-01", low_sample: false, stats: { saves_player: s(2.5, 0.52, true) } };
  const foot = { group: "men", home: "A", away: "B", pp_players: { home: [field, gk], away: [] } };
  const sec = api.playerSection(foot);
  const t = texts(sec).join("|");
  for (const x of ["G+A", "Tarjeta", "Faltas", "Faltas rec.", "Paradas", "+2,5 · 52 %", "+0,5 · 18 %"]) {
    assert.ok(t.includes(x), `falta ${x} en ${t}`);
  }
  // Tarjeta sin ⭐: su cabecera no lleva estrella
  const th = (label) => JSON.stringify(sec).split('"tag":"th"').find((x) => x.includes(`"${label}"`));
  assert.ok(!th("Tarjeta").includes("⭐") && th("Paradas").includes("⭐") && th("G+A").includes("⭐"));
});
