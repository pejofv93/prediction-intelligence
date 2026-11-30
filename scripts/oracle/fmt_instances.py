"""Formatea la salida JSON de 'oci compute instance list' sin imprimir OCIDs ni IPs."""
import json, sys

with open("/tmp/oci_out.json") as f:
    instances = json.load(f).get("data", [])

shown = [i for i in instances if i.get("lifecycle-state") not in ("TERMINATED", "TERMINATING")]
if not shown:
    print("No hay instancias activas en este compartimento.")
    sys.exit(0)

print(f"{'Nombre':<26} {'Shape':<32} {'OCPU':>5} {'GB RAM':>7}  Estado")
print("-" * 80)
for i in shown:
    name  = i.get("display-name", "?")[:25]
    shape = i.get("shape", "?")[:31]
    sc    = i.get("shape-config") or {}
    ocpu  = sc.get("ocpus", "?")
    mem   = sc.get("memory-in-gbs", "?")
    state = i.get("lifecycle-state", "?")
    print(f"  {name:<24} {shape:<32} {str(ocpu):>5} {str(mem):>7}  {state}")
print(f"\nTotal (no terminadas): {len(shown)}")
