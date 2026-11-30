"""
Formatea la salida de 'oci compute instance list' y 'oci bv boot-volume list'.
No imprime OCIDs ni IPs.
"""
import json, sys

def _load(path):
    try:
        with open(path) as f:
            raw = f.read().strip()
        if not raw or len(raw) < 10:
            return []
        return json.loads(raw).get("data", [])
    except (FileNotFoundError, json.JSONDecodeError):
        return []

instances = _load("/tmp/oci_instances.json")
volumes   = _load("/tmp/oci_volumes.json")

# ── INSTANCIAS ────────────────────────────────────────────────────────────────
print("=" * 80)
print("INSTANCIAS DE CÓMPUTO")
print("=" * 80)

active = [i for i in instances if (i.get("lifecycle-state") or "") not in ("TERMINATED", "TERMINATING")]
if not active:
    print("  (ninguna activa)")
else:
    print(f"  {'#':<3} {'Shape':<26} {'OCPU':>5} {'GB RAM':>7}  {'Estado':<12} {'AD':<20} {'Creada'}")
    print("  " + "-" * 85)
    for idx, i in enumerate(active, 1):
        sc      = i.get("shape-config") or {}
        name    = i.get("display-name") or "(sin nombre)"
        shape   = (i.get("shape") or "?")[:25]
        ocpu    = sc.get("ocpus", "?")
        mem     = sc.get("memory-in-gbs", "?")
        state   = i.get("lifecycle-state") or "?"
        ad      = (i.get("availability-domain") or "?")[:19]
        created = (i.get("time-created") or "?")[:10]
        print(f"  #{idx}  {shape:<26} {str(ocpu):>5} {str(mem):>7}  {state:<12} {ad:<20} {created}")
        if name != "(sin nombre)":
            print(f"       Nombre: {name}")

print(f"\nTotal instancias no terminadas: {len(active)}")

# ── DISCOS DE ARRANQUE ────────────────────────────────────────────────────────
print()
print("=" * 80)
print("DISCOS DE ARRANQUE (boot volumes)")
print("=" * 80)

non_term_vols = [v for v in volumes if (v.get("lifecycle-state") or "") not in ("TERMINATED", "TERMINATING")]

if not non_term_vols:
    print("  (ninguno encontrado)")
else:
    # Detectar discos huérfanos (desconectados de instancias) — potencialmente cobrando
    print(f"  {'#':<3} {'Tamaño GB':>10} {'Estado':<14} {'AD':<20} {'Creado'}")
    print("  " + "-" * 65)
    for idx, v in enumerate(non_term_vols, 1):
        name    = v.get("display-name") or "(sin nombre)"
        size_gb = v.get("size-in-gbs", "?")
        state   = v.get("lifecycle-state") or "?"
        ad      = (v.get("availability-domain") or "?")[:19]
        created = (v.get("time-created") or "?")[:10]
        # AVAILABLE = disco existente pero no adjunto a ninguna instancia
        orphan  = " ⚠ HUÉRFANO" if state == "AVAILABLE" else ""
        print(f"  #{idx}  {str(size_gb):>10} GB  {state:<14} {ad:<20} {created}{orphan}")
        if name != "(sin nombre)":
            print(f"       Nombre: {name}")

orphans = [v for v in non_term_vols if v.get("lifecycle-state") == "AVAILABLE"]
print(f"\nTotal discos no terminados: {len(non_term_vols)}")
if orphans:
    total_gb = sum(v.get("size-in-gbs", 0) or 0 for v in orphans)
    print(f"⚠  Discos huérfanos (pueden cobrar fuera del free tier): {len(orphans)} · {total_gb} GB")
    print("   Free tier: 200 GB de block storage incluidos.")
    print("   Si el total supera 200 GB, los GB extra cobran ~$0.0255/GB/mes.")
else:
    print("✓  Sin discos huérfanos — no hay cargo por discos desconectados.")
