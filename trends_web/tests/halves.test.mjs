// Mitades en la web (17-dic): píldora "marca en la 1ª parte" (con ⭐ solo si hay ventaja medida; sin
// ella sale igual, criterio del 17-dic); las fichas sin
// mitades (Europa, copas, femenino) no pintan esas tarjetas. node --test trends_web/tests/halves.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync(new URL("../site/app.js", import.meta.url), "utf8");
const pick = (re) => { const m = src.match(re); assert.ok(m, `no está en app.js: ${re}`); return m[0]; };
const code = [
  pick(/const STAT_NAMES = [\s\S]*?const statNames = [^\n]*\n/),
  pick(/const PILL_MIN[\s\S]*?(?=\n\/\/ Un fallo al montar)/),
].join("\n");
const el = (tag, props = {}, ...kids) => ({ tag, text: props.text, kids });
const num = (x) => String(x).replace(".", ",");
const api = new Function("el", "num", `${code}; return { matchPills, statNames, HALF_STATS };`)(el, num);
const flat = (body) => body.map((x) => (typeof x === "string" ? x : x.text)).join("");

const blk = (label, lines) => ({ label, lines });
const ficha = (htLabel) => ({ home: "Ciudad A", away: "Ciudad B", group: "men", stats: {
  ht_goals: { available: true, blocks: { home: blk(htLabel, [[0.5, 0.66, 0.6], [1.5, 0.3, 0.3]]),
                                         away: blk("solo referencia", [[0.5, 0.7, 0.6]]) } } } });

test("mitad: «marca en la 1ª parte»; con ventaja medida lleva ⭐, sin ella sale igual sin ⭐", () => {
  const p = api.matchPills(ficha("ventaja medida"));
  assert.equal(p.length, 2);                               // el visitante (solo referencia) también sale
  assert.deepEqual(p.map((x) => [x.side, x.star]), [["away", false], ["home", true]]);
  assert.equal(flat(p[1].body), "Ciudad A marca en la 1ª parte");
  const ref = api.matchPills(ficha("solo referencia"));
  assert.equal(ref.length, 2);
  assert.ok(ref.every((x) => !x.star));
});

test("total de mitades sin ⭐ (ningún mercado validado): las píldoras por equipo salen igual", () => {
  const m = { home: "Ciudad A", away: "Ciudad B", group: "men", stats: {
    h2_goals: { available: true, blocks: { home: blk("solo referencia", [[0.5, 0.75], [1.5, 0.4]]),
                                           away: blk("solo referencia", [[0.5, 0.95]]),
                                           total: blk("solo referencia", [[1.5, 0.7]]) } } } };
  const p = api.matchPills(m);
  assert.equal(p.length, 1);                               // el total nunca da píldora; 95 % se pasa del 90
  assert.equal(flat(p[0].body), "Ciudad A marca en la 2ª parte");
  assert.equal(p[0].star, false);
});

test("las tarjetas de mitades solo salen si la ficha las trae", () => {
  const keys = (m) => Object.keys(api.statNames(m)).filter((k) => !api.HALF_STATS.includes(k) || m.stats[k]);
  assert.ok(keys(ficha("ventaja medida")).includes("ht_goals"));
  assert.ok(!keys({ group: "uefa", stats: {} }).includes("ht_goals"));
});
