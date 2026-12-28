"""Solo lectura: uso diario de Firestore (lecturas, escrituras, borrados y tamaño) de los últimos DAYS días,
para comprobar que una carga nueva cabe en la cuota gratuita (50.000 lecturas, 20.000 escrituras y 20.000
borrados al día; 1 GiB guardado).

Cloud Monitoring: lista las métricas firestore.googleapis.com/* que existan en el proyecto y, de las de
recuento (DELTA) y tamaño (GAUGE), suma por día UTC entre todas las series. Al log PÚBLICO: nombres de
métrica, días y números; nada de colecciones ni documentos.

Entorno: TOKEN (gcloud auth print-access-token), PROJECT, DAYS, DIA (utc por defecto, o pacifico: días del
Pacífico, que es como cuenta la cuota gratuita; la etiqueta es entonces el propio día, el último va en curso).
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TOKEN = os.environ["TOKEN"]
PROJECT = os.environ.get("PROJECT", "prediction-intelligence")
DAYS = int(os.environ.get("DAYS", "8"))
PACIFICO = os.environ.get("DIA", "utc") == "pacifico"
PT = ZoneInfo("America/Los_Angeles")
API = f"https://monitoring.googleapis.com/v3/projects/{PROJECT}"
FREE = {"read": 50_000, "write": 20_000, "delete": 20_000}
GIB = 1024 ** 3


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": {"code": e.code}}


def descriptors() -> list[dict]:
    flt = 'metric.type = starts_with("firestore.googleapis.com/")'
    out, token = [], ""
    while True:
        q = [("filter", flt), ("pageSize", "200")] + ([("pageToken", token)] if token else [])
        d = _get(f"{API}/metricDescriptors?" + urllib.parse.urlencode(q))
        if "error" in d:
            return [{"error": d["error"]["code"]}]
        out += d.get("metricDescriptors", [])
        token = d.get("nextPageToken", "")
        if not token:
            return out


def per_day(metric: str, kind: str) -> dict[str, float]:
    """{'AAAA-MM-DD': valor}: suma del día (DELTA) o máximo del día (GAUGE), sumando series."""
    if PACIFICO:   # fin = próxima medianoche del Pacífico (sin cambio de hora en la ventana de días pedida)
        end = (datetime.now(PT).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
               ).astimezone(timezone.utc)
    else:
        end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = end - timedelta(days=DAYS)
    params = [("filter", f'metric.type="{metric}"'),
              ("interval.startTime", start.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("interval.endTime", end.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("aggregation.alignmentPeriod", "86400s"),
              ("aggregation.perSeriesAligner", "ALIGN_SUM" if kind == "DELTA" else "ALIGN_MAX"),
              ("aggregation.crossSeriesReducer", "REDUCE_SUM")]
    d = _get(f"{API}/timeSeries?" + urllib.parse.urlencode(params))
    out: dict = {}
    for s in d.get("timeSeries", []):
        for p in s.get("points", []):
            v = p["value"]
            x = float(v.get("int64Value", v.get("doubleValue", 0)))
            if PACIFICO:   # etiqueta = día del Pacífico en que empieza el cubo
                e = datetime.fromisoformat(p["interval"]["endTime"].replace("Z", "+00:00"))
                day = (e - timedelta(days=1)).astimezone(PT).date().isoformat()
            else:
                day = p["interval"]["endTime"][:10]
            out[day] = out.get(day, 0.0) + x
    return out


def main() -> int:
    descs = descriptors()
    if descs and "error" in descs[0]:
        print(f"sin acceso a Cloud Monitoring: {descs[0]['error']}")
        return 1
    print(f"== Métricas firestore.googleapis.com en el proyecto: {len(descs)}")
    for d in sorted(descs, key=lambda x: x["type"]):
        print(f"  {d['type']} ({d.get('metricKind')}, {d.get('valueType')}, {d.get('unit', '')})")
    wanted = [d for d in descs if d.get("metricKind") in ("DELTA", "GAUGE")
              and d.get("valueType") in ("INT64", "DOUBLE")
              and any(w in d["type"] for w in ("count", "bytes", "size", "storage"))]
    for d in sorted(wanted, key=lambda x: x["type"]):
        days = per_day(d["type"], d["metricKind"])
        if not days:
            continue
        name = d["type"].split("firestore.googleapis.com/", 1)[1]
        print(f"== {name} ({'suma' if d['metricKind'] == 'DELTA' else 'máximo'} por día {'del Pacífico' if PACIFICO else 'UTC'})")
        ref = next((v for k, v in FREE.items() if k in name and "count" in name), None)
        for day in sorted(days):
            v = days[day]
            if "bytes" in name or "size" in name or "storage" in name:
                print(f"  {day}  {v / GIB:.3f} GiB ({v / GIB:.0%} de 1 GiB)")
            else:
                extra = f" ({v / ref:.0%} de la cuota gratuita {ref:,})".replace(",", ".") if ref else ""
                print(f"  {day}  {v:,.0f}{extra}".replace(",", "."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
