# ScalpX — registre de ce que l'installation a AJOUTÉ au serveur (chargé par install.sh, jamais lancé seul).
# Écrit /var/lib/scalpx/installed-by-scalpx, lu par scalpx-uninstall : seul ce qui y est noté peut être désinstallé.
# Le serveur peut être partagé avec d'autres robots MT4 / MT5 : dans le doute, Wine n'est PAS noté comme ajouté par ScalpX.
#   wine=scalpx    Wine installé par ScalpX (ses paquets suivent, un par ligne « paquet=… »)
#   wine=present   Wine déjà là avant la première installation de ScalpX
#   wine=inconnu   origine inconnue (serveur installé avant ce registre, ou Wine changé par quelqu'un d'autre)
#   paquet=… / fichier=…   paquets et fichiers du dépôt WineHQ ajoutés par ScalpX
REG=/var/lib/scalpx/installed-by-scalpx
REG_CLE=/etc/apt/keyrings/winehq-archive.key
REG_AVANT=""; REG_FICHIERS_AVANT=""; REG_CMD_AVANT=""; REG_DEJA=""; REG_OUVERT=""

reg_paquets() {                                             # paquets Wine, Xvfb et cabextract présents sur le serveur
    dpkg-query -W -f '${db:Status-Status} ${binary:Package}\n' 2>/dev/null | grep -Ev '^(config-files|not-installed) ' \
        | cut -d' ' -f2 | grep -E '^(winehq-|wine|libwine|fonts-wine|(xvfb|cabextract)(:|$))' | LC_ALL=C sort || true
}
reg_wine()     { grep -Ev '^(xvfb|cabextract)(:|$)' || true; }
reg_fichiers() {                                            # sources apt qui pointent vers WineHQ, et la clé
    { grep -ls 'dl\.winehq\.org' /etc/apt/sources.list /etc/apt/sources.list.d/* || true
      if [ -e "$REG_CLE" ]; then echo "$REG_CLE"; fi; } 2>/dev/null
}
reg_lire()     { sed -n "s/^$1=//p" "$REG" 2>/dev/null || true; }
reg_dans()     { grep -qxF -- "$1" <<<"$2"; }               # la ligne $1 est-elle dans la liste $2 ?

reg_avant() {                                               # à appeler AVANT le premier apt-get install
    REG_AVANT=$(reg_paquets); REG_FICHIERS_AVANT=$(reg_fichiers); REG_CMD_AVANT=$(command -v wine || true)
    # ScalpX déjà sur ce serveur mais pas de registre : installé par une ancienne version, origine de Wine inconnue
    if [ ! -f "$REG" ] && { [ -e /etc/scalpx/installation ] || [ -e /etc/systemd/system/scalpx-bot.service ] || id "$U" >/dev/null 2>&1; }; then
        REG_DEJA=1
    fi
    REG_OUVERT=1
}

reg_noter() {                                               # à appeler APRÈS les installations (ou à l'arrêt du script)
    [ -n "$REG_OUVERT" ] || return 0
    local vieux vieuxf etat apres autre="" p f tmp
    vieux=$(reg_lire paquet); vieuxf=$(reg_lire fichier); etat=$(reg_lire wine); apres=$(reg_paquets)
    # Wine présent avant cette installation et pas noté par ScalpX = celui de quelqu'un d'autre
    while read -r p; do [ -z "$p" ] || reg_dans "$p" "$vieux" || autre=1; done <<<"$(reg_wine <<<"$REG_AVANT")"
    if [ -z "$(reg_wine <<<"$REG_AVANT")" ] && [ -n "$REG_CMD_AVANT" ]; then autre=1; fi      # Wine installé hors apt
    if [ -n "$autre" ]; then
        case "$etat" in present|inconnu) ;; scalpx) etat=inconnu ;; *) etat=present; if [ -n "$REG_DEJA" ]; then etat=inconnu; fi ;; esac
    elif [ -n "$(reg_wine <<<"$apres")" ]; then etat=scalpx
    else etat=absent; fi
    mkdir -p "$(dirname "$REG")"; tmp="$REG.tmp"
    { echo "# ScalpX : ce que l'installation a ajouté à ce serveur (lu par la désinstallation, ne pas modifier)"
      echo "wine=$etat"
      while read -r p; do
          [ -n "$p" ] || continue
          case "$p" in
              xvfb|xvfb:*|cabextract|cabextract:*) if reg_dans "$p" "$vieux" || ! reg_dans "$p" "$REG_AVANT"; then echo "paquet=$p"; fi ;;
              *) if [ "$etat" = scalpx ]; then echo "paquet=$p"; fi ;;
          esac
      done <<<"$apres"
      while read -r f; do
          [ -n "$f" ] || continue
          if reg_dans "$f" "$vieuxf" || ! reg_dans "$f" "$REG_FICHIERS_AVANT"; then echo "fichier=$f"; fi
      done <<<"$(reg_fichiers)"
    } > "$tmp"
    chmod 644 "$tmp"; mv -f "$tmp" "$REG"; REG_OUVERT=""
}
