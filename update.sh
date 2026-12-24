#!/bin/sh
# Aggiornamento automatico di homelab-tui-dash. Gira come root dal timer
# homelab-dash-update.timer; le operazioni git e pip girano come utente dash.
#
# Installazione (una volta, copia fuori dal repo: il pull non può cambiare
# lo script che gira come root):
#   install -m755 update.sh /usr/local/sbin/homelab-dash-update
#
# Cosa fa:
#   1. fetch del branch su cui è il clone; se non c'è niente di nuovo esce
#   2. si ferma se ci sono modifiche locali non committate
#   3. fast-forward, reinstalla le dipendenze se requirements.txt è cambiato
#   4. controlla che dashboard.py compili, poi riavvia la dashboard
#   5. se dopo 30 s il servizio non è in piedi e stabile, torna al commit precedente
#      e non riprova quel commit finché non ne arriva uno nuovo
set -eu

REPO=${REPO:-/home/dash/homelab-dash}
USER_=${DASH_USER:-dash}
UNIT=${UNIT:-homelab-dash.service}
SETTLE=${SETTLE:-30}
STATE=${STATE:-/var/lib/homelab-dash-update}   # qui si ricorda l'ultimo commit scartato

log() { echo "homelab-dash-update: $*"; }
as_dash() { runuser -u "$USER_" -- "$@"; }
g() { as_dash git -C "$REPO" "$@"; }

branch=$(g rev-parse --abbrev-ref HEAD)
old=$(g rev-parse HEAD)

g fetch -q origin "$branch"
new=$(g rev-parse "origin/$branch")
[ "$old" = "$new" ] && exit 0
mkdir -p "$STATE"
if [ "$(cat "$STATE/bad" 2>/dev/null)" = "$new" ]; then
    exit 0     # già provato e scartato: si riprova solo quando arriva un commit nuovo
fi

if [ -n "$(g status --porcelain --untracked-files=no)" ]; then
    log "modifiche locali in $REPO, aggiornamento saltato"
    g status --short --untracked-files=no
    exit 0
fi

if ! g merge -q --ff-only "origin/$branch"; then
    log "il branch locale $branch non avanza in fast-forward su origin, aggiornamento saltato"
    exit 1
fi
log "$branch: $(g log --oneline -1 "$old") -> $(g log --oneline -1 HEAD)"

rollback() {
    log "rollback a $(g log --oneline -1 "$old"): $1"
    echo "$new" > "$STATE/bad"
    g reset -q --hard "$old"
    systemctl restart "$UNIT" || true
    exit 1
}

if ! g diff --quiet "$old" HEAD -- requirements.txt; then
    log "requirements.txt cambiato, aggiorno il venv"
    as_dash "$REPO/.venv/bin/pip" install -q -r "$REPO/requirements.txt" || rollback "pip install fallito"
fi

as_dash "$REPO/.venv/bin/python" -m py_compile "$REPO/dashboard.py" || rollback "dashboard.py non compila"

for f in homelab-dash.service homelab-dash-update.service homelab-dash-update.timer update.sh foot.ini; do
    g diff --quiet "$old" HEAD -- "$f" 2>/dev/null || log "attenzione: $f è cambiato, va reinstallato a mano"
done

systemctl restart "$UNIT"
sleep "$SETTLE"

# stabile = attivo, e nessun riavvio automatico dopo il nostro (il crash-loop riparte ogni 5 s)
if [ "$(systemctl is-active "$UNIT")" != "active" ]; then
    rollback "$UNIT non è attivo dopo l'aggiornamento"
fi
since=$(systemctl show -p ActiveEnterTimestampMonotonic --value "$UNIT")
now=$(cut -d' ' -f1 /proc/uptime | tr -d .)0000   # centesimi -> microsecondi
if [ $(( (now - since) / 1000000 )) -lt $(( SETTLE * 2 / 3 )) ]; then
    rollback "$UNIT si è riavviato da solo dopo l'aggiornamento"
fi
log "aggiornato e in esecuzione"
