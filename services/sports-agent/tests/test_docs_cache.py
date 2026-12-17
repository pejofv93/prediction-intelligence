"""Copia incremental de las fichas (match_preview_docs_cache, 17-dic, cuota gratis de Firestore): carga
completa la primera vez, después solo lo escrito desde la copia (loaded_at), recuento de seguridad y
recarga completa si algo no cuadra. Sin red ni Firestore: io de mentira en memoria."""
from datetime import datetime, timedelta, timezone

import pytest

from analyzers import match_preview_docs_cache as dc
from analyzers import player_preview as pp

NOW = datetime(2026, 12, 17, 16, 0, tzinfo=timezone.utc)


class FakeIO:
    """Colección en memoria {id: doc} + la copia (estado y trozos). Cuenta lo leído como Firestore."""

    def __init__(self, coll_docs):
        self.coll = dict(coll_docs)
        self.meta, self.chunks = {}, {}
        self.reads = {"meta": 0, "chunks": 0, "full": 0, "changed": 0, "count": 0}
        self.puts = 0
        self.count_fails = False

    def get_meta(self, name):
        self.reads["meta"] += 1
        return dict(self.meta[name]) if name in self.meta else None

    def get_chunks(self, name, n):
        self.reads["chunks"] += n
        return [dict(self.chunks.get(f"{name}_{i}") or {}) for i in range(n)]

    def put(self, name, meta, chunks, old_n):
        self.puts += 1
        for i, z in enumerate(chunks):
            self.chunks[f"{name}_{i}"] = {"build": meta["build"], "i": i, "z": z}
        for i in range(len(chunks), old_n):
            self.chunks.pop(f"{name}_{i}", None)
        self.meta[name] = dict(meta)

    def full_read(self, src):
        for k, d in self.coll.items():
            if src.keep(d):
                self.reads["full"] += 1
                yield k, d

    def changed_since(self, coll, cut, limit):
        out = [(k, d) for k, d in self.coll.items() if d.get(dc.STAMP, "") >= cut][:limit]
        self.reads["changed"] += len(out)
        return out

    def count(self, src):
        if self.count_fails:
            raise RuntimeError("FailedPrecondition")
        self.reads["count"] += 1
        return sum(1 for d in self.coll.values() if src.keep(d))

    def total(self):
        return sum(self.reads.values())

    def reset(self):
        self.reads = {k: 0 for k in self.reads}


def _src():
    return dc.Source("prueba", "hl_team_stats", [("group", "==", "women"), ("season", "in", ["2025", 2025])],
                     dc.project_fields(("group", "season", "date", "x")))


def _doc(i, group="women", season=2025, stamp=None, x=0):
    d = {"group": group, "season": season, "date": f"2026-12-{i % 28 + 1:02d}", "x": x, "pesado": "z" * 50}
    if stamp:
        d[dc.STAMP] = stamp
    return d


def _base(n=50):
    return {str(i): _doc(i) for i in range(n)} | {"otro": _doc(1, group="uefa"), "viejo": _doc(2, season=2023)}


def test_primera_vez_completa_y_guarda_solo_con_save():
    io = FakeIO(_base())
    docs, info = dc.load(_src(), NOW, save=False, io=io)
    assert info["modo"] == "completa" and len(docs) == 50 and io.puts == 0
    assert "pesado" not in docs["0"] and docs["0"]["x"] == 0           # solo los campos de la ficha
    docs, info = dc.load(_src(), NOW, save=True, io=io)
    assert info["modo"] == "completa" and io.puts == 1
    assert io.meta["prueba"]["cut"] == "2026-12-17T15:30:00Z" and io.meta["prueba"]["docs"] == 50


def test_incremental_lee_solo_lo_nuevo():
    io = FakeIO(_base(2000))
    dc.load(_src(), NOW, save=True, io=io)
    io.reset()
    later = NOW + timedelta(hours=12)
    io.coll["nuevo"] = _doc(5, stamp="2026-12-17T20:00:00Z", x=7)                     # cargado después
    io.coll["0"] = _doc(0, stamp="2026-12-17T21:00:00Z", x=3)                         # actualizado
    io.coll["fuera"] = _doc(9, group="cups", stamp="2026-12-17T21:00:00Z")            # otro grupo
    docs, info = dc.load(_src(), later, save=True, io=io)
    assert info["modo"] == "incremental" and len(docs) == 2001
    assert docs["nuevo"]["x"] == 7 and docs["0"]["x"] == 3 and "fuera" not in docs
    assert io.reads["full"] == 0 and io.reads["changed"] == 3 and io.total() < 15
    assert io.puts == 2                                                              # cambió: se guarda
    io.reset()
    docs, info = dc.load(_src(), later + timedelta(hours=12), save=True, io=io)     # sin cambios
    assert info["modo"] == "incremental" and len(docs) == 2001 and io.puts == 2 and io.reads["changed"] == 0


def test_doc_que_sale_del_filtro_se_quita():
    io = FakeIO(_base())
    dc.load(_src(), NOW, save=True, io=io)
    io.coll["3"] = _doc(3, group="uefa", stamp="2026-12-17T20:00:00Z")
    docs, info = dc.load(_src(), NOW + timedelta(hours=6), save=True, io=io)
    assert info["modo"] == "incremental" and "3" not in docs and len(docs) == 49


def test_recuento_distinto_recarga_completa():
    """Un documento escrito sin loaded_at (p. ej. un script) no lo ve la lectura incremental."""
    io = FakeIO(_base())
    dc.load(_src(), NOW, save=True, io=io)
    io.coll["sin_marca"] = _doc(4)
    io.reset()
    docs, info = dc.load(_src(), NOW + timedelta(hours=6), save=True, io=io)
    assert info["modo"] == "completa" and "sin_marca" in docs and info["motivo"].startswith("recuento distinto")


def test_sin_recuento_se_acepta_la_incremental():
    io = FakeIO(_base())
    dc.load(_src(), NOW, save=True, io=io)
    io.count_fails = True
    io.reset()
    docs, info = dc.load(_src(), NOW + timedelta(hours=6), save=True, io=io)
    assert info["modo"] == "incremental" and info["recuento"] == "no disponible" and io.reads["full"] == 0


@pytest.mark.parametrize("cambio", ["semana", "filtro", "trozo", "version"])
def test_recarga_completa(cambio, monkeypatch):
    io = FakeIO(_base())
    dc.load(_src(), NOW, save=True, io=io)
    now, src = NOW + timedelta(hours=6), _src()
    if cambio == "semana":
        now = NOW + dc.full_every("prueba") + timedelta(minutes=1)
    elif cambio == "filtro":
        src = dc.Source("prueba", "hl_team_stats", [("group", "==", "women"), ("season", "in", [2026])],
                        src.project)
    elif cambio == "trozo":
        io.chunks["prueba_0"]["build"] = "otra"                     # escritura a medias
    else:
        monkeypatch.setattr(dc, "VERSION", dc.VERSION + 1)
    io.reset()
    _, info = dc.load(src, now, save=True, io=io)
    assert info["modo"] == "completa"


def test_trozos_por_debajo_del_limite_y_sobrantes_borrados(monkeypatch):
    import random
    rnd = random.Random(1)
    io = FakeIO({str(i): {**_doc(i), "x": rnd.random()} for i in range(3000)})
    monkeypatch.setattr(dc, "CHUNK_BYTES", 10_000)
    docs, _ = dc.load(_src(), NOW, save=True, io=io)
    n = io.meta["prueba"]["n"]
    assert n > 1 and all(len(c["z"]) <= 10_000 for c in io.chunks.values())
    again, info = dc.load(_src(), NOW + timedelta(hours=1), save=False, io=io)
    assert info["modo"] == "incremental" and again == docs
    for k in list(io.coll)[:2900]:
        del io.coll[k]
    dc.load(_src(), NOW + timedelta(hours=2), save=True, io=io)        # recuento distinto → completa
    assert io.meta["prueba"]["n"] < n and len(io.chunks) == io.meta["prueba"]["n"]


def _box(mid, fv=2, assists=True):
    def pl(pid, mins, sub=False, **st):
        p = {"player_id": pid, "name": f"J{pid}", "position": "Forward", "is_substitute": sub, "minutes": mins,
             "shots_total": st.get("s", 2), "shots_on_target": st.get("o", 1), "goals": st.get("g", 0),
             "rating": 7.1, "xg": 0.3}
        if assists:
            p.update(assists=st.get("a", 1), yellows=1, reds=0, fouls_committed=3, fouls_drawn=None, saves=0)
        return p
    return {"match_id": mid, "div": "SP1", "season": "2627", "date": "2026-12-01", "fields_version": fv,
            "home_team": "A", "away_team": "B", "source": "highlightly",
            "teams": [{"side": "home", "team_id": 10, "team": "A", "totals": {},
                       "players": [pl(1, 90), pl(2, 0), {"player_id": None, "minutes": 30}, pl(3, 130, sub=True)]},
                      {"side": "away", "team_id": 20, "team": "B", "totals": {},
                       "players": [pl(4, 45, g=1, a=0), pl(5, 90, s=0, o=0)]}]}


@pytest.mark.parametrize("fv,assists", [(2, True), (1, True), (2, False), (1, False)])
def test_box_reducido_da_lo_mismo_al_modelo(fv, assists):
    d = _box(7, fv, assists)
    back = dc.unproject_box(dc.project_box(d))
    assert pp.games_from_docs([back]) == pp.games_from_docs([d])
    assert pp.games_from_docs([back], stats=pp.ALL_STATS) == pp.games_from_docs([d], stats=pp.ALL_STATS)
    assert pp.lineups_from_docs([back]) == pp.lineups_from_docs([d])


def test_box_incompleto_cuenta_pero_el_modelo_lo_descarta():
    d = {**_box(8), "teams": _box(8)["teams"][:1]}
    back = dc.unproject_box(dc.project_box(d))
    assert pp.games_from_docs([back]) == pp.games_from_docs([d]) == []


def test_cargador_marca_loaded_at_solo_en_las_colecciones_copiadas():
    from collectors import highlightly_loader as hl
    out = hl._stamped("hl_match_players", {"1": {"a": 1}})
    assert out["1"]["a"] == 1 and out["1"][dc.STAMP] >= "2026-01-01T00:00:00Z"
    assert dc.STAMP in hl._stamped("hl_team_stats", {"1": {}})["1"]
    assert dc.STAMP in hl._stamped("hl_uefa_match_players", {"1": {}})["1"]
    assert hl._stamped("hl_matches", {"1": {"a": 1}}) == {"1": {"a": 1}}
    assert hl._stamped("hl_load_state", {"x": {}}) == {"x": {}}


def test_copas_y_europa_usan_la_copia_y_solo_guardan_si_escriben(monkeypatch):
    from analyzers import match_preview_players_ref as pr
    calls = []

    def fake_load(src, now, save=False, io=None):
        calls.append((src.name, src.where, save))
        return ({"7": dc.project_box(_box(7))} if src.coll == pr.PLAYERS else {}), {}
    monkeypatch.setattr(dc, "load", fake_load)
    fx = [{"match_id": "m", "date": "2026-12-20", "home_id": 10, "away_id": 20}]
    pr.load_and_build(fx, NOW, save=True)
    assert calls == [("hl_match_players", [("season", "in", ["2526", 2526, "2627", 2627])], True),
                     ("hl_uefa_match_players", [("season", "==", "2627")], True)]
    calls.clear()
    import asyncio
    asyncio.run(pr.for_previews([{"match_id": "m", "date": "2026-12-20", "hl_home_id": 10, "hl_away_id": 20}],
                                NOW, True, None, {"errors": []}, "prueba"))
    assert [c[2] for c in calls] == [False, False]                    # por defecto no guarda


def test_fichas_de_liga_usan_la_copia_filtrada_por_liga(monkeypatch):
    from analyzers import match_preview_store as st
    from analyzers.match_preview import LABEL_EDGE
    other = {**_box(9), "div": "E0"}
    old = {**_box(11), "season": "2425"}
    monkeypatch.setattr(dc, "load", lambda src, now, save=False, io=None: (
        {k: dc.project_box(d) for k, d in (("7", _box(7)), ("9", other), ("11", old))}, {}))
    monkeypatch.setattr(st, "_get_doc", lambda coll, doc_id: {"labels": {"shots_ov": LABEL_EDGE}})
    seen = []
    real = pp.games_from_docs
    monkeypatch.setattr(pp, "games_from_docs", lambda docs: seen.append(list(docs)) or real(seen[-1]))
    fx = [{"div": "SP1", "home_team": "A", "away_team": "B"}]
    hist, names, hl_of, labels = st._pp_load(fx, NOW)
    assert [d["match_id"] for d in seen[0]] == [7]                     # solo SP1 y temporadas recientes
    assert names[1] == "J1" and labels == {"shots_ov": LABEL_EDGE}


def test_cambios_de_otro_grupo_avanzan_el_corte():
    io = FakeIO(_base())
    dc.load(_src(), NOW, save=True, io=io)
    io.coll["liga"] = _doc(6, group="league", stamp="2026-12-17T20:00:00Z")
    _, info = dc.load(_src(), NOW + timedelta(hours=10), save=True, io=io)
    assert info["cambiados"] == 1 and io.puts == 2
    io.reset()
    _, info = dc.load(_src(), NOW + timedelta(hours=24), save=True, io=io)
    assert info["cambiados"] == 0 and io.reads["changed"] == 0


def test_recargas_semanales_repartidas():
    names = ["hl_match_players", "hl_uefa_match_players", "hl_team_stats_uefa", "hl_team_stats_women"]
    hours = {n: dc.full_every(n) for n in names}
    assert all(dc.FULL_EVERY <= h < dc.FULL_EVERY + timedelta(hours=96) for h in hours.values())
    assert len({h.days for h in hours.values()}) > 1
