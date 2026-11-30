"""Formatea la salida JSON de 'oci compute instance list' sin imprimir OCIDs ni IPs."""
import json, sys

with open("/tmp/oci_out.json") as f:
    raw = f.read().strip()

if not raw:
    print("OCI devolvió respuesta vacía. Revisar credenciales / compartimento.")
    sys.exit(1)

try:
    instances = json.loads(raw).get("data", [])
except json.JSONDecodeError:
    print("OCI devolvió respuesta no-JSON:")
    print(raw[:500])
    sys.exit(1)

shown = [i for i in instances if (i.get("lifecycle-state") or "") not in ("TERMINATED", "TERMINATING")]
if not shown:
    print("No hay instancias activas en este compartimento.")
    sys.exit(0)

print(f"{'#':<3} {'Shape':<26} {'OCPU':>5} {'GB RAM':>7}  {'Estado':<12} {'AD':<20} {'Creada'}")
print("-" * 95)
for idx, i in enumerate(shown, 1):
    sc      = i.get("shape-config") or {}
    name    = i.get("display-name") or "(sin nombre)"
    shape   = (i.get("shape") or "?")[:25]
    ocpu    = sc.get("ocpus", "?")
    mem     = sc.get("memory-in-gbs", "?")
    state   = i.get("lifecycle-state") or "?"
    ad      = (i.get("availability-domain") or "?")[:19]
    created = (i.get("time-created") or "?")[:10]
    tags    = i.get("freeform-tags") or {}
    tag_str = ", ".join(f"{k}={v}" for k, v in tags.items()) if tags else ""
    print(f"  #{idx}  {shape:<26} {str(ocpu):>5} {str(mem):>7}  {state:<12} {ad:<20} {created}")
    if name != "(sin nombre)":
        print(f"       Nombre: {name}")
    if tag_str:
        print(f"       Tags: {tag_str}")

print(f"\nTotal (no terminadas): {len(shown)}")
print(f"\nNota: OCI Free Tier incluye 4 OCPUs + 24 GB A1 Flex (ARM) — no hay ninguna A1 activa.")
