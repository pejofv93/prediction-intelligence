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

# OCI CLI puede usar display-name o displayName según versión
def _name(d):
    return (d.get("display-name") or d.get("displayName") or "?")[:25]

def _shape(d):
    return (d.get("shape") or d.get("Shape") or "?")[:31]

def _sc(d):
    return d.get("shape-config") or d.get("shapeConfig") or {}

# Debug temporal: mostrar claves disponibles en el primer elemento
if shown:
    _safe_keys = {k: v for k, v in shown[0].items() if "id" not in k.lower() and "ip" not in k.lower()}
    print(f"[debug first item keys]: {list(_safe_keys.keys())}")
    print(f"[debug display-name value]: {repr(shown[0].get('display-name'))}")
    print(f"[debug displayName value]: {repr(shown[0].get('displayName'))}")

print(f"{'Nombre':<26} {'Shape':<32} {'OCPU':>5} {'GB RAM':>7}  Estado")
print("-" * 80)
for i in shown:
    sc    = _sc(i)
    ocpu  = sc.get("ocpus") if sc.get("ocpus") is not None else "?"
    mem   = sc.get("memory-in-gbs") if sc.get("memory-in-gbs") is not None else "?"
    state = (i.get("lifecycle-state") or i.get("lifecycleState") or "?")
    print(f"  {_name(i):<24} {_shape(i):<32} {str(ocpu):>5} {str(mem):>7}  {state}")
print(f"\nTotal (no terminadas): {len(shown)}")
