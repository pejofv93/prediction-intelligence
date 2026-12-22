"""SOLO LECTURA. Desglose del uso de Firestore para dejarlo dentro de la cuota gratuita
(50.000 lecturas/día, 1 GiB guardado). No escribe nada en ningún sitio.

1. Lecturas por proceso: lecturas por minuto de Cloud Monitoring (document/read_count) de los
   últimos DAYS días, repartidas entre lo que estaba en marcha en ese minuto:
     - ejecuciones de GitHub Actions (nombre del workflow, inicio → fin), por la API de GitHub;
     - peticiones a Cloud Run (servicio + ruta sin parámetros, inicio → inicio + latencia), por
       los logs de peticiones de Cloud Logging, si existen.
   Si en un minuto hay varios procesos a la vez, sus lecturas se reparten a partes iguales: es una
   aproximación, que luego se contrasta con el código. Si no hay ninguno, va a «sin proceso detectado».
2. Lecturas por método de la API (RunQuery, BatchGetDocuments, RunAggregationQuery…) y etiquetas
   de las métricas de lecturas y de consultas.
3. Tamaño por colección: número de documentos (count(), 1 lectura por cada 1.000) y una muestra
   de SAMPLE documentos (los primeros y los últimos por id) con la que se estima, con las fórmulas
   de tamaño de Firestore, lo que ocupan los datos y los índices de un solo campo. Para cada
   colección, los campos de primer nivel que más índice generan.
4. Base de datos (ubicación, edición, PITR), índices compuestos y excepciones de índice existentes.

Coste de la consulta: unas pocas miles de lecturas una sola vez (menos de 0,01 €).
Al log PÚBLICO solo van nombres de colección y de campo (los del código; los que no parecen
nombres de código salen como «<dinámico>»), nombres de workflow, rutas sin parámetros y números.
Nada de ids de documento ni valores.

Entorno: TOKEN (gcloud auth print-access-token), PROJECT, DAYS, SAMPLE, GH_TOKEN, GH_REPO,
FIRESTORE_COLLECTION_PREFIX, PARTS (lista separada por comas de 1,2,3,4; por defecto todas).
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

TOKEN = os.environ.get("TOKEN", "")
PROJECT = os.environ.get("PROJECT", "prediction-intelligence")
DAYS = int(os.environ.get("DAYS", "3"))
SAMPLE = int(os.environ.get("SAMPLE", "40"))
GH_TOKEN = os.environ.get("GH_TOKEN", "")
GH_REPO = os.environ.get("GH_REPO", "")
PREFIX = os.environ.get("FIRESTORE_COLLECTION_PREFIX", "")
PARTS = set((os.environ.get("PARTS") or "1,2,3,4").split(","))
MON = f"https://monitoring.googleapis.com/v3/projects/{PROJECT}"
FS_ADMIN = f"https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)"
FREE_READS = 50_000
GIB = 1024 ** 3
NAME_OK = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")


def _get(url: str, token: str = "", headers: dict | None = None):
    h = {"Authorization": f"Bearer {token or TOKEN}"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": {"code": e.code}}
    except Exception as e:  # red
        return {"error": {"code": type(e).__name__}}


def _post(url: str, body: dict):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": {"code": e.code}}


def _ts(s: str) -> datetime:
    s = s.replace("Z", "+00:00")
    if "." in s:  # nanosegundos → microsegundos
        head, tail = s.split(".", 1)
        frac, tz = re.match(r"(\d+)(.*)", tail).groups()
        s = f"{head}.{frac[:6]}{tz}"
    return datetime.fromisoformat(s)


def _fmt(n: float) -> str:
    return f"{n:,.0f}".replace(",", ".")


def _window() -> tuple[datetime, datetime]:
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    return end - timedelta(days=DAYS), end


# ───────────────────────── 1. lecturas por proceso ─────────────────────────

def reads_per_minute(start: datetime, end: datetime) -> dict[datetime, float]:
    out: dict = {}
    params = [("filter", 'metric.type="firestore.googleapis.com/document/read_count"'),
              ("interval.startTime", start.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("interval.endTime", end.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("aggregation.alignmentPeriod", "60s"),
              ("aggregation.perSeriesAligner", "ALIGN_SUM"),
              ("aggregation.crossSeriesReducer", "REDUCE_SUM")]
    token = ""
    while True:
        q = params + ([("pageToken", token)] if token else [])
        d = _get(f"{MON}/timeSeries?" + urllib.parse.urlencode(q))
        if "error" in d:
            print(f"  sin acceso a Cloud Monitoring: {d['error']['code']}")
            return out
        for s in d.get("timeSeries", []):
            for p in s.get("points", []):
                v = p["value"]
                t = _ts(p["interval"]["endTime"]).replace(second=0, microsecond=0) - timedelta(minutes=1)
                out[t] = out.get(t, 0.0) + float(v.get("int64Value", v.get("doubleValue", 0)))
        token = d.get("nextPageToken", "")
        if not token:
            return out


def gh_runs(start: datetime) -> list[tuple[str, datetime, datetime]]:
    """Ejecuciones de GitHub día a día (la API corta cada búsqueda en 1.000 resultados)."""
    if not (GH_TOKEN and GH_REPO):
        print("  sin GH_TOKEN/GH_REPO: no se cruzan los workflows")
        return []
    out = []
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    end = datetime.now(timezone.utc)
    while day <= end:
        created = f"{day:%Y-%m-%dT%H:%M:%SZ}..{day + timedelta(days=1) - timedelta(seconds=1):%Y-%m-%dT%H:%M:%SZ}"
        for page in range(1, 11):
            url = (f"https://api.github.com/repos/{GH_REPO}/actions/runs?per_page=100&page={page}&"
                   + urllib.parse.urlencode({"created": created}))
            d = _get(url, GH_TOKEN, {"Accept": "application/vnd.github+json"})
            runs = d.get("workflow_runs", [])
            for r in runs:
                if not r.get("run_started_at") or not r.get("updated_at"):
                    continue
                name = (r.get("path") or r.get("name") or "?").split("/")[-1].split("@")[0]
                out.append((f"GH {name}", _ts(r["run_started_at"]), _ts(r["updated_at"])))
            if len(runs) < 100:
                break
        day += timedelta(days=1)
    return out


def _norm_path(url: str) -> str:
    path = urllib.parse.urlsplit(url).path or "/"
    path = re.sub(r"/[0-9a-fA-F-]{8,}|/\d+", "/<n>", path)
    return path[:60]


def cloud_run_requests(start: datetime, end: datetime) -> list[tuple[str, datetime, datetime]]:
    flt = (f'resource.type="cloud_run_revision" AND log_id("run.googleapis.com/requests") '
           f'AND timestamp>="{start.strftime("%Y-%m-%dT%H:%M:%SZ")}" '
           f'AND timestamp<"{end.strftime("%Y-%m-%dT%H:%M:%SZ")}"')
    out, token, pages = [], "", 0
    while pages < 60:
        body = {"resourceNames": [f"projects/{PROJECT}"], "filter": flt, "pageSize": 1000,
                "orderBy": "timestamp asc"}
        if token:
            body["pageToken"] = token
        d = _post("https://logging.googleapis.com/v2/entries:list", body)
        if "error" in d:
            print(f"  logs de peticiones de Cloud Run no disponibles: {d['error']['code']}")
            return out
        for e in d.get("entries", []):
            hr = e.get("httpRequest") or {}
            svc = ((e.get("resource") or {}).get("labels") or {}).get("service_name", "?")
            t0 = _ts(e["timestamp"])
            lat = float(str(hr.get("latency", "0s")).rstrip("s") or 0)
            out.append((f"CR {svc} {_norm_path(hr.get('requestUrl', ''))}", t0, t0 + timedelta(seconds=lat)))
        token = d.get("nextPageToken", "")
        pages += 1
        if not token:
            break
    if pages >= 60:
        print("  (logs de Cloud Run cortados a 60.000 peticiones)")
    return out


def part1() -> None:
    start, end = _window()
    print(f"\n== 1. Lecturas por proceso · {start:%Y-%m-%d %H:%M} → {end:%Y-%m-%d %H:%M} UTC ({DAYS} días)")
    per_min = reads_per_minute(start, end)
    total = sum(per_min.values())
    print(f"  lecturas en la ventana: {_fmt(total)} · media diaria {_fmt(total / DAYS)}")
    procs = gh_runs(start)
    cr = cloud_run_requests(start, end)
    print(f"  ejecuciones de GitHub: {len(procs)} · peticiones a Cloud Run: {len(cr)}")
    procs += cr
    active: dict[datetime, set] = defaultdict(set)
    runs_count: dict[str, int] = defaultdict(int)
    for name, t0, t1 in procs:
        runs_count[name] += 1
        m = t0.replace(second=0, microsecond=0)
        while m <= t1:
            active[m].add(name)
            m += timedelta(minutes=1)
    by_proc: dict[str, float] = defaultdict(float)
    shared_min: dict[str, float] = defaultdict(float)
    # Lecturas que la prioridad da a Cloud Run en minutos en que también corría un workflow
    # (p. ej. analyze en el runner llamando a /send-alert): {proceso CR: {workflow: lecturas}}.
    hidden: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for m, v in per_min.items():
        names = active.get(m)
        gh_here = {n for n in names or () if n.startswith("GH ")}
        cr_here = {n for n in names or () if n.startswith("CR ")}
        if gh_here and cr_here:
            for c in cr_here:
                for g in gh_here:
                    hidden[c][g] += v / len(cr_here) / len(gh_here)
        # Prioridad: si en ese minuto hay peticiones a Cloud Run, las lecturas son suyas (los
        # workflows que solo llaman a Cloud Run no leen); si no, de los workflows activos.
        if names and any(n.startswith("CR ") for n in names):
            names = {n for n in names if n.startswith("CR ")}
        if not names:
            by_proc["(sin proceso detectado)"] += v
            continue
        for n in names:
            by_proc[n] += v / len(names)
            if len(names) > 1:
                shared_min[n] += v / len(names)
    print(f"  {'proceso':58} {'lect./día':>11} {'% total':>8} {'ejec./día':>9} {'compartido':>10}")
    for n, v in sorted(by_proc.items(), key=lambda x: -x[1]):
        if v / DAYS < 50:
            continue
        share = shared_min.get(n, 0) / v if v else 0
        print(f"  {n[:58]:58} {_fmt(v / DAYS):>11} {v / total:>8.1%} "
              f"{runs_count.get(n, 0) / DAYS:>9.1f} {share:>10.0%}")
    rest = sum(v for v in by_proc.values() if v / DAYS < 50)
    print(f"  {'(resto, < 50 lecturas/día cada uno)':58} {_fmt(rest / DAYS):>11}")
    print("  Atribuidas a Cloud Run en minutos con un workflow corriendo a la vez (lect./día):")
    for c, _ in sorted(by_proc.items(), key=lambda x: -x[1])[:8]:
        if c not in hidden:
            continue
        top = sorted(hidden[c].items(), key=lambda x: -x[1])[:4]
        print(f"    {c[:46]:46} " + " · ".join(f"{g[3:]} {_fmt(x / DAYS)}" for g, x in top))
    # horas del día (media) para ver los picos
    by_hour = defaultdict(float)
    for m, v in per_min.items():
        by_hour[m.hour] += v
    print("  Media por hora UTC: " + " · ".join(f"{h:02d}h {_fmt(by_hour[h] / DAYS)}" for h in range(24)))


# ───────────────────────── 2. métodos y etiquetas ─────────────────────────

def _grouped(metric: str, group_by: list[str]) -> list[tuple[dict, float]]:
    start, end = _window()
    params = [("filter", f'metric.type="{metric}"'),
              ("interval.startTime", start.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("interval.endTime", end.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("aggregation.alignmentPeriod", f"{DAYS * 86400}s"),
              ("aggregation.perSeriesAligner", "ALIGN_SUM"),
              ("aggregation.crossSeriesReducer", "REDUCE_SUM")]
    params += [("aggregation.groupByFields", g) for g in group_by]
    d = _get(f"{MON}/timeSeries?" + urllib.parse.urlencode(params))
    out = []
    for s in d.get("timeSeries", []):
        tot = sum(float(p["value"].get("int64Value", p["value"].get("doubleValue", 0))) for p in s.get("points", []))
        out.append(({**s.get("metric", {}).get("labels", {}), **s.get("resource", {}).get("labels", {})}, tot))
    return sorted(out, key=lambda x: -x[1])


def part2() -> None:
    print("\n== 2. Métodos de la API y etiquetas")
    for metric in ("firestore.googleapis.com/document/read_count",
                   "firestore.googleapis.com/api/request_count",
                   "firestore.googleapis.com/query_stat/per_query/result_counts"):
        d = _get(f"{MON}/metricDescriptors/{metric}")
        keys = [l["key"] for l in d.get("labels", [])]
        print(f"  {metric.split('/', 1)[1]}: etiquetas {keys}")
    rows = _grouped("firestore.googleapis.com/api/request_count",
                    ["metric.label.api_method", "metric.label.response_code"])
    print("  Peticiones por método (media diaria):")
    for labels, v in rows[:15]:
        print(f"    {labels.get('api_method', '?'):30} {labels.get('response_code', ''):18} {_fmt(v / DAYS):>9}")
    d = _get(f"{MON}/metricDescriptors/firestore.googleapis.com/document/read_count")
    keys = [l["key"] for l in d.get("labels", [])]
    if keys:
        rows = _grouped("firestore.googleapis.com/document/read_count", [f"metric.label.{k}" for k in keys])
        print("  Lecturas por etiqueta (media diaria):")
        for labels, v in rows[:15]:
            print(f"    {json.dumps(labels)[:80]:80} {_fmt(v / DAYS):>9}")


# ───────────────────────── 3. tamaño por colección ─────────────────────────

def _str_size(s: str) -> int:
    return len(s.encode("utf-8")) + 1


def _value_size(v) -> int:
    if v is None or isinstance(v, bool):
        return 1
    if isinstance(v, (int, float)):
        return 8
    if isinstance(v, str):
        return _str_size(v)
    if isinstance(v, bytes):
        return len(v)
    if isinstance(v, dict):
        return sum(_str_size(k) + _value_size(x) for k, x in v.items())
    if isinstance(v, (list, tuple)):
        return sum(_value_size(x) for x in v)
    if hasattr(v, "latitude"):
        return 16
    if hasattr(v, "path"):  # DocumentReference
        return sum(_str_size(p) for p in v.path.split("/")) + 16
    return 8  # timestamp / DatetimeWithNanoseconds


def _index_size(name_size: int, field: str, v, out: dict, top: str) -> None:
    """Entradas de índice de un solo campo que crea Firestore por defecto (ascendente + descendente
    por cada campo no lista; array-contains por cada elemento de una lista; los mapas, por subcampo)."""
    if isinstance(v, dict):
        for k, x in v.items():
            _index_size(name_size, f"{field}.{k}", x, out, top)
        return
    if isinstance(v, (list, tuple)):
        out[top] += sum(name_size + _str_size(field) + _value_size(x) + 32 for x in v)
        return
    out[top] += 2 * (name_size + _str_size(field) + _value_size(v) + 32)


def part3() -> None:
    from google.cloud import firestore
    db = firestore.Client(project=os.environ.get("GOOGLE_CLOUD_PROJECT") or PROJECT)
    if SAMPLE <= 0:
        # Solo recuento (22-dic): count() por colección, 1 lectura por cada 1.000 documentos (mínimo
        # 1). Sin muestra ni subcolecciones: el tamaño se estima fuera con la medida anterior.
        print("\n== 3. Documentos por colección (solo count())")
        counts = []
        for c in db.collections():
            cid = c.id
            shown = cid[len(PREFIX):] if PREFIX and cid.startswith(PREFIX) else cid
            shown = shown if NAME_OK.match(shown) else "<dinámico>"
            try:
                counts.append((shown, int(c.count().get()[0][0].value)))
            except Exception as e:
                print(f"  {shown}: count falló ({type(e).__name__})")
        for shown, n in sorted(counts, key=lambda r: -r[1]):
            print(f"  {shown[:40]:40} {_fmt(n):>9}")
        total = sum(n for _, n in counts)
        print(f"  TOTAL: {_fmt(total)} documentos en {len(counts)} colecciones "
              f"(≈{sum(max(1, -(-n // 1000)) for _, n in counts)} lecturas)")
        return
    print(f"\n== 3. Tamaño por colección (muestra de hasta {SAMPLE} docs por colección; estimación)")
    rows = []
    subcols: dict[str, int] = defaultdict(int)
    for c in db.collections():
        cid = c.id
        shown = cid[len(PREFIX):] if PREFIX and cid.startswith(PREFIX) else cid
        shown = shown if NAME_OK.match(shown) else "<dinámico>"
        try:
            n = int(c.count().get()[0][0].value)
        except Exception as e:
            print(f"  {shown}: count falló ({type(e).__name__}: {str(e)[:80]})")
            continue
        try:
            docs = list(c.limit(SAMPLE).stream())
        except Exception as e:
            print(f"  {shown}: muestra falló ({type(e).__name__})")
            docs = []
        data_b = idx_b = 0
        by_field: dict = defaultdict(int)
        for i, d in enumerate(docs):
            name_size = sum(_str_size(p) for p in d.reference.path.split("/")) + 16
            fields = d.to_dict() or {}
            data_b += name_size + sum(_str_size(k) + _value_size(v) for k, v in fields.items()) + 32
            for k, v in fields.items():
                key = k if NAME_OK.match(k) else "<dinámico>"
                _index_size(name_size, k, v, by_field, key)
            if i < 3:  # subcolecciones (1 lectura por llamada)
                try:
                    scs = list(d.reference.collections())
                except Exception:
                    scs = []
                for sc in scs:
                    subcols[f"{shown}/{sc.id if NAME_OK.match(sc.id) else '<dinámico>'}"] += 1
        idx_b = sum(by_field.values())
        k = n / len(docs) if docs else 0
        rows.append((shown, n, data_b * k, idx_b * k, {f: b * k for f, b in by_field.items()}))
    tot_data = sum(r[2] for r in rows)
    tot_idx = sum(r[3] for r in rows)
    print(f"  {'colección':34} {'docs':>9} {'datos MiB':>10} {'índices MiB':>12} {'total MiB':>10} {'%':>6}")
    for shown, n, db_, ib, _ in sorted(rows, key=lambda r: -(r[2] + r[3])):
        print(f"  {shown[:34]:34} {_fmt(n):>9} {db_ / 2**20:>10.1f} {ib / 2**20:>12.1f} "
              f"{(db_ + ib) / 2**20:>10.1f} {(db_ + ib) / max(tot_data + tot_idx, 1):>6.1%}")
    print(f"  TOTAL estimado: datos {tot_data / GIB:.2f} GiB + índices de un campo {tot_idx / GIB:.2f} GiB "
          f"= {(tot_data + tot_idx) / GIB:.2f} GiB (sin índices compuestos ni subcolecciones)")
    print("  Campos que más índice generan en las 8 colecciones más grandes:")
    for shown, n, db_, ib, fields in sorted(rows, key=lambda r: -(r[2] + r[3]))[:8]:
        top = sorted(fields.items(), key=lambda x: -x[1])[:6]
        print(f"    {shown}: " + " · ".join(f"{f} {b / 2**20:.1f} MiB" for f, b in top))
    if subcols:
        print("  Subcolecciones vistas en la muestra: " + ", ".join(sorted(subcols)))
        for path in sorted({p.split("/")[-1] for p in subcols}):
            if path == "<dinámico>":
                continue
            try:
                n = int(db.collection_group(path).count().get()[0][0].value)
                print(f"    grupo {path}: {_fmt(n)} docs")
            except Exception as e:
                print(f"    grupo {path}: count falló ({type(e).__name__})")


# ───────────────────────── 4. base de datos e índices ─────────────────────────

def part4() -> None:
    print("\n== 4. Base de datos e índices")
    d = _get(FS_ADMIN)
    if "error" in d:
        print(f"  sin acceso a la configuración: {d['error']['code']}")
    else:
        keep = ("locationId", "type", "databaseEdition", "pointInTimeRecoveryEnablement",
                "versionRetentionPeriod", "deleteProtectionState", "freeTier")
        print("  " + " · ".join(f"{k}={d.get(k)}" for k in keep if k in d))
    idx = _get(f"{FS_ADMIN}/collectionGroups/-/indexes?pageSize=300")
    items = idx.get("indexes", [])
    print(f"  Índices compuestos: {len(items)}")
    per_group: dict = defaultdict(int)
    for i in items:
        g = i["name"].split("/collectionGroups/")[1].split("/")[0]
        g = g[len(PREFIX):] if PREFIX and g.startswith(PREFIX) else g
        per_group[g if NAME_OK.match(g) else "<dinámico>"] += 1
    print("    " + " · ".join(f"{g} {n}" for g, n in sorted(per_group.items(), key=lambda x: -x[1])))
    flt = urllib.parse.urlencode({"filter": "indexConfig.usesAncestorConfig:false", "pageSize": 300})
    f = _get(f"{FS_ADMIN}/collectionGroups/-/fields?{flt}")
    fields = [x for x in f.get("fields", []) if not x["name"].endswith("/fields/*")]
    print(f"  Excepciones de índice de un campo: {len(fields)}"
          + (f" (error {f['error']['code']})" if "error" in f else ""))
    ttl = [x for x in f.get("fields", []) if x.get("ttlConfig")]
    print(f"  Políticas TTL: {len(ttl)}")


def main() -> int:
    for p, fn in (("1", part1), ("2", part2), ("3", part3), ("4", part4)):
        if p in PARTS:
            try:
                fn()
            except Exception as e:
                print(f"  parte {p} falló: {type(e).__name__}: {str(e)[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
