#!/usr/bin/env bash
# Reintenta crear la VM pi-migracion (VM.Standard.A1.Flex, 2 OCPU / 12 GB, Ubuntu 24.04
# aarch64, disco 50 GB) en Oracle Cloud hasta que haya capacidad.
#
# Uso (Git Bash, en primer plano; Ctrl+C para parar):
#   bash scripts/oracle/create_a1_retry.sh
#   INTERVAL_MIN=180 INTERVAL_MAX=300 MAX_ATTEMPTS=200 bash scripts/oracle/create_a1_retry.sh
# Desde PowerShell:
#   & "C:\Program Files\Git\bin\bash.exe" scripts/oracle/create_a1_retry.sh
#
# Comportamiento:
#   - Antes de cada intento comprueba que no exista ya una pi-migracion no terminada.
#   - Alterna AD-1 y AD-2 (en AD-3 el límite A1 de la cuenta es 0).
#   - "Out of host capacity" -> espera entre INTERVAL_MIN e INTERVAL_MAX segundos y sigue.
#   - 429 TooManyRequests      -> espera el doble y sigue.
#   - Cualquier otro error     -> para (no reintenta a ciegas).
#   - Al crearse, espera a RUNNING y muestra IP pública y comando SSH.
# Solo crea esa VM en el compartimento prediction-intelligence. No toca red ni puertos.
set -u

OCI="${OCI:-/c/Users/Usuario/.oci/venv/Scripts/oci.exe}"
PY="${PY:-/c/Python311/python.exe}"
INTERVAL_MIN="${INTERVAL_MIN:-180}"  # espera aleatoria entre intentos: de INTERVAL_MIN
INTERVAL_MAX="${INTERVAL_MAX:-300}"  # a INTERVAL_MAX segundos (por defecto 3-5 min)
MAX_ATTEMPTS="${MAX_ATTEMPTS:-0}"    # 0 = sin límite
LOG="${LOG:-scripts/oracle/create_a1_retry.log}"

NAME="pi-migracion"
COMPARTMENT="ocid1.compartment.oc1..aaaaaaaahq3yhp7kjnbxpsqmv7b6enwg4yoynymdxwouuwzms2x2gdmz7ila"
SUBNET="ocid1.subnet.oc1.uk-london-1.aaaaaaaa34u4uf7smvrula7w2c3x663xqx7dooheluwfndoivzpdxvo72deq"
IMAGE="ocid1.image.oc1.uk-london-1.aaaaaaaajwmm27r6ftv226ymsjpwl3fnxbcrsz5yniz6pgavvcqettg7ax5q"  # Canonical-Ubuntu-24.04-aarch64-2026.10.27-0
SSH_PUB='C:\Users\Usuario\.ssh\pi-oracle-a1.pub'
SSH_KEY="$HOME/.ssh/pi-oracle-a1"
ADS=("gDUt:UK-LONDON-1-AD-1" "gDUt:UK-LONDON-1-AD-2")

export OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING=True

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" | tee -a "$LOG"; }

existing_id() {
  "$OCI" compute instance list --compartment-id "$COMPARTMENT" --all --output json 2>/dev/null \
    | "$PY" -c "
import sys, json
t = sys.stdin.read().strip()
d = json.loads(t)['data'] if t else []
ids = [i['id'] for i in d if i['display-name'] == '$NAME' and i['lifecycle-state'] not in ('TERMINATED', 'TERMINATING')]
print(ids[0] if ids else '')"
}

show_result() {
  local id="$1"
  log "Esperando a RUNNING ($id)..."
  "$OCI" compute instance get --instance-id "$id" --wait-for-state RUNNING --max-wait-seconds 900 >/dev/null 2>&1
  local ip
  ip=$("$OCI" compute instance list-vnics --instance-id "$id" --query 'data[0]."public-ip"' --raw-output 2>/dev/null)
  local state
  state=$("$OCI" compute instance get --instance-id "$id" --query 'data."lifecycle-state"' --raw-output 2>/dev/null)
  log "VM $NAME: estado=$state ip=$ip"
  log "SSH: ssh -i $SSH_KEY ubuntu@$ip"
}

[ -x "$OCI" ] || { echo "No encuentro la CLI en $OCI"; exit 2; }
[ -f "${SSH_KEY}.pub" ] || { echo "No encuentro la clave pública ${SSH_KEY}.pub"; exit 2; }

attempt=0
while :; do
  id=$(existing_id)
  if [ -n "$id" ]; then
    log "Ya existe $NAME ($id). No creo otra."
    show_result "$id"
    exit 0
  fi

  ad="${ADS[$((attempt % ${#ADS[@]}))]}"
  attempt=$((attempt + 1))
  log "Intento $attempt en $ad"

  out=$("$OCI" compute instance launch \
    --compartment-id "$COMPARTMENT" \
    --availability-domain "$ad" \
    --display-name "$NAME" \
    --shape VM.Standard.A1.Flex \
    --shape-config '{"ocpus":2,"memoryInGBs":12}' \
    --image-id "$IMAGE" \
    --boot-volume-size-in-gbs 50 \
    --subnet-id "$SUBNET" \
    --assign-public-ip true \
    --ssh-authorized-keys-file "$SSH_PUB" \
    --query 'data.id' --raw-output 2>&1)
  rc=$?

  if [ $rc -eq 0 ] && [[ "$out" == ocid1.instance.* ]]; then
    log "Creada: $out"
    show_result "$out"
    exit 0
  fi

  wait=$((INTERVAL_MIN + RANDOM % (INTERVAL_MAX - INTERVAL_MIN + 1)))
  if grep -q "Out of host capacity" <<<"$out"; then
    log "Sin capacidad en $ad. Próximo intento en ${wait}s."
  elif grep -qE "TooManyRequests|\"status\": 429" <<<"$out"; then
    wait=$((wait * 2))
    log "429 TooManyRequests: espero ${wait}s."
  else
    log "Error distinto de capacidad; paro. Salida:"
    echo "$out" | tee -a "$LOG"
    exit 1
  fi

  if [ "$MAX_ATTEMPTS" -gt 0 ] && [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then
    log "Alcanzado MAX_ATTEMPTS=$MAX_ATTEMPTS sin capacidad. Paro."
    exit 3
  fi
  sleep "$wait"
done
