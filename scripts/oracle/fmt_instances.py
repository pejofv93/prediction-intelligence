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

instances   = _load("/tmp/oci_instances.json")
volumes     = _load("/tmp/oci_volumes.json")
attachments = _load("/tmp/oci_attachments.json")

# ── INSTANCIAS ────────────────────────────────────────────────────────────────
print("=" * 80)
print("INSTANCIAS DE CÓMPUTO (todas, incluidas terminadas)")
print("=" * 80)

if not instances:
    print("  (ninguna encontrada)")
else:
    print(f"  {'#':<3} {'Shape':<26} {'OCPU':>5} {'GB RAM':>7}  {'Estado':<14} {'Creada'}")
    print("  " + "-" * 72)
    for idx, i in enumerate(instances, 1):
        sc      = i.get("shape-config") or {}
        name    = i.get("display-name") or "(sin nombre)"
        shape   = (i.get("shape") or "?")[:25]
        ocpu    = sc.get("ocpus", "?")
        mem     = sc.get("memory-in-gbs", "?")
        state   = i.get("lifecycle-state") or "?"
        created = (i.get("time-created") or "?")[:10]
        marker  = "  ← ELIMINADA" if state in ("TERMINATED", "TERMINATING") else ""
        print(f"  #{idx}  {shape:<26} {str(ocpu):>5} {str(mem):>7}  {state:<14} {created}{marker}")
        if name != "(sin nombre)":
            print(f"       Nombre: {name}")

active_count      = sum(1 for i in instances if (i.get("lifecycle-state") or "") not in ("TERMINATED","TERMINATING"))
terminated_count  = sum(1 for i in instances if (i.get("lifecycle-state") or "") in ("TERMINATED","TERMINATING"))
print(f"\nActivas: {active_count}  |  Eliminadas: {terminated_count}  |  Total: {len(instances)}")

# ── DISCOS DE ARRANQUE ────────────────────────────────────────────────────────
print()
print("=" * 80)
print("DISCOS DE ARRANQUE (boot volumes)")
print("=" * 80)

non_term = [v for v in volumes if (v.get("lifecycle-state") or "") not in ("TERMINATED","TERMINATING")]

if not volumes:
    print("  (el listado requiere --availability-domain; sin datos)")
    print("  Nota: en OCI, los discos de arranque persisten aunque se elimine la instancia.")
    print("  Para verlos: oci bv boot-volume list --compartment-id <cid> --availability-domain <ad>")
elif not non_term:
    print("  (ninguno activo)")
else:
    print(f"  {'#':<3} {'Tamaño GB':>10} {'Estado':<14} {'Creado':<12} {'Adjunto'}")
    print("  " + "-" * 60)
    # Crear set de boot-volume-ids adjuntos a instancias activas
    attached_ids = {a.get("boot-volume-id") for a in attachments if a.get("lifecycle-state") == "ATTACHED"}
    for idx, v in enumerate(non_term, 1):
        vid     = v.get("id", "")
        name    = v.get("display-name") or "(sin nombre)"
        size_gb = v.get("size-in-gbs", "?")
        state   = v.get("lifecycle-state") or "?"
        created = (v.get("time-created") or "?")[:10]
        adjunto = "SÍ" if vid in attached_ids else "NO ⚠ HUÉRFANO"
        print(f"  #{idx}  {str(size_gb):>10} GB  {state:<14} {created:<12} {adjunto}")
        if name != "(sin nombre)":
            print(f"       Nombre: {name}")

orphans = [v for v in non_term if v.get("id", "") not in {a.get("boot-volume-id") for a in attachments if a.get("lifecycle-state") == "ATTACHED"}]
print(f"\nTotal discos no terminados: {len(non_term)}")
if non_term and orphans:
    total_gb = sum(v.get("size-in-gbs", 0) or 0 for v in orphans)
    print(f"⚠  Discos huérfanos (pueden cobrar fuera del free tier): {len(orphans)} · {total_gb} GB")
    print("   Free tier OCI: 200 GB block storage total. GB extra ~$0.0255/GB/mes.")
elif non_term:
    print("✓  Todos los discos están adjuntos a instancias activas.")

# ── RESUMEN FACTURACIÓN ───────────────────────────────────────────────────────
print()
print("=" * 80)
print("RESUMEN FREE TIER")
print("=" * 80)
print(f"  Instancias E2.1.Micro activas : {active_count}  (free tier: 2 siempre gratis)")
print(f"  Instancias A1 Flex activas    : 0  (free tier: 4 OCPUs + 24 GB disponibles)")
if non_term:
    total_vol_gb = sum(v.get("size-in-gbs", 0) or 0 for v in non_term)
    print(f"  Almacenamiento boot volumes   : {total_vol_gb} GB  (free tier: 200 GB)")
    if total_vol_gb > 200:
        print(f"  ⚠  Exceso: {total_vol_gb - 200} GB → ~${(total_vol_gb-200)*0.0255:.2f}/mes")
    else:
        print(f"  ✓  Dentro del free tier")
else:
    print(f"  Almacenamiento boot volumes   : (sin datos de esta región)")
print()
print("  Si hay discos huérfanos de instancias eliminadas: borrarlos desde la")
print("  consola OCI (Compute → Boot Volumes) para evitar cargos futuros.")
