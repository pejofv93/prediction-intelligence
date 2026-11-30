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

shown = [i for i in instances if i.get("lifecycle-state") not in ("TERMINATED", "TERMINATING")]
if not shown:
    print("No hay instancias activas en este compartimento.")
    sys.exit(0)

print(f"{'Nombre':<26} {'Shape':<32} {'OCPU':>5} {'GB RAM':>7}  Estado")
print("-" * 80)
for i in shown:
    name  = (i.get("display-name") or "?")[:25]
    shape = (i.get("shape") or "?")[:31]
    sc    = i.get("shape-config") or {}
    ocpu  = sc.get("ocpus") if sc.get("ocpus") is not None else "?"
    mem   = sc.get("memory-in-gbs") if sc.get("memory-in-gbs") is not None else "?"
    state = i.get("lifecycle-state") or "?"
    print(f"  {name:<24} {shape:<32} {str(ocpu):>5} {str(mem):>7}  {state}")
print(f"\nTotal (no terminadas): {len(shown)}")
