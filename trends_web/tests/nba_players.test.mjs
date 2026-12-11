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

test("NBA sin np_players: sin sección; el fútbol sigue leyendo pp_players", () => {
  assert.equal(api.playerSection({ group: "basket", home: "A", away: "B" }), null);
  assert.equal(api.playerSection({ group: "basket", home: "A", away: "B", pp_players: { home: [row("X")] } }), null);
  const foot = { group: "men", home: "A", away: "B", pp_players: { home: [{ name: "Fut", last_date: "2026-12-01", stats: {
    shots_player: { lam: 2.1, line: 1.5, p: 0.6, edge: true } } }] } };
  const t = texts(api.playerSection(foot)).join("|");
  assert.ok(t.includes("Rem") && t.includes("Fut") && !t.includes("Fut ·"));
});
