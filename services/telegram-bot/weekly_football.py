"""Bloque de fútbol del informe semanal (decisión del usuario, 7-dic-2026).

Primero lo ENVIADO a Telegram (alerts_sent type sports_sent de fútbol graduadas en la semana:
graded_at en [inicio, fin)), con acierto y ROI a 1u por envío; debajo, aparte, "Modelo completo
(incluida sombra)" con las cifras de siempre, que no son lo enviado:
  - "Resueltas": predicciones de fútbol graduadas por el aprendizaje nocturno (accuracy_log),
    enviadas o no.
  - "cerradas": operaciones virtuales de fútbol (shadow_trades) cerradas en la semana, todos los
    mercados, enviadas o no.
Y "Mejor/Peor señal" pasan a "... enviada" (main.py las elige solo entre lo enviado).

Vive aquí y no en shared/report_generator.py para que el cambio solo despliegue telegram-bot:
rewrite() reescribe esas líneas del texto que genera generate_weekly_report.
"""
from datetime import datetime, timezone
from typing import Iterable, Optional

_BASKET_LEAGUES = ("NBA", "ACB", "EUROLEAGUE")


def is_football(doc: dict) -> bool:
    sport = str(doc.get("sport") or "").lower()
    league = str(doc.get("league") or "").upper()
    return (sport not in ("basketball", "nba", "tennis") and league not in _BASKET_LEAGUES
            and not league.startswith(("ATP", "WTA")))


def _utc(v) -> Optional[datetime]:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if v:
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def sent_week(docs: Iterable[dict], start: datetime, end: datetime) -> dict:
    """Envíos de fútbol (sports_sent) graduados en [start, end). ROI a 1u por envío con la cuota
    del primer envío; los nulos (push) no cuentan para acierto ni ROI."""
    out = {"n": 0, "wins": 0, "losses": 0, "pushes": 0, "pnl": 0.0}
    for d in docs:
        if d.get("type", "sports_sent") != "sports_sent" or not is_football(d):
            continue
        g = _utc(d.get("graded_at"))
        if g is None or not (start <= g < end):
            continue
        res = d.get("result")
        if res == "push":
            out["pushes"] += 1
        elif res == "win":
            out["wins"] += 1
            out["pnl"] += float(d.get("odds") or 0) - 1 if d.get("odds") else 0.0
        elif res == "loss":
            out["losses"] += 1
            out["pnl"] -= 1
    out["n"] = out["wins"] + out["losses"]
    out["pnl"] = round(out["pnl"], 4)
    return out


def sent_line(m: dict) -> str:
    if not m["n"]:
        extra = f" ({m['pushes']} nulas)" if m["pushes"] else ""
        return f"Enviadas: 0 graduadas esta semana{extra}"
    extra = f", {m['pushes']} nulas" if m["pushes"] else ""
    return (f"Enviadas: {m['n']} · acierto {m['wins'] / m['n']:.0%} (✅ {m['wins']} | ❌ {m['losses']}{extra}) · "
            f"ROI {m['pnl'] / m['n']:+.1%} (1u por envío)")


def rewrite(text: str, m: dict) -> str:
    """Pone "Enviadas" arriba y las cifras de siempre bajo "Modelo completo (incluida sombra)".
    Si no encuentra la línea de "Resueltas (fútbol)", devuelve el texto sin tocar."""
    lines = text.split("\n")
    i = next((k for k, ln in enumerate(lines) if ln.startswith("Resueltas (fútbol): ")), None)
    if i is None:
        return text
    block = [sent_line(m), "Modelo completo (incluida sombra):",
             "  " + lines[i].replace("Resueltas (fútbol): ", "Resueltas (fútbol, enviadas o no): ", 1)]
    j = i + 1
    if j < len(lines) and lines[j].startswith("Win rate: "):
        block.append("  " + lines[j].replace("| ROI semana: ", "| ROI semana (operaciones virtuales): ", 1))
        j += 1
    out = lines[:i] + block + lines[j:]
    out = [("Mejor señal enviada: " + ln[len("Mejor señal: "):]) if ln.startswith("Mejor señal: ") else
           ("Peor señal enviada: " + ln[len("Peor señal: "):]) if ln.startswith("Peor señal: ") else ln
           for ln in out]
    return "\n".join(out)
