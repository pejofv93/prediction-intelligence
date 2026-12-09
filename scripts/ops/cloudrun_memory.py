"""Solo lectura: memoria de un servicio de Cloud Run (por defecto sports-agent) en las últimas HOURS horas.

Cloud Monitoring, run.googleapis.com/container/memory/utilizations (fracción del límite, por
instancia): percentil 99 y 50 por minuto, el máximo entre instancias. Imprime el máximo por hora y
los minutos por encima de UMBRAL. Con LIMIT_MIB (512 por defecto) lo pasa a MiB.
Además, de los logs (gcloud, fichero LOGS_FILE en JSON) solo las horas de las líneas de formato fijo
"uefa_previews:", "cup_previews:", "jugadores (referencia):" y "Memory limit": para cruzar cada
pasada con su minuto de memoria. Al log PÚBLICO: horas, porcentajes, MiB y recuentos.

Entorno: TOKEN (gcloud auth print-access-token), PROJECT, SERVICE, HOURS, LIMIT_MIB, UMBRAL, LOGS_FILE.
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

TOKEN = os.environ["TOKEN"]
PROJECT = os.environ.get("PROJECT", "prediction-intelligence")
SERVICE = os.environ.get("SERVICE", "sports-agent")
HOURS = int(os.environ.get("HOURS", "24"))
LIMIT_MIB = float(os.environ.get("LIMIT_MIB", "512"))
UMBRAL = float(os.environ.get("UMBRAL", "0.8"))
METRIC = "run.googleapis.com/container/memory/utilizations"
MARKS = ("uefa_previews:", "cup_previews:", "jugadores (referencia):", "Memory limit")


def _series(aligner: str) -> dict:
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(hours=HOURS)
    params = [("filter", f'metric.type="{METRIC}" AND resource.labels.service_name="{SERVICE}"'),
              ("interval.startTime", start.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("interval.endTime", end.strftime("%Y-%m-%dT%H:%M:%SZ")),
              ("aggregation.alignmentPeriod", "60s"),
              ("aggregation.perSeriesAligner", aligner),
              ("aggregation.crossSeriesReducer", "REDUCE_MAX")]
    url = f"https://monitoring.googleapis.com/v3/projects/{PROJECT}/timeSeries?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": {"code": e.code}}


def minutes(d: dict) -> dict[str, float]:
    """{'AAAA-MM-DDTHH:MM': fracción} (máximo entre series)."""
    out: dict = {}
    for s in d.get("timeSeries", []):
        for p in s.get("points", []):
            v = p["value"]
            x = float(v.get("doubleValue", v.get("int64Value", 0)))
            k = p["interval"]["endTime"][:16]
            out[k] = max(out.get(k, 0.0), x)
    return out


def marks(path: str) -> list[tuple[str, str]]:
    """[(minuto UTC, marca)] de las líneas de formato fijo; nada más del texto."""
    if not path or not os.path.exists(path):
        return []
    out = []
    for e in json.load(open(path, encoding="utf-8")):
        txt = e.get("textPayload") or ""
        for m in MARKS:
            if m in txt:
                extra = ""
                if m == "jugadores (referencia):":
                    g = re.search(r"(\d+) de (\d+) partidos con sección", txt)
                    extra = f" {g.group(1)}/{g.group(2)} partidos" if g else ""
                out.append((e.get("timestamp", "")[:16], m.rstrip(":") + extra))
                break
    return sorted(out)


def main() -> int:
    print(f"== Memoria de {SERVICE}, últimas {HOURS} h (límite {LIMIT_MIB:.0f} MiB)")
    p99, p50 = _series("ALIGN_PERCENTILE_99"), _series("ALIGN_PERCENTILE_50")
    if "error" in p99:
        print(f"  sin acceso a Cloud Monitoring: {p99['error']['code']}")
        return 1
    m99, m50 = minutes(p99), minutes(p50)
    if not m99:
        print("  sin datos (sin instancias en el periodo)")
    by_hour = defaultdict(float)
    for k, v in m99.items():
        by_hour[k[:13]] = max(by_hour[k[:13]], v)
    for h in sorted(by_hour):
        print(f"  {h}:00  máx p99 {by_hour[h]:.0%} ≈ {by_hour[h] * LIMIT_MIB:.0f} MiB")
    high = sorted(k for k, v in m99.items() if v >= UMBRAL)
    print(f"== Minutos con p99 ≥ {UMBRAL:.0%}: {len(high)}")
    for k in high[:60]:
        print(f"  {k}  p99 {m99[k]:.0%} ≈ {m99[k] * LIMIT_MIB:.0f} MiB · p50 {m50.get(k, 0):.0%}")
    mk = marks(os.environ.get("LOGS_FILE", ""))
    print(f"== Pasadas en los logs ({len(mk)}) y memoria máxima de ±5 minutos")
    for t, m in mk:
        try:
            base = datetime.fromisoformat(t + ":00+00:00")
        except ValueError:
            continue
        win = [m99.get((base + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M"), 0.0) for i in range(-5, 6)]
        mx = max(win)
        print(f"  {t}  {m}  · máx p99 (±5 min) {mx:.0%} ≈ {mx * LIMIT_MIB:.0f} MiB")
    if m99:
        top = max(m99.values())
        print(f"== Máximo del periodo: {top:.0%} ≈ {top * LIMIT_MIB:.0f} MiB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
