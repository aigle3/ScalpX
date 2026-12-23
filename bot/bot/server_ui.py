"""Bot 3.18.0 : écran 🖥 Serveur (Linux) : état, démarrage auto, mise à jour root, redémarrage, désinstallation."""
from __future__ import annotations

from core import server as sv
from .render import ago, esc
from .ui import Keyboard


def _bar(pct: float) -> str:
    n = max(0, min(10, round(pct / 10)))
    return "▓" * n + "░" * (10 - n)


def server_screen(st: sv.Stats | None, auto: dict[str, str], sudo: bool, flash: str = "",
                  webview: bool = False) -> tuple[str, Keyboard]:
    lines = ["🖥 <b>Serveur</b>", ""]
    if st is None:
        lines.append("⏳ Mesure en cours…")
    else:
        lines += [
            f"CPU    {_bar(st.cpu)} <b>{st.cpu:.0f} %</b> ({st.ncpu} cœurs, charge {st.load[0]:.1f} / {st.load[1]:.1f} / {st.load[2]:.1f})",
            f"RAM    {_bar(st.ram_pct)} <b>{st.ram_pct:.0f} %</b> ({st.ram_used_gb:.1f} / {st.ram_total_gb:.1f} Go)"
            + (f" · swap {st.swap_pct:.0f} %" if st.swap_pct else ""),
            f"Disque {_bar(st.disk_pct)} <b>{st.disk_pct:.0f} %</b> ({st.disk_free_gb:.1f} Go libres)",
            f"Allumé depuis {ago(st.uptime_s)}" + (f" · {st.temp:.0f} °C" if st.temp else ""),
            "", "🔥 <b>Processeur</b>",
            *[f"   {p.cpu:5.1f} %  {esc(p.label)}" for p in st.top_cpu],
            "", "🧠 <b>Mémoire</b>",
            *[f"   {p.mem_mb:6.0f} Mo  {esc(p.label)}" for p in st.top_mem],
        ]
    lines.append("")
    bad = [u for u, v in auto.items() if v != "enabled"]
    lines.append("✅ Bot et écran virtuel relancés automatiquement au démarrage du VPS" if not bad else
                 "⚠️ Pas relancé au démarrage du VPS : " + esc(", ".join(bad)) + " (touche ✅ Démarrage auto)")
    if not sudo:
        lines.append("⚠️ Droits administrateur du bot absents : relance <code>sudo bash linux/install.sh</code> "
                     "(services, redémarrage et désinstallation sans effet d'ici là)")
    lines.append("🧩 Pages web de MT5 (WebView2) : " + ("<b>actives</b> (≈ 300 Mo de RAM par terminal)" if webview else
                 "<b>coupées</b> (RAM économisée ; trading et EA non concernés)") + " — pris en compte au prochain lancement de chaque terminal")
    kb: Keyboard = [
        [("🔃 Actualiser", "d:srv"), ("🧩 " + ("Couper" if webview else "Réactiver") + " WebView2", "d:wvw")],
        [("✅ Démarrage auto", "d:sva")] if bad else [],
        [("⏱ Démarrage des terminaux", "d:dem")],                # Bot 4.31.0 : durée et cause mesurées
        [("🍷 Démarrage rapide", "d:grp")],                       # Bot 4.33.0 : groupes Wine de 4 (essai, puis tous)
        [("💻 Exécuter une commande", "d:shc")],                  # Bot 4.6.0 : diagnostic sans accès SSH
        [("🔁 Redémarrer le VPS", "d:rbt"), ("♻️ Réinitialiser", "d:rz")],
        [("🧨 Tout désinstaller", "d:uni")],
        [("⬅ Système", "d:sys")],
    ]
    text = "\n".join(lines)
    return (f"{flash}\n\n{text}" if flash else text), [r for r in kb if r]


def wine_choice(o: sv.WineOrigin, remove: bool) -> tuple[str, Keyboard]:
    """Bot 4.29.3 : confirmation séparée « Wine, Xvfb et dépôt WineHQ » de la désinstallation (« Garder » par défaut)."""
    origin = {"scalpx": "Wine a été installé par ScalpX.",
              "present": "Wine était <b>déjà là avant ScalpX</b> : il sera gardé.",
              "absent": "Wine n'a pas été installé par ScalpX : il sera gardé."}.get(
                  o.state, "Origine de Wine <b>inconnue</b> (serveur installé avant ce suivi) : il sera gardé.")
    lines = ["🍷 <b>Wine, Xvfb et dépôt WineHQ</b>", origin, ""]
    kb: Keyboard = [[(("✔ " if not remove else "") + "🍷 Garder Wine", "d:uniw:keep")]]
    if o.packages or o.files:
        lines += ["Ajoutés par ScalpX : <code>" + esc(", ".join([p.split(":")[0] for p in o.packages]
                                                              + (["dépôt WineHQ"] if o.files else []))) + "</code>", "",
                  "Si d'autres robots MT4 / MT5 tournent sur ce serveur, garde Wine : sans lui, ils ne redémarrent plus. "
                  "Si tu choisis de supprimer, le serveur vérifie d'abord que personne d'autre ne s'en sert ; au moindre doute, il garde tout."]
        kb.append([(("✔ " if remove else "") + "🗑 Supprimer Wine, Xvfb et le dépôt", "d:uniw:del")])
    else:
        lines.append("Rien à supprimer ici : ScalpX n'a rien noté comme ajouté par lui.")
    kb += [[("▶ Continuer", "d:uniw:go")], [("✖ Annuler", "d:unino")]]
    return "\n".join(lines), kb
