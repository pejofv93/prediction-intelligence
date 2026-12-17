// Mitades en la web (17-dic): píldora "marca en la 1ª parte" solo con ventaja medida; las fichas sin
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

test("mitad con ventaja medida: «marca en la 1ª parte»; sin ventaja, nada", () => {
  const p = api.matchPills(ficha("ventaja medida"));
  assert.equal(p.length, 1);
  assert.equal(flat(p[0].body), "Ciudad A marca en la 1ª parte");
  assert.equal(api.matchPills(ficha("solo referencia")).length, 0);
});

test("las tarjetas de mitades solo salen si la ficha las trae", () => {
  const keys = (m) => Object.keys(api.statNames(m)).filter((k) => !api.HALF_STATS.includes(k) || m.stats[k]);
  assert.ok(keys(ficha("ventaja medida")).includes("ht_goals"));
  assert.ok(!keys({ group: "uefa", stats: {} }).includes("ht_goals"));
});
