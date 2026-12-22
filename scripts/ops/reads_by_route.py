"""SOLO LECTURA. Lecturas de Firestore por día UTC, servicio, trabajo/ruta y colección, sumando las
líneas que ya escriben los contadores (0 lecturas de Firestore para medir). El workflow
reads-by-route vuelca de Cloud Logging (gcloud logging read) en LOGS_FILE (JSON):
  - sports-agent (Cloud Run y analyze en Actions, que escribe en el mismo recurso):
      "lecturas Firestore <trabajo>: N documentos; por colección: a=1, b=2[; a la vez …]"
      "lecturas de Firestore: N documentos; por colección: …"            (job_runner → analyze)
  - telegram-bot y polymarket-agent (shared/read_counter, desde el 21-dic):
      "lecturas Firestore (<servicio>) N documentos en M min; por ruta: /r=N [a=1, b=2] | …"
Los trabajos del runner que no pasan por Cloud Logging (rebuild-elo) salen en su propio log.
Log público: solo nombres de trabajo/ruta/colección y números.
"""
import json
import os
import re
import sys
from collections import Counter, defaultdict

JOB = re.compile(r"lecturas Firestore ([a-z0-9_.\-]+): (\d+) documentos; por colección: ([^;]*)")
RUNNER = re.compile(r"lecturas de Firestore: (\d+) documentos; por colección: ([^;]*)")
ROUTES = re.compile(r"lecturas Firestore \(([a-z0-9_\-]+)\) (\d+) documentos en \d+ min; por ruta: (.*)$")
ROUTE = re.compile(r"(<sin ruta>|<otra>|\S+)=(\d+) \[([^\]]*)\]")
NAME = re.compile(r"^[A-Za-z0-9_<>\-/. ]{1,64}$")


def n(x: int) -> str:
    return f"{x:,}".replace(",", ".")


def cols(text: str) -> Counter:
    out = Counter()
    for part in text.split(","):
        k, _, v = part.strip().partition("=")
        if v.strip().isdigit() and NAME.match(k):
            out[k] += int(v)
    return out


def main() -> int:
    raw = json.load(open(os.environ.get("LOGS_FILE", "logs.json"), encoding="utf-8"))
    # día → (servicio, trabajo) → {"n": documentos declarados en la línea, "c": colecciones (top 25)}
    by_day: dict = defaultdict(lambda: defaultdict(lambda: {"n": 0, "c": Counter()}))
    seen = set()
    for e in raw:
        text = e.get("textPayload") or (e.get("jsonPayload") or {}).get("message") or ""
        svc = ((e.get("resource") or {}).get("labels") or {}).get("service_name", "?")
        day = str(e.get("timestamp", ""))[:10]
        key = (e.get("timestamp"), text[:200])
        if key in seen:                     # la misma línea por stdout y por el log del runner
            continue
        seen.add(key)
        m = ROUTES.search(text)
        if m:
            for rm in ROUTE.finditer(m.group(3)):
                if NAME.match(rm.group(1)):
                    row = by_day[day][(m.group(1), rm.group(1))]
                    row["n"] += int(rm.group(2))
                    row["c"].update(cols(rm.group(3)))
            continue
        m = JOB.search(text)
        if m and NAME.match(m.group(1)):
            row = by_day[day][(svc, m.group(1))]
            row["n"] += int(m.group(2))
            row["c"].update(cols(m.group(3)))
            continue
        m = RUNNER.search(text)
        if m:
            row = by_day[day][(svc, "analyze (Actions)")]
            row["n"] += int(m.group(1))
            row["c"].update(cols(m.group(2)))
    if not by_day:
        print("Sin líneas de lecturas en el periodo.")
        return 0
    for day in sorted(by_day):
        rows = by_day[day]
        total = sum(r["n"] for r in rows.values())
        print(f"\n== {day}: {n(total)} documentos contados")
        for (svc, job), r in sorted(rows.items(), key=lambda kv: -kv[1]["n"]):
            top = ", ".join(f"{k}={v}" for k, v in r["c"].most_common(8))
            print(f"  {n(r['n']):>7}  {svc} · {job}  [{top}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
