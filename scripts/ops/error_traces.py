"""SOLO LECTURA. Trazas de los errores de un logger de sports-agent leídas de Cloud Logging
(el workflow error-traces las vuelca con `gcloud logging read` en LOGS_FILE, JSON).

El log de Actions es PÚBLICO: de cada error solo sale
  - el mensaje del logger con todo lo que no sea una palabra en minúsculas cambiado por «·»
    (fuera ids, equipos, ligas y números),
  - los marcos de la traza que son código del repositorio (fichero, línea, función) y la
    línea de código que falló,
  - la última línea de la excepción con lo mismo enmascarado salvo nombres de tipo
    (NoneType, float, str…).
Agrupa por traza idéntica y cuenta cuántas veces y en cuántas pasadas (minuto) aparece.
"""
import json
import os
import re
import sys
from collections import Counter, defaultdict

FRAME = re.compile(r'File "([^"]+)", line (\d+), in (\S+)')
TYPE_NAMES = {"NoneType", "int", "float", "str", "dict", "list", "tuple", "bool", "datetime",
              "date", "Timestamp", "DatetimeWithNanoseconds", "object", "set", "bytes"}
KEEP_WORD = re.compile(r"^[a-záéíóúñ_]+[:,.]?$")


def mask_msg(text: str) -> str:
    out = []
    for tok in text.split():
        core = tok.split("(")[0]
        if KEEP_WORD.match(tok) or tok in ("—", "-", "→"):
            out.append(tok)
        elif core and KEEP_WORD.match(core):
            out.append(core + "(·)" + (":" if tok.endswith(":") else ""))
        else:
            out.append("·")
    return re.sub(r"(· )+·", "·", " ".join(out))


def mask_exc(line: str) -> str:
    name, _, rest = line.partition(":")
    toks = []
    for tok in re.findall(r"'[^']*'|\S+", rest):
        bare = tok.strip("'")
        if bare in TYPE_NAMES or KEEP_WORD.match(tok) or tok in ("+", "-", "*", "/", "<", ">", "<=",
                                                               ">=", "'<'", "'>'", "'<='", "'>='",
                                                               "'+'", "'-'", "'*'", "'/'"):
            toks.append(tok)
        else:
            toks.append("·")
    return f"{name.strip()}: {' '.join(toks)}"


def code_line(s: str) -> str:
    """Línea de código del repositorio: se enmascaran solo los literales de texto."""
    return re.sub(r"(['\"])[^'\"]*\1", r"\1·\1", s.strip())[:200]


def main() -> int:
    raw = json.load(open(os.environ.get("LOGS_FILE", "logs.json"), encoding="utf-8"))
    logger_name = os.environ.get("LOGGER", "")
    groups: dict = defaultdict(lambda: {"n": 0, "minutes": set()})
    without_trace = 0
    for e in raw:
        text = e.get("textPayload") or (e.get("jsonPayload") or {}).get("message") or ""
        lines = text.splitlines()
        if not lines or (logger_name and logger_name not in lines[0]):
            continue
        head = lines[0]
        m = re.search(r" (ERROR|CRITICAL) (.*)$", head)
        msg = mask_msg(m.group(2)) if m else "·"
        frames, exc = [], ""
        for i, ln in enumerate(lines[1:], 1):
            fm = FRAME.search(ln)
            if fm:
                path = fm.group(1)
                if "site-packages" in path or "/lib/python" in path:
                    frames.append(("(librería)", "", fm.group(3), ""))
                    continue
                short = re.sub(r"^.*?(services/|scripts/|shared/|analyzers/|collectors/)", r"\1", path)
                src = lines[i + 1] if i + 1 < len(lines) and not FRAME.search(lines[i + 1]) else ""
                frames.append((short, fm.group(2), fm.group(3), code_line(src)))
            elif re.match(r"^[A-Za-z_.]+(Error|Exception)\b", ln):
                exc = mask_exc(ln)
        if not frames:
            without_trace += 1
        key = (msg, tuple(frames), exc)
        groups[key]["n"] += 1
        groups[key]["minutes"].add(str(e.get("timestamp", ""))[:16])
    print(f"Errores leídos: {sum(g['n'] for g in groups.values())} · sin traza: {without_trace}")
    for (msg, frames, exc), g in sorted(groups.items(), key=lambda kv: -kv[1]["n"]):
        mins = sorted(g["minutes"])
        print(f"\n== {g['n']} veces en {len(mins)} minutos ({mins[0] if mins else '?'} … {mins[-1] if mins else '?'})")
        print(f"   mensaje: {msg}")
        last = None
        for f in frames:
            if f[0] == "(librería)":
                if last != "lib":
                    print("   … (librería)")
                last = "lib"
                continue
            last = "code"
            print(f"   {f[0]}:{f[1]} en {f[2]}" + (f"\n        {f[3]}" if f[3] else ""))
        print(f"   excepción: {exc or '?'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
