"""Rendu des messages Telegram (HTML) : tableau de bord, fiche compte, déploiement. Fonctions pures, testables."""
from __future__ import annotations

import html
import time
from typing import Iterable

from core.summary import FILTER_LABELS, SORT_LABELS, AccountView, Totals

def state_name(st) -> str:
    """Bot 4.28.3 : état de l'EA en clair (le code interne ARRET_500 n'est plus affiché)."""
    return f"ARRÊT {at_limit([st]).upper()}" if st.etat == "ARRET_500" else st.etat


def state_tag(st) -> str:
    """Étiquette d'état d'une ligne de compte. Bot 4.28.2 : 🏁 + seuil d'arrêt réglé sur le compte (avant : « 500 » en dur)."""
    if st.etat == "ARRET_500":
        return f" 🏁{st.seuil_arret:.0f}" if st.seuil_arret > 0 else " 🏁"
    return " ⏸" if st.etat == "PAUSE" else ""


def esc(s: object) -> str:
    return html.escape(str(s), quote=False)


def bar(frac: float, n: int = 5) -> str:
    """Barre de progression ▰▰▰▱▱ (frac 0..1, plafonnée)."""
    f = 0.0 if frac != frac else max(0.0, min(1.0, frac))
    full = int(round(f * n))
    return "▰" * full + "▱" * (n - full)


def money(v: float, cur: str = "", sign: bool = False) -> str:
    s = f"{v:+,.2f}" if sign else f"{v:,.2f}"
    s = s.replace(",", " ")
    return f"{s} {cur}".strip()


def ago(seconds: float) -> str:
    s = int(max(0, seconds))
    if s < 90:
        return f"{s} s"
    if s < 5400:
        return f"{s // 60} min"
    if s >= 2 * 86400:
        return f"{s // 86400} j {(s % 86400) // 3600} h"
    return f"{s // 3600} h {(s % 3600) // 60:02d}"


def welcome_empty() -> str:
    return ("👋 <b>ScalpX — pilotage central</b>\n\nAucun compte pour le moment.\n"
            "Touche <b>➕ Nouveau compte</b> pour créer le premier terminal "
            "(numéro de compte, mot de passe, serveur).")


SEP = "━━━━━━━━━━━━━━━━━━"
ICON_ORDER = (("🟢", "actif"), ("🟠", "alerte"), ("🔴", "arrêté"), ("⚙️", "maint."), ("🔒", "clôture"), ("⚪", "à l'arrêt"), ("🅿️", "garé au seuil d'arrêt"), ("🟧", "garé, capital insuffisant"), ("🌙", "week-end"))


PARKED = ("PARK", "PARKLOW")


def is_parked(v: AccountView) -> bool:
    """Bot 4.17.1 : terminal garé (🅿️ seuil d'arrêt / 🟧 capital insuffisant) : son dernier statut est celui d'avant l'arrêt."""
    return getattr(v.health, "code", "") in PARKED


def home_line(v: AccountView, label_w: int = 10) -> str:
    """Ligne compacte de l'accueil : icône, nom, solde, barre.
    Objectif en cours sur ce compte → barre de l'objectif (🎯) ; sinon → progression vers le seuil d'arrêt.
    Compte garé : jamais de 🎯 (ancien statut), progression vers le seuil d'arrêt."""
    name = v.inst.label[:label_w].ljust(label_w)
    if v.st is None:
        return f"{v.health.icon} {name} {'—':>9}"
    st = v.st
    if is_parked(v):
        pct = int(round(min(st.progress500(), 9.99) * 100))
        return f"{v.health.icon} {name} {st.solde:>9.2f} {bar(st.progress500())} {pct:>3}%"
    if st.objectif_actif:
        frac = max(0.0, min(st.objectif_progression, 100.0)) / 100
        return f"{v.health.icon} {name} {st.solde:>9.2f} {bar(frac)} {frac * 100:>3.0f}% 🎯"
    pct = int(round(min(st.progress500(), 9.99) * 100))
    return f"{v.health.icon} {name} {st.solde:>9.2f} {bar(st.progress500())} {pct:>3}%{state_tag(st)}"


def _hhmm(s: str) -> str:
    """« 2026.10.28 14:30 » → « 14:30 » (ou « 29/10 14:30 » si ce n'est pas aujourd'hui)."""
    if len(s) < 16:
        return s
    if s[:10] == time.strftime("%Y.%m.%d"):
        return s[11:16]
    return f"{s[8:10]}/{s[5:7]} {s[11:16]}"


def _in_min(m: int) -> str:
    if m < 0:
        return "en cours"
    return f"dans {m} min" if m < 90 else f"dans {m // 60} h {m % 60:02d}"


def news_item(n) -> str:
    return f"{'🔴' if n.haute else '🟠'} {_hhmm(n.heure)} {esc(n.devise)} {esc(n.nom[:40])} ({_in_min(n.dans_min)})"


def trading_ref(views: list[AccountView], now: float):
    """Statut de référence pour l'état du trading (tous les robots ont les mêmes réglages).
    Bot 4.9.1 : TOUJOURS le même compte (le premier par numéro parmi ceux qui répondent), plus « le plus récent » :
    sinon l'accueil changeait de compte à chaque mise à jour et les lignes clignotaient."""
    fresh = [v.st for v in views if v.st is not None and v.st.age_s(now) < 120]
    return min(fresh, key=lambda s: (str(s.id), s.login)) if fresh else None


def _blocked(st) -> bool:
    return st.trading_autorise is False or (st.trading_autorise is None and bool(st.raison_blocage))


def next_launch(st) -> str:
    """« · prochain créneau 09:00 » / « · mode continu » (EA 7.8.0) / « » : quand le prochain objectif sera lancé."""
    if st is None:
        return ""
    if st.mode_continu:
        return " · mode continu" + (" : filtres OK, lancement à la clôture M5" if st.continu_arme else "")
    return f" · prochain créneau {_hhmm(st.prochain_creneau)}" if st.prochain_creneau else ""


def goal_line(views: list[AccountView], st, now: float) -> str:
    """🎯 Objectif en cours : gagné / à gagner (total des comptes en objectif) + barre ; le détail est sur chaque ligne de compte."""
    fresh = [v for v in views if v.st is not None and v.st.age_s(now) < 120]
    on = [v for v in fresh if v.st.objectif_actif]
    if not on:
        return "🎯 Aucun objectif en cours" + next_launch(st)
    cur = on[0].st.devise
    want = sum(max(0.0, v.st.objectif_cible - v.st.objectif_depart) for v in on)
    got = sum(max(0.0, v.st.objectif_cible - v.st.objectif_depart) * max(0.0, min(v.st.objectif_progression, 100.0)) / 100 for v in on)
    frac = got / want if want > 0 else 0.0
    who = "" if len(fresh) == 1 else f" {len(on)}/{len(fresh)} comptes"
    return (f"🎯 <b>Objectif{who}</b> : {money(got, '', True)} / {money(want, cur, True)} "
            f"{bar(frac)} {frac * 100:.0f} %")


def stop_limit(sts) -> str:
    """Bot 4.18.0 : seuil d'arrêt réglé (preset), au lieu de « 500 » écrit en dur. Plusieurs valeurs : la plus fréquente.
    Bot 4.28.2 : "" si aucun compte ne donne son seuil (plus de 500 par défaut)."""
    vals = [round(getattr(s, "seuil_arret", 0) or 0) for s in sts if s is not None]
    vals = [v for v in vals if v > 0]
    if not vals:
        return ""
    return f"{max(set(vals), key=vals.count):.0f}"


def at_limit(sts) -> str:
    """« à 1500 », ou « au seuil d'arrêt » si le réglage n'est pas connu."""
    lim = stop_limit(sts)
    return f"à {lim}" if lim else "au seuil d'arrêt"


def live_limit(views: list[AccountView]) -> str:
    """« au seuil d'arrêt (1500) » : valeur réglée sur les comptes (les garés ont un ancien statut : seulement à défaut)."""
    lim = stop_limit([v.st for v in views if not is_parked(v)]) or stop_limit([v.st for v in views])
    return "au seuil d'arrêt" + (f" ({lim})" if lim else "")


def _head(st, npos: int) -> tuple[str, bool]:
    """État du trading (titre) ; second élément : True si le robot est arrêté (pas de ligne « nouvelles séries »)."""
    if st.etat == "ARRET_500":
        return f"🏁 <b>Arrêt {at_limit([st])}</b> : retrait attendu", True
    if st.vacances:
        return "🏖 <b>Vacances</b> : aucune nouvelle série", True
    if st.etat == "PAUSE" or (st.objectif_actif and not st.ea_demarre):
        return "⏸ <b>En pause</b>" + (f" jusqu'à {_hhmm(st.pause_jusqua)}" if st.pause_jusqua else ""), True
    if not st.objectif_actif:
        if st.mode_continu:                                  # EA 7.8.0
            return ("⏳ <b>Mode continu</b> : filtres OK, lancement à la clôture M5" if st.continu_arme
                    else "🔁 <b>Mode continu</b> : attend que tous les filtres soient OK"), True
        return "⚪ <b>À l'arrêt</b> : attend un objectif", True
    return ("🟢 <b>En train de trader</b>" if npos else "🟡 <b>En attente</b> : aucune position"), False


def trading_block(views: list[AccountView], now: float) -> list[str]:
    """Bloc « en tout premier » de l'accueil : état, positions, nouvelles séries, filtres (résumé), news."""
    st = trading_ref(views, now)
    sts = [v.st for v in views if v.st is not None and v.st.age_s(now) < 120]
    if st is None:
        return ["🤖 <b>Trading : aucune donnée</b> (aucun robot ne répond)"]
    npos = sum(s.positions for s in sts)
    nacc = sum(1 for s in sts if s.positions > 0)
    flot = sum(s.flottant_ea for s in sts)
    # titre : un compte en objectif l'emporte ; « arrêt au seuil d'arrêt » seulement si tous les comptes y sont (sinon ligne 🏁 dédiée)
    pick = ([s for s in sts if s.objectif_actif] or [s for s in sts if s.etat != "ARRET_500"] or sts)
    head, stopped = _head(min(pick, key=lambda s: (str(s.id), s.login)), npos)      # Bot 4.9.1 : compte stable
    lines = [head]
    if npos:
        lines.append(f"📌 {npos} position(s)" + (f" sur {nacc} comptes" if nacc > 1 else "") + f" · flottant {money(flot, st.devise, True)}")
    else:
        lines.append("📌 Aucune position")
    # Bot 4.14.3 : un compte en objectif SANS position alors que d'autres tradent : dit pourquoi, compte par compte
    if npos:
        idle = [(v.inst.login, v.st) for v in views if v.st is not None and v.st.age_s(now) < 120
                and v.st.objectif_actif and v.st.etat == "ACTIF" and v.st.positions == 0]
        for login, s in sorted(idle, key=lambda x: x[0]):
            age = getattr(s, "tick_age_s", None)
            if isinstance(age, (int, float)) and not isinstance(age, bool) and age >= 60:
                why = f"📡 aucun prix reçu depuis {int(age // 60)} min (relance automatique du terminal à 5 min)"
            elif s.raison_blocage:
                why = esc(s.raison_blocage)
            else:
                why = "entrée manquée au dernier signal (spread, filtre…), attend le suivant"
            lines.append(f"   ⏳ {login} sans position : {why}")
    cut = next((s.coupure_en_cours for s in sts if s.coupure_en_cours), "")
    if cut:                                                  # EA 7.0.0 : coupure passée pendant une série
        lines.append(f"⛔ Coupure {esc(cut)} : la série en cours finit au TP, puis l'objectif est annulé")
    if not stopped:
        # Bot 4.9.1 : décidé sur TOUS les comptes concernés (avant : un seul compte, différent à chaque mise à jour)
        group = [s for s in pick if s.etat != "ARRET_500"] or pick
        blk = sorted((s for s in group if _blocked(s)), key=lambda s: (str(s.id), s.login))
        free = [s for s in group if not _blocked(s)]
        if blk and not free:
            lines.append(f"⛔ Nouvelles séries <b>bloquées</b> : {esc(blk[0].raison_blocage or '?')}")
        else:
            sigs = [s.signal for s in free if s.signal in ("achat", "vente")]
            top = max(("achat", "vente"), key=sigs.count) if sigs else ""
            sig = {"achat": " (achat)", "vente": " (vente)"}.get(top, "")
            lines.append(f"✅ Entrée au prochain signal{sig}")
            if blk:
                lines.append(f"   ⛔ {len(blk)} compte(s) bloqué(s) : {esc(blk[0].raison_blocage or '?')}")
    if st.filtres is None:
        lines.append("🛡 Filtres : détail après la mise à jour de l'EA (5.5.0)")
        return lines
    on = [f for f in st.filtres if f.actif]                  # filtres désactivés : non affichés
    bad = [f for f in on if not f.ok]
    if not on:
        flt = "🛡 Aucun filtre actif"
    else:
        flt = f"🛡 Filtres {len(on) - len(bad)}/{len(on)} OK" if not bad else f"🛡 Filtres <b>{len(on) - len(bad)}/{len(on)} OK</b>"
    lines.append(flt)
    for f in bad:
        lines.append(f"   🔴 {esc(f.nom)}" + (f" : {esc(f.raison)}" if f.raison else ""))
    if not st.news_filtre:
        lines.append("📰 Filtre News <b>désactivé</b> : le robot trade pendant les annonces")
    elif st.news_bloque:
        lines.append(f"📰 <b>NEWS EN COURS</b> : {esc(st.news_raison)} → pas de nouvelle entrée")
    if st.news:
        more = f" · +{len(st.news) - 1} autre(s) : 🧭" if len(st.news) > 1 else ""
        lines.append(f"📅 {news_item(st.news[0])}{more}")
    else:
        lines.append("📅 Aucune news importante dans les 24 h")
    return lines


def withdraw_lines(views: list[AccountView], cur: str) -> list[str]:
    """Comptes arrivés au seuil (ARRET_500) : montant à retirer sur chacun (le robot reprend seul après le retrait)."""
    due = due_withdrawals(views)
    if not due:
        return []
    total = sum(v.st.to_retire() for v in due)
    out = [f"🏁 <b>{len(due)} compte(s) {at_limit([v.st for v in due])}</b> · à retirer <b>{money(total, cur)}</b> :"]
    out += [f"   💸 {esc(v.inst.label)} : <b>{money(v.st.to_retire(), v.st.devise)}</b> (laisser {v.st.seuil_reprise:.0f})"
            for v in due[:6]]
    if len(due) > 6:
        out.append(f"   … et {len(due) - 6} autre(s) : 👥 Comptes")
    return out


def due_withdrawals(views: list[AccountView]) -> list[AccountView]:
    return sorted((v for v in views if v.st is not None and v.st.etat == "ARRET_500"), key=lambda v: v.inst.label.lower())


def withdraw_text(views: list[AccountView], history: list, total_all: float, total_30: float, since: dict[str, int],
                  cur: str, now: float, labels: dict[str, str], near_pct: float = 0.8) -> str:
    """💸 Retraits : comptes au seuil d'arrêt (montant, depuis quand), comptes bientôt au seuil d'arrêt, derniers retraits."""
    lines = ["💸 <b>Retraits</b>", ""]
    due = due_withdrawals(views)
    lim = at_limit([v.st for v in views if not is_parked(v)] or [v.st for v in views])
    if due:
        tot = sum(v.st.to_retire() for v in due)
        lines.append(f"🏁 <b>À retirer maintenant</b> ({len(due)} compte(s)) : <b>{money(tot, cur)}</b>")
        rows = []
        for v in due:
            t0 = since.get(v.inst.id, 0)
            wait = f" · {ago(now - t0)}" if t0 else ""
            rows.append(f"{v.inst.label[:10]:<10} {v.st.solde:>8.2f} → {v.st.to_retire():>8.2f}{wait}")
        lines.append("<pre>" + esc("\n".join(rows)) + "</pre>")
        ref = due[0].st
        lines.append(f"Retire la somme indiquée (il reste {ref.seuil_reprise:.0f}) : le robot repart <b>tout seul</b> "
                     f"dès que le solde est entre {ref.seuil_reprise:.0f} et {ref.seuil_arret:.0f}.")
    else:
        lines.append(f"✅ Aucun compte {lim} : rien à retirer.")
    near = sorted((v for v in views if v.st is not None and v.st.etat != "ARRET_500" and v.st.progress500() >= near_pct),
                  key=lambda v: -v.st.progress500())
    if near:
        lines += ["", f"🔜 <b>Bientôt {lim}</b> (≥ {near_pct * 100:.0f} %)"]
        lines.append("<pre>" + esc("\n".join(f"{v.inst.label[:10]:<10} {v.st.solde:>8.2f} {bar(v.st.progress500())} "
                                                f"{v.st.progress500() * 100:>3.0f}%" for v in near[:8])) + "</pre>")
    lines += ["", "📜 <b>Derniers retraits</b>"]
    if history:
        rows = [f"{time.strftime('%d/%m', time.localtime(r['ts']))} {labels.get(r['iid'], r['iid'])[:10]:<10} {r['amount']:>9.2f}"
                for r in history[:10]]
        lines.append("<pre>" + esc("\n".join(rows)) + "</pre>")
    else:
        lines.append("<i>aucun retrait enregistré</i>")
    lines.append(f"Total retiré : <b>{money(total_all, cur)}</b> · 30 derniers jours : {money(total_30, cur)}")
    return "\n".join(lines)


def withdraw_reminder(views: list[AccountView], since: dict[str, int], now: float) -> str | None:
    """Rappel quotidien : None si aucun compte n'attend de retrait."""
    due = due_withdrawals(views)
    if not due:
        return None
    cur = due[0].st.devise
    tot = sum(v.st.to_retire() for v in due)
    lines = [f"💸 <b>Rappel : {len(due)} compte(s) {at_limit([v.st for v in due])}</b> attendent un retrait ({money(tot, cur)}) :"]
    for v in due:
        t0 = since.get(v.inst.id, 0)
        lines.append(f"   • {esc(v.inst.label)} : <b>{money(v.st.to_retire(), v.st.devise)}</b>" + (f" (depuis {ago(now - t0)})" if t0 else ""))
    lines.append("Le robot de ces comptes reste arrêté jusqu'au retrait. Détail : 💸 Retraits.")
    return "\n".join(lines)


HOME_GROUPS = (("alert", "⚠️ <b>À vérifier</b>"), ("goal", "🎯 <b>En objectif</b>"), ("wait", "🟢 <b>En attente d'un signal</b>"),
               ("pause", "⏸ <b>En pause</b>"), ("due", "🏁 <b>Retrait attendu</b>"), ("park", "🅿️ <b>Garés au seuil d'arrêt</b>"),
               ("low", "🟧 <b>Capital insuffisant</b> (vérifiés toutes les 30 min)"), ("off", "⚪ <b>Arrêtés / maintenance</b>"))


def home_group(v: AccountView) -> str:
    """Bot 4.19.0 : groupe d'un compte sur l'accueil."""
    code = getattr(v.health, "code", "")
    if code == "PARKLOW":
        return "low"
    if code == "PARK":
        return "park"
    if v.health.icon in ("🟠", "🔴"):
        return "alert"
    st = v.st
    if st is None or (v.health.icon != "🟢" and code != "WEEKEND"):   # Bot 4.21.0 : 🌙 rangé selon son dernier état
        return "off"
    if st.etat == "ARRET_500":
        return "due"
    if st.etat == "PAUSE":
        return "pause"
    return "goal" if st.objectif_actif else "wait"


def group_line(v: AccountView, grp: str, label_w: int = 10) -> str:
    """Ligne d'un compte selon son groupe : montant à retirer (🏁 / 🅿️), montant manquant (🟧), sinon ligne habituelle."""
    st = v.st
    name = v.inst.label[:label_w].ljust(label_w)
    if st is not None and grp in ("due", "park"):
        return f"{v.health.icon} {name} {st.solde:>9.2f} → retirer {st.to_retire():.2f}"
    if st is not None and grp == "low":
        miss = (st.seuil_reprise or 0) - st.solde
        return (f"{v.health.icon} {name} {st.solde:>9.2f} manque {miss:.2f}" if miss > 0.005
                else f"{v.health.icon} {name} {st.solde:>9.2f} ≥ {st.seuil_reprise:.0f} : relance ≤ 30 min")
    return home_line(v, label_w)


def home_groups(views: list[AccountView], max_lines: int = 40) -> list[str]:
    """Bot 4.19.0 : comptes de l'accueil rangés par groupe (titre + nombre), triés dans chaque groupe."""
    by: dict[str, list[AccountView]] = {}
    for v in views:
        by.setdefault(home_group(v), []).append(v)
    out, left = [], max_lines
    for grp, title in HOME_GROUPS:
        vs = by.get(grp) or []
        if not vs or left <= 0:
            continue
        if grp == "low":
            vs.sort(key=lambda v: (-(v.st.solde if v.st else 0), v.inst.label.lower()))
        elif grp in ("due", "park"):
            vs.sort(key=lambda v: (-(v.st.to_retire() if v.st else 0), v.inst.label.lower()))
        else:
            vs.sort(key=_home_order)
        out.append(f"{title} · {len(vs)}")
        out.append("<pre>" + "\n".join(esc(group_line(v, grp)) for v in vs[:left]) + "</pre>")
        left -= len(vs)
    if len(views) > max_lines:
        out.append(f"… et {len(views) - max_lines} autre(s) : 👥 Comptes")
    return out


def _home_order(v: AccountView):
    """Ordre de l'accueil : alertes d'abord, puis comptes en objectif, puis du plus avancé au moins avancé (barre affichée)."""
    st = v.st
    if st is None:
        frac, goal = -1.0, False
    elif st.objectif_actif:
        frac, goal = max(0.0, min(st.objectif_progression, 100.0)) / 100, True
    else:
        frac, goal = st.progress500(), False
    return (v.health.icon != "🔴", v.health.icon != "🟠", not goal, -frac, v.inst.label.lower())


def slot_stats_text(stats: dict, days: int, n_accounts: int, cur: str) -> str:
    """🕐 Statistiques par créneau : essais, taux de réussite, net, durée moyenne, pire drawdown ; verdict."""
    from core.slotstats import slot_key, total
    head = [f"🕐 <b>Statistiques par créneau</b> — {days} derniers jours",
            f"<i>{n_accounts} compte(s) · heures du fuseau de l'EA</i>", ""]
    rows = [s for s in stats.values() if s.launched or s.skipped]
    if not rows:
        return "\n".join(head + ["Aucun objectif de créneau sur la période.",
                                 "<i>Les statistiques se remplissent à chaque créneau lancé.</i>"])
    rows.sort(key=lambda s: slot_key(s.slot))
    t = total(stats)
    be = t.avg_loss / (t.avg_loss + t.avg_gain) if t.losses and t.avg_gain > 0 else None

    def line(s) -> str:
        rate = f"{s.rate * 100:>3.0f}%" if s.rate is not None else "  — "
        dur = f"{s.avg_minutes:>4.0f}m" if s.durations else "    —"
        dd = f"{s.worst_dd:>4.1f}%" if s.dds else "    —"
        warn = " ⚠" if s.lost and be is not None and s.rate is not None and s.rate < be else ""
        return f"{s.slot:>5} {s.launched:>3} {rate} {s.net:>+8.2f} {dur} {dd}{warn}"

    table = [f"{'Heure':>5} {'N':>3} {'Réus':>4} {'Net':>8} {'Durée':>5} {'DDmax':>5}"] + [line(s) for s in rows] + ["─" * 36, line(t)]
    out = head + ["<pre>" + esc("\n".join(table)) + "</pre>"]
    out.append(f"✅ {t.won} réussi(s) · 🚨 {t.lost} stop loss d'urgence · ⏳ {t.open} en cours / interrompu(s)")
    if t.gains or t.losses:
        out.append(f"Gain moyen {money(t.avg_gain, cur, True)}" +
                   (f" · perte moyenne (SL) {money(-t.avg_loss, cur, True)}" if t.losses else ""))
    if be is not None:
        ok = t.rate is not None and t.rate >= be
        out.append(f"Seuil de rentabilité : <b>{be * 100:.0f} %</b> de réussite → "
                   + ("✅ atteint" if ok else "❌ <b>pas atteint</b>") + f" ({t.rate * 100:.0f} %)")
    done = [s for s in rows if s.done >= 3]
    if done:
        best = max(done, key=lambda s: s.net)
        worst = min(done, key=lambda s: s.net)
        out.append(f"🏆 Meilleur : <b>{best.slot}</b> ({money(best.net, cur, True)})"
                   + (f" · 👎 Pire : <b>{worst.slot}</b> ({money(worst.net, cur, True)})" if worst is not best and worst.net < 0 else ""))
    extra = []
    if t.skipped:
        extra.append(f"{t.skipped} créneau(x) sauté(s)")
    if t.cancelled:
        extra.append(f"{t.cancelled} annulé(s) (sans entrée ou coupure)")
    if t.session_stops:
        extra.append(f"{t.session_stops} limite(s) de perte de session")
    if extra:
        out.append("ℹ️ " + " · ".join(extra))
    out.append("<i>N = objectifs lancés ; ⚠ = sous le seuil de rentabilité. Il faut 2 à 3 semaines pour juger un créneau.</i>")
    return "\n".join(out)


def mode_line(views: list[AccountView], now: float) -> str:
    """Bot 3.18.2 : mode de lancement des objectifs, toujours visible en haut de l'accueil (continu ou créneaux)."""
    fresh = [v.st for v in views if v.st is not None and v.st.age_s(now) < 120]
    if not fresh:
        return ""
    n = sum(1 for st in fresh if st.mode_continu)
    if n == len(fresh):
        return "🔁 <b>Mode continu</b> : objectif lancé dès que tous les filtres sont OK (clôture M5)"
    if n == 0:
        return "🕐 <b>Mode créneaux</b> : objectif lancé aux heures prévues"
    return f"🔀 <b>Modes mélangés</b> : {n} compte(s) en continu, {len(fresh) - n} en créneaux"


def home_text(views: list[AccountView], t: Totals, vps: dict[str, float], cur: str, bot_v: str, ea_v: str,
              update_pending: bool, data_age_s: float | None, now: float, max_lines: int = 40,   # Bot 3.4.0 : tous les comptes (40 tient dans un message)
              extra_alerts: list[str] | None = None, weekend: str = "") -> str:
    """Accueil compact : état du trading, argent, alertes, puis une ligne par compte (objectif 🎯 ou vers le seuil d'arrêt).
    Bot 4.21.0 : `weekend` (bandeau) → terminaux fermés : l'état affiché est le dernier connu (heure de ces statuts)."""
    c = "" if t.currency_mixed else cur
    live = [v for v in views if not is_parked(v)]            # Bot 4.17.1 : comptes garés hors état du trading / objectif
    clock = now                                              # Bot 4.21.0 : week-end → données « fraîches » à leur heure
    if weekend:
        wk_ts = [v.st.ts for v in live if v.st is not None and getattr(v.health, "code", "") == "WEEKEND" and v.st.ts]
        if wk_ts:
            clock = max(wk_ts) + 1
    tb = trading_block(live, clock)
    if weekend:
        lines = [f"📊 <b>ScalpX</b> {time.strftime('%H:%M', time.localtime(now))} · 🌙 <b>Mode week-end</b>", weekend]
        if clock != now:
            from core.weekend import DAYS
            lt = time.localtime(clock)
            lines.append(f"<i>Dernier état des comptes : {DAYS[lt.tm_wday]} {time.strftime('%d/%m %H:%M', lt)}</i>")
    else:
        lines = [f"📊 <b>ScalpX</b> {time.strftime('%H:%M', time.localtime(now))} · {tb[0]}"]
    ml = mode_line(live, clock)
    if ml:
        lines.append(ml)
    lines.append(SEP)
    lines += tb[1:]
    lines.append(SEP)
    money_line = f"💰 <b>{money(t.balance, c)}</b> · jour {money(t.pl_jour, c, True)}"
    if t.pl_latent:
        money_line += f" · latent {money(t.pl_latent, c, True)}"
    lines.append(money_line)
    lines += withdraw_lines(views, c)
    alerts = [v for v in views if v.health.icon in ("🟠", "🔴")]
    lines += extra_alerts or []
    if alerts:
        for v in alerts[:3]:
            why = "; ".join(v.health.reasons[:2]) if v.health.reasons else "à vérifier"
            lines.append(f"{v.health.icon} <b>{esc(v.inst.label)}</b> : {esc(why)}")
        if len(alerts) > 3:
            lines.append(f"… et {len(alerts) - 3} autre(s) alerte(s)")
    others = "   ".join(f"{icon} {t.by_icon[icon]}" for icon, _ in ICON_ORDER if t.by_icon.get(icon, 0) and icon != "🟢")
    ok_line = f"🟢 {t.by_icon.get('🟢', 0)}/{t.count}" + (f"   {others}" if others else "")
    if not alerts and not extra_alerts:
        ok_line += " · ✅ aucune alerte"
    hot = [f"{k.upper()} {vps.get(k, 0):.0f}%" for k, lim in (("cpu", 85), ("ram", 85), ("disk", 90)) if vps.get(k, 0) >= lim]
    lines.append(ok_line + (" · ⚠️ VPS " + " ".join(hot) if hot else " · 🖥 VPS OK"))
    if update_pending:
        lines.append("🔔 Mise à jour disponible : 🛠 Système")
    old = sum(1 for v in views if v.outdated)
    if old:                                  # nouvel EA compilé dans BASE, pas encore déployé partout (rappel permanent)
        lines.append(f"🔔 EA {esc(ea_v or '?')} à déployer sur {old} compte(s) : ⚡ Actions → 🚀 Déployer l'EA")
    if data_age_s is not None and data_age_s > 45 and not weekend:
        lines.append(f"⚠️ données vieilles de {ago(data_age_s)}")
    lines.append(SEP)
    ref = trading_ref(live, clock) or trading_ref(views, clock)
    if any(v.st is not None and v.st.objectif_actif for v in live):
        lines.append(goal_line(live, ref, clock))
    else:
        lim = f"{ref.seuil_arret:.0f}" if ref is not None and ref.seuil_arret > 0 else "le seuil d'arrêt"
        nxt = next_launch(ref)
        lines.append(f"🏁 <b>Progression vers {lim}</b>{nxt}")
    lines += home_groups(views, max_lines)
    lines.append(f"<i>Bot {esc(bot_v)} · EA {esc(ea_v or '?')}</i>")
    return "\n".join(lines)


def list_text(page_views: list[AccountView], total: int, page: int, pages: int, flt: str, sort: str) -> str:
    out = [f"👥 <b>Comptes</b> · {total}", ""]
    if page_views:
        out.append("<pre>" + "\n".join(esc(account_line(v)) for v in page_views) + "</pre>")
    else:
        out.append("<i>Aucun compte pour ce filtre.</i>")
    out.append(f"🔎 {FILTER_LABELS.get(flt, flt)} · ↕ {SORT_LABELS.get(sort, sort)}" + (f" · page {page + 1}/{pages}" if pages > 1 else ""))
    out.append("<i>Touche un compte pour sa fiche.</i>")
    return "\n".join(out)


def account_line(v: AccountView, label_w: int = 10) -> str:
    """Une ligne du bloc <pre> : icône, nom, solde, positions, barre vers le seuil d'arrêt, cycle, version obsolète."""
    name = v.inst.label[:label_w].ljust(label_w)
    if v.st is None:
        return f"{v.health.icon} {name} {'—':>9}"
    st = v.st
    pct = int(round(min(st.progress500(), 9.99) * 100))
    flag = "⬆" if v.outdated else " "
    return (f"{v.health.icon} {name} {st.solde:>9.2f} {st.positions:>2}p "
            f"{bar(st.progress500())} {pct:>3}% c{st.cycle}{flag}{state_tag(st)}")


def account_card(v: AccountView, withdrawn: float, closures: int, now: float | None = None,
                 day: float | None = None) -> str:
    now = now if now is not None else time.time()
    i, st = v.inst, v.st
    head = f"{v.health.icon} <b>{esc(i.label)}</b> · {i.login}\n<code>{esc(i.server)}</code>"
    lines = [head, ""]
    lines.append(f"État souhaité : <b>{i.desired_state}</b>" + (f" · EA : <b>{state_name(st)}</b>" if st else ""))
    if v.health.reasons:
        lines.append("⚠️ " + " ; ".join(esc(r) for r in v.health.reasons))
    if st is None:
        lines.append("Pas de statut de l'EA.")
        return "\n".join(lines)
    cur = st.devise
    lines += [
        f"💰 Solde {money(st.solde, cur)} · Equity {money(st.equity, cur)}",
        f"📊 Flottant EA {money(st.flottant_ea, cur, True)} · Jour {money(st.day_realized() if day is None else day, cur, True)}",
        f"🎯 Vers {stop_limit([st]) or 'le seuil d’arrêt'} : {bar(st.progress500(), 10)} {st.progress500() * 100:.0f}% "
        f"(solde+flottant {money(st.solde_plus_flottant_ea, cur)})",
        f"📌 {st.positions} position(s) · {st.ordres} ordre(s) · cycle {st.cycle} · "
        + ("🔁 mode continu" if st.mode_continu else "🕐 mode créneaux"),
    ]
    if st.etat == "ARRET_500":
        lines.append(f"💸 <b>À retirer : {money(st.to_retire(), cur)}</b> (laisser {st.seuil_reprise:.0f})")
    if st.objectif_actif:
        lines.append(f"🎯 Objectif {st.objectif_progression:.0f}% ({money(st.objectif_depart, cur)} → {money(st.objectif_cible, cur)})")
    elif st.mode_continu:
        lines.append("🔁 Mode continu : " + ("filtres OK, lancement à la clôture M5" if st.continu_arme
                                             else "objectif lancé dès que tous les filtres sont OK à la clôture M5"))
    elif st.prochain_creneau:
        lines.append(f"🕐 Prochain créneau : {esc(st.prochain_creneau)}")
    if st.raison_blocage:
        lines.append(f"⛔ {esc(st.raison_blocage)}")
    lines.append(f"Marge libre {money(st.marge_libre, cur)} · niveau {st.niveau_marge:.0f}%")
    lines.append(f"EA v{esc(st.version)}" + (" ⬆ <b>obsolète</b>" if v.outdated else "") +
                 f" · {esc(st.symbole)} · heartbeat il y a {ago(st.age_s(now))}")
    lines.append(f"Retiré au total : {money(withdrawn, cur)} · clôtures au seuil d'arrêt : {closures}")
    return "\n".join(lines)


def deploy_view(view: dict[str, tuple[str, str]], labels: dict[str, str], title: str = "🔄 Déploiement") -> str:
    lines = [f"<b>{title}</b>", ""]
    for iid, (icon, txt) in view.items():
        lines.append(f"{icon} {esc(labels.get(iid, iid))} — {esc(txt)}")
    return "\n".join(lines)


def paginate(items: list, page: int, size: int) -> tuple[list, int, int]:
    """(éléments de la page, page corrigée, nombre de pages)."""
    pages = max(1, (len(items) + size - 1) // size)
    page = max(0, min(page, pages - 1))
    return items[page * size:(page + 1) * size], page, pages


def fit(text: str, limit: int = 4000) -> str:
    """Bot 4.35.0 : texte trop long pour Telegram (4096, refusé en entier) → coupé à une fin de ligne, balises refermées."""
    import re
    if len(text) <= limit:
        return text
    head = text[:limit - 80]
    head = head.rsplit("\n", 1)[0] if "\n" in head else head.rsplit("<", 1)[0].rsplit("&", 1)[0]
    still: list[str] = []
    for close, tag in re.findall(r"<(/?)([a-z]+)[^>]*>", head):
        if not close:
            still.append(tag)
        elif still and still[-1] == tag:
            still.pop()
    return head + "".join(f"</{t}>" for t in reversed(still)) + f"\n… (+ {text.count(chr(10)) - head.count(chr(10))} lignes)"


def join_notices(lines: Iterable[str], limit: int = 3800) -> list[str]:
    """Regroupe des blocs de texte en messages ≤ limit caractères (Telegram : 4096)."""
    out: list[str] = []
    cur = ""
    for ln in lines:
        if len(cur) + len(ln) + 2 > limit and cur:
            out.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + ln
    if cur:
        out.append(cur)
    return out


def _dur(sec: float) -> str:
    s = int(sec)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} h {(s % 3600) // 60:02d}"


def bt_progress_text(run, cur: str, now: float | None = None) -> str:
    """Message de suivi du terminal de test (configuration du compte ; édité en place toutes les quelques secondes)."""
    from core import backtest as bt
    now = now if now is not None else time.time()
    days = max(1, round((run.d_to - run.d_from) / 86400))
    head = "⚙️ Configuration du terminal de test" if run.kind == "setup" else f"🧪 <b>Backtest #{run.rid}</b>"
    out = [head, f"📅 {bt.human_date(run.d_from)} → {bt.human_date(run.d_to)} ({bt.period_label(days)}) · {esc(bt.MODELS[run.model][1])}"]
    if run.kind != "setup":
        out.append(f"⚙️ Réglages : {esc(run.source)}")
    p = run.progress
    frac = bt.progress_frac(p, run.d_from, run.d_to)
    elapsed = now - run.started
    if p:
        sim = int(p.get("sim", 0) or 0)
        out.append(f"{bar(frac, 10)} <b>{frac * 100:.0f} %</b> · jour simulé {bt.human_date(sim)}")
        eta = ""
        if run.sim_started and frac > 0.02:
            spent = now - run.sim_started
            eta = f" · reste ≈ {_dur(spent / frac - spent)}"
        out.append(f"⏱ {_dur(elapsed)} écoulé(es){eta}")
        out.append(f"💰 Solde {money(float(p.get('solde', 0)), cur)} · equity {money(float(p.get('equity', 0)), cur)} · "
                   f"DD max {float(p.get('dd_max', 0)):.1f} %")
        out.append(f"🎯 Objectifs {p.get('objectifs', 0)} · ✅ {p.get('atteints', 0)} · ⌛ {int(p.get('annules', 0)) + int(p.get('coupes', 0))} "
                   f"ratés · 🚨 {p.get('sl', 0)} SL")
        out.append(f"🔁 Cycles : ✅ {p.get('cycles', 0)} gagné(s) · ❌ {p.get('nb_recharges', 0)} perdu(s) · "
                   f"💸 retiré {money(float(p.get('retraits', 0)), cur)}"
                   + (f" · 🔄 rechargé {money(float(p.get('recharges', 0)), cur)}" if float(p.get('recharges', 0) or 0) else ""))
        if p.get("note"):
            out.append(f"ℹ️ {esc(p.get('note'))}")
    else:
        out.append(f"⏳ {esc(run.stage)} · {_dur(elapsed)}")
        out.append("<i>Le premier test d'une période télécharge l'historique de ticks du broker : ça peut être long.</i>")
    if run.last_line:
        out.append(f"🖥 MT5 : <code>{esc(run.last_line[:150])}</code>")
    if run.log:
        out += ["", "<b>Journal</b>"] + [f"<code>{h}</code> {esc(t)}" for h, t in run.log[-6:]]
    if run.done:
        out += ["", ("✅ Terminé." if run.ok else f"❌ {esc(run.error or 'Échec.')}")]
    return "\n".join(out)


def _dur_long(sec: float) -> str:
    s = int(sec)
    if s < 86400:
        return _dur(s)
    return f"{s // 86400} j {(s % 86400) // 3600} h"


def bt_manual_result_text(rid: int, source: str, res, cur: str, duration_s: float = 0) -> str:
    """Bot 4.13.0 : résultat d'un backtest MT5 lancé depuis Telegram (cycles, gain, drawdown, objectifs, trades)."""
    from core import backtest as bt
    days = max(1, round((res.d_to - res.d_from) / 86400))
    lo, hi = res.lo or res.deposit, res.hi
    out = [f"✅ <b>Backtest #{rid} terminé</b> · {bt.period_label(days)} ({bt.human_date(res.d_from)} → {bt.human_date(res.d_to)})",
           f"⚙️ {esc(source)} · ticks réels" + (f" · durée {_dur(duration_s)}" if duration_s else ""),
           f"⬇️ Minimum {money(lo, cur)} · ⬆️ Maximum {money(hi, cur)}" if hi else f"⬇️ Minimum {money(lo, cur)}"]
    out += [esc(line) for line in bt.settings_lines(getattr(res, "params", {}) or {})]
    out.append("")
    won, lost = res.cycles_won, res.cycles_lost
    out.append(f"🔁 <b>Cycles : {won + lost} terminé(s)</b> · ✅ {won} gagné(s) · ❌ {lost} perdu(s)"
               + (f" · réussite {won / (won + lost) * 100:.0f} %" if won + lost else ""))
    durs = res.cycle_durations()
    wd = [d for d, m in zip(durs, res.marks) if m[1] == "+"]
    if wd:
        out.append(f"⏱ Cycle gagné : {_dur_long(sum(wd) / len(wd))} en moyenne · le plus rapide {_dur_long(min(wd))} · "
                   f"le plus long {_dur_long(max(wd))}")
    if hi and hi > lo:
        prog = max(0.0, min(1.0, (res.final - lo) / (hi - lo)))
        out.append(f"⏳ Cycle en cours à la fin : solde {money(res.final, cur)} ({prog * 100:.0f} % du chemin {lo:.0f} → {hi:.0f})")
    out.append(f"💸 Retiré {money(res.withdrawn, cur)}" + (f" · 🔄 rechargé {money(res.reloaded, cur)}" if res.reloaded else ""))
    pct = f" ({res.net / lo * 100:+.0f} % du minimum)" if lo else ""
    out.append(f"📈 <b>Gain net {money(res.net, cur, True)}</b>{pct}")
    out.append(f"📉 Drawdown max {res.dd_max:.1f} %" + (
        f" le {time.strftime('%d/%m/%Y %H:%M', time.gmtime(res.dd_ts))} (GMT) : equity {money(res.dd_peak, cur)} → {money(res.dd_eq, cur)}"
        if getattr(res, "dd_ts", 0) else ""))
    if res.stopouts > 0:
        out.append(f"💀 <b>Stop-out {res.stopouts} fois</b> (compte vidé puis rechargé au minimum)")
    rate = f" ({res.won / res.goals * 100:.0f} %)" if res.goals else ""
    out.append(f"🎯 Objectifs : {res.goals} lancés · ✅ {res.won}{rate} · ⌛ {res.missed} manqués "
               f"(sans série {res.cancelled}, coupés {res.cut})" + (f" · 🚨 {res.sl} SL" if res.sl else "")
               + (f" · ⏭ {res.skipped} sautés" if res.skipped else ""))
    if res.trades >= 0:
        tr = f" ({res.t_won / res.trades * 100:.0f} %)" if res.trades else ""
        pf = res.profit_factor
        out.append(f"📊 Trades : {res.trades} fermés (📈 {res.t_long} longs · 📉 {res.t_short} courts) · ✅ {res.t_won} gagnants{tr} · "
                   f"❌ {res.t_lost} perdants")
        out.append(f"   Gains {money(res.gross_win, cur)} · pertes {money(-res.gross_loss, cur)}"
                   + (f" · facteur de profit {pf:.2f}" if pf is not None else "")
                   + f" · meilleur {money(res.best, cur, True)} · pire {money(res.worst, cur, True)}")
    if res.slots and len(res.slots) > 1:
        parts = [f"{s} {w}/{n}" for s, (n, w) in sorted(res.slots.items(), key=lambda kv: kv[0].zfill(5))]
        out.append("🕐 Par créneau (✅/lancés) : " + " · ".join(parts))
    if res.note:
        out.append(f"ℹ️ {esc(res.note)}")
    text = "\n".join(out)
    return text if len(text) <= 4000 else text[:3990].rsplit("\n", 1)[0]
