"""recalib_wf: Platt walk-forward sin mirar el futuro y que corrige una sobreconfianza conocida."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "ops"))
import recalib_wf as rw  # noqa: E402


def _rows(n=4000, seed=1):
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        p_true = rnd.uniform(0.2, 0.8)
        p_model = rw.sigmoid(1.6 * rw.logit(p_true))          # sobreconfiado: más extremo que la verdad
        out.append(("S", "L", "m", 1.5, int(rnd.random() < p_true), p_true, p_model, f"g{i}"))
    return out


def test_identidad_si_ya_calibrado():
    rnd = random.Random(3)
    ps = [rnd.uniform(0.1, 0.9) for _ in range(5000)]
    ys = [int(rnd.random() < p) for p in ps]
    a, b = rw.platt_fit(ps, ys)
    assert abs(a) < 0.1 and abs(b - 1) < 0.1


def test_corrige_sobreconfianza_y_baja_brier():
    rows = _rows()
    ev = rw.walk_forward(rows, lambda r: r[2])
    assert len(ev) == len(rows) - round(len(rows) / rw.BLOCKS)      # el primer trozo solo entrena
    s = rw.summary(ev)["m"]
    assert s["brier_after"] < s["brier_before"]
    a, b, n = rw.final_params(rows, lambda r: r[2])["m"]
    assert abs(b - 1 / 1.6) < 0.1 and n == len(rows)


def test_sin_mirar_el_futuro():
    rows = _rows(1000)
    ev1 = rw.walk_forward(rows, lambda r: r[2], min_train=100)
    cambiado = rows[:-50] + [r[:4] + (1 - r[4],) + r[5:] for r in rows[-50:]]
    ev2 = rw.walk_forward(cambiado, lambda r: r[2], min_train=100)
    n_fijo = round(9 * 1000 / 10) - 100                           # filas anteriores al último trozo
    assert [x[3] for x in ev1[:n_fijo]] == [x[3] for x in ev2[:n_fijo]]


def test_pocas_filas_sin_cambio():
    rows = _rows(100)
    assert rw.final_params(rows, lambda r: r[2])["m"] is None
    assert all(pb == pa for _, _, pb, pa in rw.walk_forward(rows, lambda r: r[2]))
    assert any("pocas filas" in ln for ln in rw.report("t", [], {"m": None}))


def test_correccion_de_tramo_monotona_y_walk_forward():
    import random
    random.seed(3)
    # filas con p en 0,6-0,7 que aciertan 3 puntos menos de lo previsto; fuera del tramo, calibradas
    rows = []
    for k in range(4000):
        p = random.uniform(0.3, 0.9)
        real = p - 0.03 if 0.6 <= p < 0.7 else p
        rows.append(("s", "L", "m", 0.5, int(random.random() < real), None, p, k))
    d, n = rw.band_fit([r[6] for r in rows], [r[4] for r in rows])
    assert 0.0 < d < 0.06 and n > 500
    ps = [rw.band_apply(x / 1000, (d, n)) for x in range(500, 800)]
    assert ps == sorted(ps)                                         # sin cambios de orden
    assert rw.band_apply(0.65, (d, n)) == 0.65 - d and rw.band_apply(0.8, (d, n)) == 0.8
    ev = rw.walk_forward(rows, lambda r: r[2], fit=rw.band_fit, app=rw.band_apply)
    lines = rw.report("t", ev, rw.final_params(rows, lambda r: r[2], fit=rw.band_fit), fmt=rw.fmt_band,
                      formula="tramo", first_bin=2)
    assert any("d=+" in ln for ln in lines)
