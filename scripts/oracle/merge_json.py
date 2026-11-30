"""
Combina múltiples archivos JSON de OCI CLI (cada uno con {"data":[...]})
en un único {"data":[...]} consolidado.
Uso: python3 merge_json.py <input_file> <output_file>
"""
import json, sys

in_file  = sys.argv[1]
out_file = sys.argv[2]

items = []
try:
    with open(in_file) as f:
        raw = f.read().strip()
    # El fichero puede tener múltiples JSON concatenados (un append por iteración)
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(raw):
        raw_stripped = raw[pos:].lstrip()
        if not raw_stripped:
            break
        pos_offset = len(raw[pos:]) - len(raw_stripped)
        obj, length = decoder.raw_decode(raw_stripped)
        items.extend(obj.get("data", []))
        pos += pos_offset + length
except (FileNotFoundError, json.JSONDecodeError, ValueError):
    pass

with open(out_file, "w") as f:
    json.dump({"data": items}, f)

print(f"Merged {len(items)} items → {out_file}")
