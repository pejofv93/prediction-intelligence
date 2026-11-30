"""
Diagnóstico ROI baloncesto — solo lectura.
Bootstrap IC95 (10 000 muestras) para ROI por liga y mercado.
"""
from __future__ import annotations
import os, sys, random, math
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from datetime import datetime, timezone
from shared.firestore_client import iter_all

BASKET_SINCE = datetime(2026, 10, 22, 0, 0, 0, tzinfo=timezone.utc)
N_BOOT       = 10_000
RNG_SEED     = 42


def _ts(val):
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str):
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def flat_roi(trades: list[dict]) -> float:
    """ROI plano 1u por señal, odds al registro."""
    if not trades:
        return 0.0
    wins   = [t for t in trades if t["result"] == "win"]
    losses = [t for t in trades if t["result"] == "loss"]
    gain   = sum((float(t.get("odds") or 2.0) - 1.0) for t in wins)
    loss   = float(len(losses))
    return (gain - loss) / len(trades)


def bootstrap_ci_roi(trades: list[dict], n: int = N_BOOT, seed: int = RNG_SEED
                     ) -> tuple[float, float, float]:
    """Devuelve (roi_puntual, ci_lo, ci_hi) con IC95 por percentil bootstrap."""
    if not trades:
        return 0.0, 0.0, 0.0
    rng = random.Random(seed)
    roi_point = flat_roi(trades)
    boot_rois: list[float] = []
    for _ in range(n):
        sample = [rng.choice(trades) for _ in trades]
        boot_rois.append(flat_roi(sample))
    boot_rois.sort()
    lo = boot_rois[int(0.025 * n)]
    hi = boot_rois[int(0.975 * n)]
    return roi_point, lo, hi


def acc(trades: list[dict]) -> str:
    n = len(trades)
    w = sum(1 for t in trades if t["result"] == "win")
    return f"{w}/{n} ({w/n:.0%})" if n else "0/0"


def print_table(label: str, groups: dict[str, list[dict]]) -> None:
    print(f"\n── {label} ──")
    hdr = f"{'':30s} {'n':>4}  {'acierto':>12}  {'ROI':>8}  IC95"
    print(hdr)
    print("─" * 72)
    for key, rows in sorted(groups.items(), key=lambda x: -len(x[1])):
        n = len(rows)
        roi, lo, hi = bootstrap_ci_roi(rows)
        print(f"  {key:28s} {n:4d}  {acc(rows):>12}  {roi:+7.1%}  ({lo:+.1%} .. {hi:+.1%})")


def main() -> None:
    print("=" * 72)
    print("DIAGNÓSTICO ROI BALONCESTO — enviadas desde 22-oct-2026")
    print("Bootstrap IC95 —", N_BOOT, "muestras · 1u por señal")
    print("=" * 72)

    # Leer alerts_sent con sport=basketball y result graduado
    rows: list[dict] = []
    ungraded = 0
    for d in iter_all("alerts_sent", where=("sport", "==", "basketball")):
        p = d.to_dict() if hasattr(d, "to_dict") else d
        ts = _ts(p.get("created_at") or p.get("sent_at") or p.get("timestamp"))
        if ts is None or ts < BASKET_SINCE:
            continue
        result = p.get("result")
        if result not in ("win", "loss"):
            ungraded += 1
            continue
        rows.append(p)

    print(f"\nTotal enviadas basket (desde 22-oct): {len(rows) + ungraded}")
    print(f"  Graduadas (win/loss) : {len(rows)}")
    print(f"  Sin graduar          : {ungraded}")

    if not rows:
        print("\nSin datos graduados — nada que calcular.")
        return

    # Acumulado global
    roi, lo, hi = bootstrap_ci_roi(rows)
    print(f"\n── ACUMULADO GLOBAL ──")
    print(f"  n={len(rows)} | {acc(rows)} | ROI {roi:+.1%} | IC95 ({lo:+.1%} .. {hi:+.1%})")
    avg_odds = sum(float(r.get("odds") or 0) for r in rows) / len(rows)
    print(f"  Odds media: {avg_odds:.2f}")

    # Por liga
    leagues: dict[str, list] = {}
    for r in rows:
        lg = r.get("league") or "?"
        leagues.setdefault(lg, []).append(r)
    print_table("POR LIGA", leagues)

    # Por mercado (market_type)
    markets: dict[str, list] = {}
    for r in rows:
        mk = r.get("market_type") or r.get("type") or "?"
        markets.setdefault(mk, []).append(r)
    print_table("POR MERCADO", markets)

    # Por nivel de confianza
    tiers: dict[str, list] = {}
    for r in rows:
        conf = float(r.get("confidence") or 0)
        if conf >= 0.90:
            tier = "alta >=90%"
        elif conf >= 0.80:
            tier = "media 80-90%"
        elif conf >= 0.65:
            tier = "baja 65-80%"
        else:
            tier = "sin conf"
        tiers.setdefault(tier, []).append(r)
    print_table("POR CONFIANZA", tiers)

    print("\n" + "=" * 72)
    if hi < 0:
        print("⚠️  IC95 enteramente negativo → ROI claramente negativo.")
    elif lo < 0 and hi > 0:
        print("⚠️  IC95 cruza cero → sin evidencia de ROI positivo con estos datos.")
    else:
        print("✓  IC95 enteramente positivo → señal de ROI positivo.")
    print("=" * 72)


if __name__ == "__main__":
    main()
