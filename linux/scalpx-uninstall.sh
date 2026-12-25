#!/usr/bin/env bash
# ScalpX — désinstallation (installé par install.sh dans /usr/local/sbin/scalpx-uninstall, appartient à root).
# Lancé par le bot (🧨 Tout désinstaller) via sudo, ou à la main :
#   sudo /usr/local/sbin/scalpx-uninstall                    garde Wine, Xvfb et le dépôt WineHQ (défaut)
#   sudo /usr/local/sbin/scalpx-uninstall --supprimer-wine   retire aussi ceux que ScalpX a LUI-MÊME installés
# Supprime : tous les services scalpx-*, utilisateur @USER@ et TOUT son dossier (bot, BASE, comptes MT5, préfixe Wine,
# historique), autorisations sudo, réglages ntsync, scripts ScalpX, paquet téléchargé à la main (~/scalpx-paquet).
# Le serveur peut être partagé avec d'autres robots MT4 / MT5. Wine n'est donc retiré que si TOUT est vrai :
#   1. demandé (--supprimer-wine) ; 2. noté comme installé par ScalpX (/var/lib/scalpx/installed-by-scalpx) ;
#   3. aucun processus Wine ni préfixe Wine d'un autre utilisateur ; 4. apt ne retirerait aucun autre paquet.
# Au moindre doute, il est gardé et le bilan dit pourquoi. Jamais d'« apt-get autoremove ».
# Les positions restent chez le broker. Chaque étape est envoyée dans Telegram (le bot étant arrêté, c'est ce script qui
# écrit, avec le token lu dans le .env avant sa suppression) et notée dans /var/log/scalpx-uninstall.log.
set -u
U="@USER@"
LOG=/var/log/scalpx-uninstall.log
REG=/var/lib/scalpx/installed-by-scalpx
case "${1:-}" in
    "") ;;
    --supprimer-wine) ;;
    *) echo "option inconnue : $1 (seule option : --supprimer-wine)" >&2; exit 2 ;;
esac
if [ -z "${SCALPX_DETACHED:-}" ]; then
    # hors du service du bot : la désinstallation continue quand le bot s'arrête
    exec systemd-run --quiet --collect --unit="scalpx-uninstall-$(date +%s)" -E SCALPX_DETACHED=1 /usr/local/sbin/scalpx-uninstall "$@"
fi
exec >>"$LOG" 2>&1
SUPPR_WINE=""; [ "${1:-}" = "--supprimer-wine" ] && SUPPR_WINE=1
ENVF="/home/$U/scalpx/bot/.env"
val() { sed -n "s/^$1=//p" "$ENVF" 2>/dev/null | head -1 | tr -d '\r"'"'"' '; }
TOK=$(val TELEGRAM_TOKEN)
CHAT=$(val ALLOWED_CHAT_IDS); [ -n "$CHAT" ] || CHAT=$(val CHAT_ID); CHAT="${CHAT%%,*}"; CHAT="${CHAT%%;*}"
HOST=$(hostname)
UID_U=$(id -u "$U" 2>/dev/null)
step() {                                                  # étape : journal + message Telegram
    echo "$(date '+%F %T') $1"
    [ -n "$TOK" ] && [ -n "$CHAT" ] || return 0
    curl -sf --max-time 15 -o /dev/null "https://api.telegram.org/bot$TOK/sendMessage" \
        --data-urlencode "chat_id=$CHAT" --data-urlencode "text=$1" -d parse_mode=HTML -d disable_notification="${2:-true}" && return 0
    # refusé (trop long, mise en forme) ou réseau : 2e essai en texte simple, raccourci
    curl -s --max-time 15 -o /dev/null "https://api.telegram.org/bot$TOK/sendMessage" --data-urlencode "chat_id=$CHAT" \
        --data-urlencode "text=$(sed 's/<[^>]*>//g' <<<"$1" | head -c 3800 | iconv -c -f UTF-8 -t UTF-8)" -d disable_notification="${2:-true}"
}
SUPPRIME=""; CONSERVE=""                                   # bilan final
retire()   { SUPPRIME+="• $1"$'\n'; }
garde()    { CONSERVE+="• $1"$'\n'; }
efface()   { local f; for f in "$@"; do [ -e "$f" ] || [ -L "$f" ] || continue; rm -rf -- "$f"; if [ -e "$f" ]; then garde "$f (suppression impossible)"; else retire "$f"; fi; done; }
html()     { sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
ligne()    { sed '/^$/d' | paste -sd' '; }                 # liste (un par ligne) → une ligne
paquets()  { dpkg-query -W -f '${db:Status-Status} ${binary:Package}\n' 2>/dev/null | grep -Ev '^(config-files|not-installed) ' | cut -d' ' -f2 | LC_ALL=C sort; }
wine_pq()  { grep -E '^(winehq-|wine|libwine|fonts-wine)'; }

# Programmes en cours d'un autre utilisateur que $U dont le nom correspond à $1 (expression) : « nom (utilisateur) »
processus() {
    local d id exe com a0
    for d in /proc/[0-9]*; do
        id=$(awk '/^Uid:/{print $2; exit}' "$d/status" 2>/dev/null); [ -n "$id" ] || continue
        [ "$id" = "${UID_U:-}" ] && continue
        exe=$(readlink "$d/exe" 2>/dev/null); com=$(cat "$d/comm" 2>/dev/null)
        a0=$(tr '\0' '\n' <"$d/cmdline" 2>/dev/null | head -1)
        if grep -qiE "$1" <<<"${exe##*/}"$'\n'"$com"$'\n'"$a0"; then echo "${com:-?} ($(id -nu "$id" 2>/dev/null || echo "$id"))"; fi
    done | sort -u | head -5
}
# Wine sert-il à quelqu'un d'autre ? Écrit la raison (rien = non). $U et son dossier sont déjà supprimés à ce stade.
wine_ailleurs() {
    local p rc
    p=$(processus '^wine|\.exe("| |$)' | paste -sd, | sed 's/,/, /g')
    [ -z "$p" ] || { echo "utilisé en ce moment par : $p"; return; }
    p=$(timeout 300 find / \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path "/home/$U" \) -prune \
        -o -type f -name system.reg -print 2>/dev/null); rc=$?
    [ -z "$p" ] || { echo "un autre dossier Wine existe : $(head -3 <<<"$p" | xargs -d '\n' -n1 dirname | paste -sd, | sed 's/,/, /g')"; return; }
    [ "$rc" -lt 124 ] || echo "recherche des autres dossiers Wine non terminée"
}
# Xvfb sert-il à quelqu'un d'autre ? (programme en cours, service ou tâche planifiée)
xvfb_ailleurs() {
    local p
    p=$(processus '^xvfb|/xvfb' | paste -sd, | sed 's/,/, /g')
    [ -z "$p" ] || { echo "utilisé en ce moment par : $p"; return; }
    p=$(grep -rlsiE 'xvfb' /etc/systemd/system /etc/systemd/user /etc/crontab /etc/cron.d /var/spool/cron /etc/init.d \
        --exclude='scalpx-*' 2>/dev/null | head -3 | paste -sd, | sed 's/,/, /g')
    [ -z "$p" ] || echo "cité dans : $p"
}

sleep 4                                                    # laisse le bot envoyer son dernier message
AVANT=$(paquets)
step "🧨 <b>Désinstallation de ScalpX</b> ($HOST)
1/6 ⏹ arrêt et suppression des services ScalpX…"
# TOUS les services scalpx-* (aussi ceux ajoutés à la main, ex. scalpx-vnc). La désinstallation elle-même tourne dans une
# unité temporaire (/run/systemd/transient) : elle n'est pas concernée.
for f in /etc/systemd/system/scalpx-*.{service,timer,socket,path}; do
    [ -e "$f" ] || [ -L "$f" ] || continue
    systemctl disable --now "${f##*/}"
    efface "$f"
    rm -rf "$f.d"
    rm -f /etc/systemd/system/*.wants/"${f##*/}" /etc/systemd/system/*.requires/"${f##*/}"
done
systemctl daemon-reload
systemctl reset-failed 'scalpx-*' 2>/dev/null
step "2/6 🔌 arrêt des terminaux MT5 et du Wine de ScalpX (utilisateur $U seulement)…"
if [ -n "$UID_U" ]; then pkill -TERM -u "$UID_U"; sleep 5; pkill -KILL -u "$UID_U"; sleep 2; fi
step "3/6 🗑 suppression de l'utilisateur $U et de tout son dossier (bot, BASE, comptes, préfixe Wine, historique)…"
if [ -n "$UID_U" ]; then
    userdel -r "$U"
    if id "$U" >/dev/null 2>&1; then garde "utilisateur $U (suppression impossible)"; else retire "utilisateur $U"; fi
fi
if [ -d "/home/$U" ]; then rm -rf "/home/$U"; fi
if [ -d "/home/$U" ]; then garde "/home/$U (suppression incomplète)"; else retire "/home/$U (bot, BASE, comptes MT5, préfixe Wine, historique)"; fi
step "4/6 🗑 suppression des autorisations, des réglages, des scripts et du paquet téléchargé…"
PKGDIR=$(cat /etc/scalpx/paquet 2>/dev/null)
if [ -n "$PKGDIR" ] && [ -f "$PKGDIR/linux/install.sh" ] && [ -f "$PKGDIR/bot/main.py" ]; then
    efface "$PKGDIR"                                      # ex. ~/scalpx-paquet (jamais un autre dossier)
fi
# réserve de mémoire (swap) ajoutée par ScalpX ; jamais celle du serveur
if [ -f /swapfile-scalpx ]; then
    swapoff /swapfile-scalpx 2>/dev/null
    if grep -q '^/swapfile-scalpx ' /proc/swaps; then garde "/swapfile-scalpx (encore utilisé, à supprimer après un redémarrage)"
    else efface /swapfile-scalpx; fi
    sed -i '\#^/swapfile-scalpx #d' /etc/fstab
fi
efface /etc/sysctl.d/60-scalpx.conf
efface /etc/sudoers.d/scalpx /etc/needrestart/conf.d/scalpx.conf /etc/modules-load.d/scalpx-ntsync.conf /etc/udev/rules.d/60-scalpx-ntsync.rules \
       /usr/local/sbin/scalpx-root-update /etc/scalpx
udevadm control --reload 2>/dev/null
rm -rf /var/log/scalpx-root-update.log /var/log/scalpx-installation.log /tmp/mt5setup.exe /tmp/webview2.exe /tmp/rf5setup.exe /root/scalpx-paquet.*

# ---------------------------------------------------------------- Wine, Xvfb, dépôt WineHQ
export DEBIAN_FRONTEND=noninteractive
APT=(-o DPkg::Lock::Timeout=600 -o APT::Get::AutomaticRemove=false)
ORIGINE=$(sed -n 's/^wine=//p' "$REG" 2>/dev/null | head -1)
NOTES=$(sed -n 's/^paquet=//p' "$REG" 2>/dev/null | grep -E '^(winehq-|wine|libwine|fonts-wine|(xvfb|cabextract)(:|$))')
FICHIERS=$(sed -n 's/^fichier=//p' "$REG" 2>/dev/null | grep -E '^/etc/apt/(sources\.list\.d|keyrings)/[^/]*winehq[^/]*$')
R_WINE=""; R_XVFB=""                                       # raison de garder Wine / Xvfb (vide = à retirer)
case "$ORIGINE" in
    scalpx)  ;;
    present) R_WINE="déjà installé avant ScalpX" ;;
    absent)  R_WINE="non installé par ScalpX" ;;
    *)       R_WINE="origine inconnue (rien ne prouve que ScalpX l'a installé)" ;;
esac
grep -qE '^xvfb(:|$)' <<<"$NOTES" || R_XVFB="non installé par ScalpX, ou origine inconnue"
A_RETIRER=""
if [ -z "$SUPPR_WINE" ]; then
    step "5/6 🍷 Wine, Xvfb et dépôt WineHQ : gardés, comme demandé."
    R_WINE="${R_WINE:-gardé à ta demande}"; R_XVFB="${R_XVFB:-gardé à ta demande}"
elif [ -z "$NOTES$FICHIERS" ]; then
    step "5/6 🍷 Wine, Xvfb et dépôt WineHQ : gardés (${R_WINE:-rien à retirer})."
else
    step "5/6 🔎 Wine sert-il à un autre programme de ce serveur ? Vérification (jusqu'à 5 min)…"
    AILLEURS=$(wine_ailleurs | html)
    if [ -n "$AILLEURS" ]; then                            # un autre robot tourne sous Wine : on ne touche à rien
        R_WINE="${R_WINE:-$AILLEURS}"; R_XVFB="${R_XVFB:-Wine sert à un autre programme}"
    fi
    [ -n "$R_XVFB" ] || R_XVFB=$(xvfb_ailleurs | html)
    # seulement les paquets NOTÉS et encore installés ; cabextract suit Wine (il ne sert qu'à lui)
    while read -r p; do
        [ -n "$p" ] && grep -qxF -- "$p" <<<"$AVANT" || continue
        case "$p" in
            xvfb|xvfb:*)             [ -n "$R_XVFB" ] || A_RETIRER+="$p"$'\n' ;;
            cabextract|cabextract:*) [ -n "$AILLEURS" ] || A_RETIRER+="$p"$'\n' ;;
            *)                       [ -n "$R_WINE" ] || A_RETIRER+="$p"$'\n' ;;
        esac
    done <<<"$NOTES"
fi
if [ -n "$A_RETIRER" ]; then
    mapfile -t LISTE <<<"${A_RETIRER%$'\n'}"
    # Essai à blanc : apt ne doit retirer QUE ces paquets, et n'en installer aucun à la place.
    ARCH=$(dpkg --print-architecture)
    if SIM=$(LC_ALL=C apt-get -s "${APT[@]}" purge "${LISTE[@]}" 2>&1); then
        AUTRES=$(sed -nE 's/^(Purg|Remv|Inst) ([^ ]+).*/\2/p' <<<"$SIM" | sed "s/:$ARCH\$//" | sort -u \
                 | grep -vxF -f <(printf '%s\n' "${LISTE[@]}" | sed "s/:$ARCH\$//") | ligne | html)
    else
        echo "$SIM"; AUTRES="(essai à blanc refusé par apt, voir $LOG)"
    fi
    if [ -n "$AUTRES" ]; then
        MOTIF="d'autres paquets seraient touchés : ${AUTRES:0:300}"
        R_WINE="${R_WINE:-$MOTIF}"; R_XVFB="${R_XVFB:-$MOTIF}"
        step "6/6 🍷 Wine et Xvfb gardés : $MOTIF"
    else
        step "6/6 🗑 suppression de : $(ligne <<<"$A_RETIRER")"
        apt-get "${APT[@]}" purge -y -qq "${LISTE[@]}" || { R_WINE="${R_WINE:-erreur apt, voir $LOG}"; R_XVFB="${R_XVFB:-erreur apt, voir $LOG}"; }
    fi
else
    step "6/6 🍷 aucun paquet à retirer."
fi
APRES=$(paquets)
# Dépôt WineHQ et clé : retirés seulement s'ils viennent de ScalpX, s'il ne reste aucun Wine et si rien d'autre n'y renvoie.
if [ -n "$SUPPR_WINE" ] && [ -n "$FICHIERS" ] && [ -z "${AILLEURS:-}" ] && [ -n "$APRES" ] && ! wine_pq <<<"$APRES" >/dev/null; then
    while read -r f; do case "$f" in /etc/apt/sources.list.d/*) efface "$f" ;; esac; done <<<"$FICHIERS"
    while read -r f; do case "$f" in /etc/apt/keyrings/*)
        grep -rqsF -- "$f" /etc/apt/sources.list /etc/apt/sources.list.d || efface "$f" ;; esac; done <<<"$FICHIERS"
    apt-get "${APT[@]}" update -qq
fi

# ---------------------------------------------------------------- bilan : liste réelle (dpkg avant / après)
PARTIS=$(comm -23 <(echo "$AVANT") <(echo "$APRES") | ligne)
[ -z "$PARTIS" ] || retire "paquets : $PARTIS"
RESTE_WINE=$(wine_pq <<<"$APRES" | ligne)
if [ -n "$RESTE_WINE" ] || command -v wine >/dev/null; then
    garde "<b>Wine</b> $(timeout 20 wine --version 2>/dev/null) : ${R_WINE:-présent}${RESTE_WINE:+ ($RESTE_WINE)}"
fi
if grep -qE '^xvfb(:|$)' <<<"$APRES"; then garde "<b>Xvfb</b> : ${R_XVFB:-présent}"; fi
if grep -qE '^cabextract(:|$)' <<<"$APRES"; then garde "cabextract"; fi
DEPOT=$( { grep -ls 'dl\.winehq\.org' /etc/apt/sources.list /etc/apt/sources.list.d/*; ls /etc/apt/keyrings/winehq-archive.key; } 2>/dev/null | ligne)
[ -z "$DEPOT" ] || garde "<b>dépôt WineHQ</b> : $DEPOT"
[ -z "$PARTIS" ] || garde "bibliothèques arrivées avec ces paquets (d'autres programmes peuvent s'en servir)"
garde "Python, et le journal $LOG"
efface /var/lib/scalpx
if [ -d "/home/$U" ] || id "$U" >/dev/null 2>&1; then
    TITRE="⚠️ <b>Désinstallation incomplète</b> : il reste des fichiers de $U. Journal : $LOG"
else
    TITRE="✅ <b>Bilan de la désinstallation</b> ($HOST)"
fi
efface /usr/local/sbin/scalpx-uninstall
step "$TITRE

🗑 <b>Supprimé</b>
$SUPPRIME
📦 <b>Conservé</b>
$CONSERVE" false
if [ ! -d "/home/$U" ]; then
    step "👋 <b>ScalpX est désinstallé de $HOST.</b>
Merci pour tout ce temps ensemble. Le bot de ce serveur ne répondra plus : tu peux le supprimer dans @BotFather.
Tes positions restent chez le broker, et tes presets t'attendent sur GitHub (☁️) pour le prochain serveur. Bonne chance ! 🍀" false
fi
