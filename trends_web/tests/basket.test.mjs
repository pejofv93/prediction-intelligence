// Fichas de baloncesto en la web: node --test trends_web/tests/basket.test.mjs
// Grupo "Baloncesto · Euroliga", sus estadísticas (puntos, rebotes, asistencias, triples) y píldoras
// con las MISMAS reglas que las ligas de fútbol. Se evalúan los trozos de app.js que lo deciden, con
// un el() de mentira (sin DOM). Equipos inventados.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync(new URL("../site/app.js", import.meta.url), "utf8");
const pick = (re) => { const m = src.match(re); assert.ok(m, `no está en app.js: ${re}`); return m[0]; };
const code = [
  pick(/const DIV_NAMES = \{[\s\S]*?\};/),
  pick(/const STAT_NAMES = [\s\S]*?const statNames = [^\n]*\n/),
  pick(/const isWomen[\s\S]*?const groupKey = [^\n]*\n/),
  pick(/const PILL_MIN[\s\S]*?(?=\nfunction sideLine)/),
].join("\n");
const el = (tag, props = {}, ...kids) => ({ tag, text: props.text, kids });
const num = (x) => String(x).replace(".", ",");
const api = new Function("el", "num",
  `${code}; return { statNames, groupTitle, groupKey, matchPills, isBasket, safeGroups, BASKET_FAIL };`)(el, num);

const blk = (label, lines) => ({ label, highlight: label === "ventaja medida", lines });
function basketMatch(over = {}) {
  const stats = {};
  for (const s of ["pts", "reb", "ast", "fg3m"]) {
    stats[s] = { available: true, blocks: {
      home: blk("solo referencia", [[70.5, 0.8], [80.5, 0.5]]),
      away: blk("solo referencia", [[70.5, 0.8], [80.5, 0.5]]),
      total: blk("ventaja medida", [[150.5, 0.8], [160.5, 0.7]]) } };
  }
  return { group: "basket", div: "EUR", league_name: "Euroliga", home: "Zorrovia Norte",
           away: "Quimeria Valle", low_sample: false, stats, ...over };
}

test("grupo propio: Baloncesto · Euroliga, sin mezclarse con una liga de fútbol", () => {
  const m = basketMatch();
  assert.equal(api.groupTitle(m), "Baloncesto · Euroliga");
  assert.equal(api.groupKey(m), "basket:EUR");
  assert.equal(api.groupTitle({ ...m, league_name: undefined }), "Baloncesto · Euroliga");
  assert.deepEqual(Object.keys(api.statNames(m)), ["pts", "reb", "ast", "fg3m"]);
  assert.equal(api.statNames({ group: "men" }).corners, "Córners");
  assert.equal(api.groupKey({ group: "men", div: "SP1" }), "SP1");
});

test("píldoras: todos los mercados por equipo (⭐ solo si ventaja medida), línea más alta entre 60 y 90 %", () => {
  const m = basketMatch();
  // Criterio del 17-dic: "solo referencia" también da píldora (sin ⭐); el total nunca.
  const ref = api.matchPills(m);
  assert.equal(ref.length, 5);
  assert.ok(ref.every((x) => x.star === false && x.p === 0.8));
  for (const s of ["pts", "reb", "ast", "fg3m"])
    for (const side of ["home", "away"]) m.stats[s].blocks[side] = blk("solo referencia", [[80.5, 0.5]]);
  assert.deepEqual(api.matchPills(m), []);              // el total no da píldora, aunque tenga ventaja
  m.stats.reb.blocks.home = blk("solo referencia", [[30.5, 0.66]]);
  m.stats.pts.blocks.home = blk("ventaja medida", [[75.5, 0.86], [80.5, 0.71], [85.5, 0.55], [90.5, 0.3]]);
  m.stats.fg3m.blocks.away = blk("ventaja medida", [[7.5, 0.95], [9.5, 0.62]]);
  const out = api.matchPills(m);
  assert.equal(out.length, 3);
  assert.deepEqual(out.map((x) => [x.side, x.p, x.star]),
                   [["home", 0.71, true], ["home", 0.66, false], ["away", 0.62, true]]);   // de mayor a menor %
  const text = (b) => b.map((k) => (typeof k === "string" ? k : k.text)).join("");
  assert.equal(text(out[0].body), "Zorrovia Norte más de 80,5 puntos");
  assert.equal(text(out[1].body), "Zorrovia Norte más de 30,5 rebotes");
  assert.equal(text(out[2].body), "Quimeria Valle más de 9,5 triples");
  assert.deepEqual(api.matchPills({ ...m, low_sample: true }), []);
});

test("como mucho 5 píldoras", () => {
  const m = basketMatch();
  for (const s of ["pts", "reb", "ast"]) {
    m.stats[s].blocks.home = blk("ventaja medida", [[10.5, 0.7]]);
    m.stats[s].blocks.away = blk("ventaja medida", [[10.5, 0.65]]);
  }
  assert.equal(api.matchPills(m).length, 5);
});

// Condición del usuario (25-nov): un fallo al montar el baloncesto no tumba la lista de partidos.
test("un grupo de baloncesto que falla se cambia por un aviso y el fútbol se pinta igual", () => {
  const futbol = { group: "men", div: "SP1", home: "Ciudad A", away: "Ciudad B" };
  const groups = [["SP1", [futbol]], ["basket:EUR", [basketMatch()]]];
  const warn = console.warn;
  console.warn = () => {};
  try {
    const out = api.safeGroups(groups, (key, ms) => {
      if (key.startsWith("basket")) throw new TypeError("ficha mal formada");
      return el("div", { text: key });
    });
    assert.equal(out.length, 2);
    assert.equal(out[0].text, "SP1");                       // el fútbol, como siempre
    assert.equal(out[1].tag, "p");
    assert.equal(out[1].text, api.BASKET_FAIL);             // el aviso en lugar del baloncesto
    // un fallo en un grupo de fútbol sigue saliendo como antes (no se tapa)
    assert.throws(() => api.safeGroups([["SP1", [futbol]]], () => { throw new Error("x"); }));
  } finally {
    console.warn = warn;
  }
});

test("24-dic: sin ⭐ en rebotes de baloncesto ni en la línea añadida por la ficha", () => {
  const m = basketMatch();
  for (const s of ["pts", "reb", "ast", "fg3m"])        // fuera las píldoras de 80 % del partido base
    for (const side of ["home", "away"]) m.stats[s].blocks[side] = blk("solo referencia", [[80.5, 0.5]]);
  m.stats.reb.blocks.home = blk("ventaja medida", [[40.5, 0.75]]);
  m.stats.ast.blocks.home = blk("ventaja medida", [[20.5, 0.74, null, null, 1]]);   // añadida
  m.stats.pts.blocks.home = blk("ventaja medida", [[70.5, 0.73]]);
  const byP = Object.fromEntries(api.matchPills(m).map((x) => [x.p, x.star]));
  assert.deepEqual([byP[0.75], byP[0.74], byP[0.73]], [false, false, true]);
});

test("24-dic: la ★ destacada nunca cae en una línea añadida", () => {
  const pts = (p, l) => (p == null || l == null ? null : Math.round((p - l) * 100));
  const fn = new Function("pts", `${pick(/const STANDOUT_PTS[\s\S]*?return best;\s*\}/)}; return standoutLine;`)(pts);
  const b = { highlight: true, lines: [[5.5, 0.70, 0.55, 100], [6.5, 0.50, 0.20, 100, 1]] };
  assert.deepEqual(fn(b), { ln: 5.5, gap: 15 });
  assert.equal(fn({ highlight: true, lines: [[6.5, 0.50, 0.20, 100, 1]] }), null);
});
