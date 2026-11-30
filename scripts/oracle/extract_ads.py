"""Extrae availability-domains únicos de /tmp/oci_instances.json y los imprime separados por espacio."""
import json, sys

try:
    data = json.load(open("/tmp/oci_instances.json")).get("data", [])
    ads = list({i.get("availability-domain", "") for i in data if i.get("availability-domain")})
    print(" ".join(ads))
except Exception:
    pass
