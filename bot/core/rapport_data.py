"""Données du 📄 rapport PDF consolidé (Bot 4.22.0, revu en 4.24.0), lues dans l'historique du bot.

- Soldes ET équité : table balances (1 point/min/compte pendant 120 j, puis 1 point/15 min jusqu'à MAX_JOURS j).
- Baisses, dépôts initiaux et heures d'ouverture : calculés sur TOUS les relevés gardés (Bot 4.36.1), donc identiques
  d'un rapport à l'autre ; seules les courbes dessinées sont échantillonnées (POINTS, fins de journée, sommet et creux).
- Période : commence au premier solde connu si la date demandée est plus ancienne (pas de mois vides).
- Mouvements (événements CASHFLOW de l'EA, montant signé et solde après mouvement dans le texte), classés en :
    initial         solde d'un compte déjà présent le premier jour du suivi (placé avant le suivi)
    apport          dépôt initial d'un compte ouvert ensuite (financé depuis le wallet)
    depot           rechargement volontaire (compte non vide)
    recharge_vide   rechargement qui suit un compte vidé par une perte (après un retrait total : « depot »)
    correction      remise à zéro d'un solde négatif par le courtier (pas l'argent de l'utilisateur)
    retrait         retrait
    sortie          solde d'un compte supprimé pendant la période ; s'il est recréé ensuite, son solde au retour est un
                    « apport » (rien si le solde n'a pas bougé). Compte recréé après une restauration : suivi continu
    transfert_out / transfert_in   retrait d'un compte suivi (30 min) d'un dépôt du même montant sur un autre
- Wallet du courtier : dernier solde saisi, corrigé des mouvements faits depuis (`estimer_wallet`, Bot 4.36.0).
- Comptes vidés (stop-out, revu en 4.28.1) : solde tombé à ≤ VIDE alors qu'il dépassait VIDE_AVANT (24 h, retraits
  déduits), et qui ne remonte pas tout seul (sinon : simple coupure de connexion). Le dépôt qui le recharge peut être
  noté APRÈS le nouveau solde (terminal garé, relancé) : il est reconnu par le solde d'avant dépôt donné par l'EA.
  Un dépôt sur un compte à zéro sans chute relevée (terminal ou bot arrêté) révèle aussi un compte vidé.
  Perte = argent présent avant la chute.
- Objectifs : lancé → atteint | raté (annulé, coupé) | perdu (compte vidé pendant l'objectif) | interrompu (nouveau
  lancement sans issue : relance, arrêt, week-end…) | en cours (à la fin de la période).
- Réglages : historique (min, max, preset) noté par `noter_reglages` à chaque changement (meta « reglages_hist »).
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from storage.db import KEEP_DAYS

MAX_JOURS = KEEP_DAYS               # = Database.prune : au-delà, plus de soldes
HIST_KEY = "reglages_hist"
HIST_MAX = 300
POINTS = 1500                       # points de la courbe globale
DAY = 86400

VIDE = 10.0                         # solde ≤ 10 : compte vide (un stop-out laisse souvent quelques unités)
VIDE_AVANT = 50.0                   # … alors qu'il avait plus de 50 dans les 24 h (retraits déduits)
RETARD_DEPOT = 3600                 # dépôt noté jusqu'à 1 h après le solde qui le contient déjà
MARGE_FLUX = 900                    # retrait noté jusqu'à 15 min après le solde qui le contient déjà
RETOUR_SEUL = 5.0                   # remonte de plus de 5 sans dépôt : coupure de connexion, pas un compte vidé
CORRECTION_MAX = 10.0               # sans solde dans le texte : petit dépôt sur compte vide = correction du courtier
TRANSFERT_S = 1800                  # retrait puis dépôt sur un autre compte dans les 30 min…
TRANSFERT_TOL = 2.0                 # … du même montant (à 2 € ou 1 % près)

SIGNE = {"initial": 1, "apport": 1, "depot": 1, "recharge_vide": 1, "correction": 1, "transfert_in": 1,
         "retrait": -1, "sortie": -1, "transfert_out": -1}
ENGAGE = ("initial", "apport", "depot", "recharge_vide", "retrait", "sortie")   # argent de l'utilisateur (hors courtier, hors transferts)


# ------------------------------------------------------------------ historique des réglages
def lire_hist(db) -> list[dict]:
    try:
        h = json.loads(db.meta_get(HIST_KEY) or "[]")
        return [x for x in h if isinstance(x, dict) and {"ts", "min", "max"} <= set(x)]
    except (ValueError, TypeError):
        return []


def reference(views) -> tuple[float, float] | None:
    """Seuils (minimum, maximum) appliqués par la majorité des comptes (Statut lu de l'EA)."""
    c = Counter((round(float(v.st.seuil_reprise), 2), round(float(v.st.seuil_arret), 2))
                for v in views if v.st is not None and v.st.seuil_arret)
    return c.most_common(1)[0][0] if c else None


def noter_reglages(db, views, preset: str, now: float | None = None) -> bool:
    """Ajoute une entrée si les seuils en vigueur ou le preset ⭐ ont changé. Vrai si ajoutée."""
    ref = reference(views)
    if ref is None:
        return False
    hist = lire_hist(db)
    cur = {"ts": int(now if now is not None else time.time()), "min": ref[0], "max": ref[1], "preset": preset or ""}
    if hist and (hist[-1]["min"], hist[-1]["max"], hist[-1].get("preset", "")) == (cur["min"], cur["max"], cur["preset"]):
        return False
    hist.append(cur)
    db.meta_set(HIST_KEY, json.dumps(hist[-HIST_MAX:], ensure_ascii=False))
    return True


def params_periode(db, since: int, views, preset: str, dt) -> list[dict]:
    """Réglages en début de période (dernier connu avant, sinon le premier noté), puis chaque changement."""
    hist = lire_hist(db)
    ref = reference(views)
    if not hist:
        mn, mx = ref if ref else (0.0, 0.0)
        return [dict(date=dt(since), seuil_min=mn, seuil_max=mx, preset=preset or "")]
    avant = [h for h in hist if h["ts"] <= since]
    first = avant[-1] if avant else hist[0]
    out = [dict(date=dt(since), seuil_min=first["min"], seuil_max=first["max"], preset=first.get("preset", ""))]
    for h in hist:
        if h["ts"] > since:
            out.append(dict(date=dt(h["ts"]), seuil_min=h["min"], seuil_max=h["max"], preset=h.get("preset", "")))
    return out


# ------------------------------------------------------------------ outils
_FLOW = re.compile(r"(DÉPÔT|RETRAIT) ([+-]?\d[\d ]*(?:\.\d+)?)")
_BAL = re.compile(r"Balance : (-?\d[\d ]*(?:\.\d+)?)")


def _flow(text: str) -> float:
    """Montant signé d'un CASHFLOW (« 💰 DÉPÔT +100.00 EUR », « 💸 RETRAIT -375.00 EUR ») ; même lecture que bot/reports."""
    m = _FLOW.search(text or "")
    if not m:
        return 0.0
    try:
        return float(m.group(2).replace(" ", ""))
    except ValueError:
        return 0.0


def _solde_apres(text: str) -> float | None:
    """Solde après le mouvement (« 💼 Balance : 1234.56 EUR »), None s'il n'est pas dans le texte."""
    m = _BAL.search(text or "")
    if not m:
        return None
    try:
        return float(m.group(1).replace(" ", ""))
    except ValueError:
        return None


def baisse_max(ts, eq, perf, entrees: list[tuple[int, float]]) -> tuple[float, float, int, int]:
    """Plus forte baisse (€) depuis un sommet de la performance (équité − entrées + sorties cumulées), et la même en %
    de l'argent présent au sommet augmenté des entrées faites depuis (donc entre 0 et −100 %). Tableaux numpy de même
    longueur. Renvoie (€, %, indice du sommet, indice du creux)."""
    import numpy as np
    perf = np.round(perf, 2)
    haut = np.maximum.accumulate(perf)
    baisse = perf - haut
    creux = int(np.argmin(baisse))
    if baisse[creux] >= 0:
        return 0.0, 0.0, 0, 0
    pic = int(np.nonzero(perf[:creux + 1] >= haut[:creux + 1])[0][-1])
    base = float(eq[pic]) + sum(v for t, v in entrees if v > 0 and ts[pic] < t <= ts[creux])
    dd = float(baisse[creux])
    return round(dd, 2), round(max(-100.0, 100 * dd / base), 2) if base > 0 else -100.0, pic, creux


def _releves(db, iid: str, since: int, now: int, lus: dict, debut: int):
    """Tous les relevés d'un compte depuis `since` : tableau (ts, solde, équité). Équité absente (0 avec un solde) : solde.
    `lus` : relevés lus depuis `debut` et gardés pour la seconde passe (la base n'est lue qu'une fois), puis libérés."""
    import numpy as np
    p = lus.pop(iid, None)
    if p is None:
        p = np.array(db.balances_tous(iid, debut, now), dtype=float).reshape(-1, 3)
        if debut < since:
            lus[iid] = p
    p = p[np.searchsorted(p[:, 0], since):].copy()
    sans = (p[:, 2] == 0) if not (p[:, 2] > 0).any() else (p[:, 2] == 0) & (p[:, 1] > VIDE)
    p[sans, 2] = p[sans, 1]
    return p


def _sans_zero_initial(p, flux: list[dict]):
    """Compte ajouté : ignore un solde à 0 lu avant la première connexion (premier vrai solde dans l'heure). Gardé si un
    dépôt de l'EA explique ce premier solde : compte ouvert vide puis alimenté, peut-être depuis un autre compte."""
    plein = (p[:, 1] > 0).nonzero()[0]
    if not len(plein) or plein[0] == 0 or p[plein[0], 0] - p[0, 0] > RETARD_DEPOT:
        return p
    t, solde = p[plein[0], 0], p[plein[0], 1]
    if any(f["montant"] > 0 and f["apres"] is not None and p[0, 0] < f["ts"] <= t + RETARD_DEPOT
           and abs(_avant_depot(f)) <= 0.005 and abs(solde - f["apres"]) < abs(solde) for f in flux):
        return p
    return p[plein[0]:]


def _instant_reel(p, f: dict, pris: set[int]) -> int | None:
    """Moment où le solde relevé change vraiment du montant de `f` (il peut être noté jusqu'à 1 h avant l'événement, ou
    un peu après) : sans cela, un dépôt noté en retard passerait pour un gain puis une perte. None si introuvable."""
    import numpy as np
    a = max(1, int(np.searchsorted(p[:, 0], f["ts"] - RETARD_DEPOT)))
    b = int(np.searchsorted(p[:, 0], f["ts"] + MARGE_FLUX, side="right"))
    if b <= a:
        return None
    ecart = np.abs(p[a:b, 1] - p[a - 1:b - 1, 1] - f["montant"])
    cands = [a + int(i) for i in np.nonzero(ecart <= max(RETOUR_SEUL, 0.1 * abs(f["montant"])))[0] if a + int(i) not in pris]
    if not cands or abs(f["montant"]) <= RETOUR_SEUL:
        return None
    i = min(cands, key=lambda n: abs(p[n, 0] - f["ts"]))
    pris.add(i)
    return int(p[i, 0])


def _deja_au_depart(p, f: dict) -> bool:
    """Mouvement noté dans l'heure qui suit le premier relevé, dont le solde le contient déjà."""
    if f["apres"] is None or f["ts"] > p[0, 0] + RETARD_DEPOT:
        return False
    return abs(p[0, 1] - f["apres"]) < abs(p[0, 1] - _avant_depot(f))


def _absence(db, iid: str, depart: int, retour: int, p, mv: list[dict]):
    """Compte supprimé à `depart` puis recréé à `retour` : son argent sort, puis revient (mouvements ajoutés à `mv`), et la
    courbe passe par 0 entre les deux. Rien si le solde est le même au retour. Renvoie les points."""
    avant, revenu = db.balance_before(iid, depart + 1), db.balance_next_above(iid, retour - 1, float("-inf"))
    if avant is None or revenu is None or revenu["ts"] > p[-1, 0] or abs(revenu["balance"] - avant) <= 0.01:
        return p
    import numpy as np
    t = int(revenu["ts"])
    reste = avant > VIDE                             # l'argent est resté sur le compte : rien n'est passé par le wallet
    mv += [dict(ts=depart, type="sortie", montant=round(avant, 2), hors_wallet=reste),
           dict(ts=t, type="apport", montant=round(float(revenu["balance"]), 2), hors_wallet=reste)]
    zero = [(z, 0.0, 0.0) for z in (depart + 200,) if z < t - 200]       # hors de la marge de _hors_mouvements
    return np.concatenate([p[p[:, 0] <= depart], np.array(zero, dtype=float).reshape(-1, 3), p[p[:, 0] >= t]])


def _statut(view, archived: bool) -> str:
    if archived:
        return "supprimé"
    code = view.health.code if view is not None else ""
    return {"PARK": "garé", "PARKLOW": "sous_min", "WEEKEND": "weekend", "ARRETE": "arrêté"}.get(code, "actif")


def _avant_depot(f: dict) -> float | None:
    """Solde juste avant un mouvement, d'après le texte de l'EA (None si inconnu)."""
    return None if f["apres"] is None else f["apres"] - f["montant"]


def _vidages(db, iid: str, now: int, flux: list[dict]) -> tuple[list[dict], list[tuple[int, int]]]:
    """Épisodes « compte vidé » d'un compte depuis le début du suivi (voir l'en-tête du module), et coupures de connexion
    (solde lu à 0 puis revenu seul) : (vidages, [(début, fin)] des coupures, à retirer des courbes).
    `flux` : TOUS les mouvements du compte. Les dépôts qui rechargent un compte vidé reçoivent f["vide"] = True."""
    eps: list[tuple[int, int, float | None]] = []                          # (début, fin, solde au retour)
    fin_ep = -1
    for r in db.balances_low(iid, 0, now, VIDE):
        ts = int(r["ts"])
        if ts < fin_ep:
            continue
        nxt = db.balance_next_above(iid, ts, VIDE)
        fin_ep = int(nxt["ts"]) if nxt is not None else now + 1
        eps.append((ts, fin_ep, float(nxt["balance"]) if nxt is not None else None))
    out, coupures, libre = [], [], 0                                       # libre : fin de l'épisode précédent
    for i, (ts, fin, retour) in enumerate(eps):
        suivant = eps[i + 1][0] if i + 1 < len(eps) else now + 1
        dep = [f for f in flux if f["montant"] > 0 and (
            ts - 60 <= f["ts"] <= fin
            or (fin < f["ts"] <= min(fin + RETARD_DEPOT, suivant - 1) and (_avant_depot(f) or 0.0) <= VIDE))]
        if retour is not None and retour - sum(f["montant"] for f in dep) > RETOUR_SEUL:
            coupures.append((ts, fin))                                     # remonté seul : coupure de connexion
            continue
        perte = _perte(db, iid, ts, flux, libre)
        libre = fin
        if perte > VIDE_AVANT:                                             # sinon : compte neuf, déjà vide ou retrait total
            out.append(dict(ts=ts, perte=perte))
            for f in dep:
                f["vide"] = True
    for f in flux:                                                         # chute jamais relevée (terminal ou bot arrêté)
        av = _avant_depot(f)
        if f["montant"] <= 0 or av is None or av > VIDE or f.get("vide"):
            continue
        if any(ts - 60 <= f["ts"] <= fin + RETARD_DEPOT for ts, fin, _ in eps if (ts, fin) not in coupures):
            continue                                                       # épisode déjà jugé ci-dessus
        vu = _dernier_plein(db, iid, f["ts"], flux)
        if vu is not None and vu[1] > VIDE_AVANT:
            out.append(dict(ts=vu[0], perte=vu[1]))
            f["vide"] = True
    return sorted(out, key=lambda v: v["ts"]), coupures


def _dernier_plein(db, iid: str, ts: int, flux: list[dict]) -> tuple[int, float] | None:
    """Dernier solde connu avant le dépôt fait à `ts` sur un compte à zéro (hors points qui contiennent déjà ce dépôt),
    corrigé des mouvements faits entre les deux : (ts, montant perdu)."""
    prec = max((f["ts"] for f in flux if f["ts"] < ts), default=0)
    dep = sum(f["montant"] for f in flux if f["ts"] == ts)
    rows = [r for r in db.balances_sampled(iid, max(prec, ts - 30 * DAY), ts - 1, 60) if float(r["balance"]) > VIDE]
    while rows and int(rows[-1]["ts"]) >= ts - RETARD_DEPOT and abs(float(rows[-1]["balance"]) - dep) <= RETOUR_SEUL:
        rows.pop()                                                         # solde déjà rechargé
    if rows:
        return int(rows[-1]["ts"]), round(float(rows[-1]["balance"]), 2)
    return None


def _perte(db, iid: str, ts: int, flux: list[dict], depuis: int = 0) -> float:
    """Argent présent avant la chute : plus haut solde des 24 h précédentes (sans remonter avant `depuis`, fin du vidage
    précédent), corrigé des mouvements faits ensuite (un retrait après le sommet n'est pas perdu, un rechargement fait
    avant la chute l'est). À défaut de point sur 24 h (terminal arrêté) : dernier solde connu."""
    def deja(t, b, f):                                 # mouvement noté après un solde qui le contient déjà
        return f["apres"] is not None and t < f["ts"] <= t + RETARD_DEPOT and abs(b - f["apres"]) < abs(b - _avant_depot(f))

    def corrige(t, b):
        return b + sum(f["montant"] for f in flux if not deja(t, b, f)
                       and (t < f["ts"] < ts or (f["montant"] < 0 and ts <= f["ts"] <= ts + MARGE_FLUX)))
    pts = [(int(r["ts"]), float(r["balance"])) for r in db.balances_sampled(iid, max(ts - DAY, depuis), ts - 1, 900)]
    if not pts:
        r = db.balances_last(iid, depuis, ts)
        pts = [(int(r["ts"]), float(r["balance"]))] if r is not None else []
    # un point pris juste après un mouvement peut encore porter l'ancien solde : écarté s'il en reste d'autres
    sains = [p for p in pts if not any(0 <= p[0] - f["ts"] <= 180 for f in flux)]
    return round(max([0.0] + [corrige(t, b) for t, b in (sains or pts)]), 2)


def _classer(db, iid: str, f: dict) -> str:
    """Type d'un dépôt : correction du courtier, rechargement d'un compte vidé (marqué par _vidages) ou volontaire."""
    m, apres = f["montant"], f["apres"]
    avant = _avant_depot(f)
    if avant is None:
        avant = db.balance_before(iid, f["ts"]) or 0.0
    if (apres is not None and avant < -0.005 and apres <= VIDE) or (apres is None and avant <= VIDE and m <= CORRECTION_MAX):
        return "correction"
    return "recharge_vide" if f.get("vide") else "depot"


def _objectifs(evs: list[tuple[int, str]], vidages: list[dict]) -> Counter:
    """Issue de chaque objectif lancé (voir l'en-tête du module)."""
    o: Counter = Counter()
    pending = False
    for _, typ in sorted(evs + [(v["ts"], "VIDE") for v in vidages]):
        if typ == "OBJECTIF_AUTO":
            o["lances"] += 1
            if pending:
                o["interrompus"] += 1
            pending = True
        elif typ == "OBJECTIF_ATTEINT":
            o["ok"] += 1
            pending = False
        elif typ in ("OBJECTIF_ANNULE", "OBJECTIF_COUPE"):
            o["rates"] += 1
            pending = False
        elif typ == "VIDE" and pending:
            o["perdus"] += 1
            pending = False
    if pending:
        o["en_cours"] += 1
    return o


def _transferts(acc: list[dict]) -> None:
    """Retrait d'un compte + dépôt du même montant sur un autre compte à moins de 30 min : transfert interne."""
    sorties = [(a, m) for a in acc for m in a["mv"] if m["type"] == "retrait"]
    pris: set[int] = set()
    depots = sorted(((a, m) for a in acc for m in a["mv"] if m["type"] in ("depot", "recharge_vide")),
                    key=lambda x: x[1]["ts"])
    for a, d in depots:
        cands = [(abs(m["ts"] - d["ts"]), b, m) for b, m in sorties
                 if id(m) not in pris and b is not a and abs(m["ts"] - d["ts"]) <= TRANSFERT_S
                 and abs(m["montant"] - d["montant"]) <= max(TRANSFERT_TOL, 0.01 * m["montant"])]
        if cands:
            _, b, m = min(cands, key=lambda c: c[0])
            pris.add(id(m))
            m["type"], m["autre"] = "transfert_out", a["label"]
            d["type"], d["autre"] = "transfert_in", b["label"]


def _deja_dans_solde(db, iid: str, f: dict, ts: int | None) -> bool:
    """Mouvement noté dans l'heure qui suit `ts` alors que le solde du compte le contenait déjà à `ts` : il a donc été
    fait avant (la saisie du wallet, faite à `ts`, en tient déjà compte)."""
    if ts is None or f["apres"] is None or not ts < f["ts"] <= ts + RETARD_DEPOT:
        return False
    vu = db.balance_before(iid, ts + 1)
    return vu is not None and abs(vu - f["apres"]) < abs(vu - _avant_depot(f))


def estimer_wallet(b: dict, mouvements: list[dict], poche_mv: list[dict], now: int) -> None:
    """Complète `b` (poche.bilan) : wallet aujourd'hui = dernier solde saisi, corrigé des mouvements faits depuis.
    L'argent d'un compte ouvert ou rechargé vient toujours du wallet ; les retraits y retournent ; un dépôt de la poche
    y entre et un retrait vers la banque en sort. Sans effet : soldes initiaux, corrections du courtier.
    `mouvements` : tout l'historique suivi, en vrais euros. Le wallet ne descend pas sous 0 : `wallet_manque` dit alors
    combien il manque (dépôt de la poche non saisi, ou solde saisi trop ancien)."""
    b.update(wallet_saisi=b["wallet"], wallet_depuis=0.0, wallet_manque=0.0, wallet_estime=False)
    w_ts = b["wallet_ts"]
    if w_ts is None:
        return
    effets = [-SIGNE[m["type"]] * m["montant"] for m in mouvements
              if m["type"] not in ("initial", "correction") and not m["hors_wallet"] and m["ts_wallet"] > w_ts]
    effets += [m["montant"] for m in poche_mv if w_ts < m["ts"] <= now]
    if not effets:
        return
    est = round(b["wallet_saisi"] + sum(effets), 2)
    b.update(wallet=max(0.0, est), wallet_depuis=round(sum(effets), 2), wallet_manque=max(0.0, -est), wallet_estime=True)


def poche_du_jour(db, views, now: int, tz: str = "Europe/Paris") -> dict | None:
    """Poche et wallet estimé, comme dans le rapport PDF (écran 👛 de Telegram). None si rien n'est saisi."""
    debut = db.first_balance_between(0, int(now))
    return collecter(db, views, debut if debut is not None else int(now), int(now), tz)["poche"]


def _ouvert_vide(a: dict) -> None:
    """Compte ajouté avec un solde à 0 puis alimenté dans l'heure, sans transfert interne : c'est son dépôt initial."""
    if not a["added"] or a["mv"][0]["montant"] != 0:
        return
    ouverture = a["mv"][0]
    dep = min((m for m in a["mv"][1:] if SIGNE[m["type"]] > 0), key=lambda m: m["ts"], default=None)
    if dep is not None and dep["type"] == "depot" and dep["ts"] <= a["t_first"] + 2 * RETARD_DEPOT:
        dep["type"] = ouverture["type"]
        a["mv"].remove(ouverture)


def _hors_mouvements(p, ts_mv: list[int], marge: int = 180):
    """Retire les points pris à moins de 3 min d'un mouvement (sauf le premier et le dernier) : l'événement et le
    solde qui le reflète ne sont pas lus au même instant ; un point entre les deux ferait un faux pic de performance."""
    if len(p) < 3 or not ts_mv:
        return p
    import numpy as np
    garde = np.ones(len(p), dtype=bool)
    for t in ts_mv:
        garde[np.searchsorted(p[:, 0], t - marge):np.searchsorted(p[:, 0], t + marge, side="right")] = False
    garde[0] = garde[-1] = True
    return p[garde]


# ------------------------------------------------------------------ collecte
def collecter(db, views, since: int, now: int, tz: str = "Europe/Paris", preset: str = "", avec_poche: bool = True, lus: dict | None = None) -> dict:
    """Prépare `data` pour core.rapport_pdf.generer (période since → now, secondes Unix). `lus` : voir _releves."""
    import numpy as np
    try:
        from zoneinfo import ZoneInfo
        z = ZoneInfo(tz)
    except Exception:
        z = None

    def dt(ts: float) -> datetime:
        return datetime.fromtimestamp(ts, z).replace(tzinfo=None)

    from core import poche                            # 👛 argent de la poche de l'utilisateur et wallet du courtier
    pd = poche.lire(db)
    w_ts = pd["wallet"]["ts"] if pd["wallet"] else None

    since, now = int(since), int(now)
    demande = since
    debut_suivi = db.first_balance_between(0, now)          # premier jour du suivi : soldes déjà présents « initial »
    first = db.first_balance_between(since, now)
    if first is not None and first > since + DAY:                         # activité plus récente que la date demandée
        since = int(datetime.fromtimestamp(first, z).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    tout_lire = avec_poche and poche.configure(pd) and debut_suivi is not None        # rapprochement du wallet
    lus = {} if lus is None else lus
    lus_depuis = min(since, debut_suivi) if tout_lire else since
    step = max(300, (now - since) // POINTS)
    vmap = {v.inst.id: v for v in views}
    devise = next((v.st.devise for v in views if v.st and v.st.devise), "EUR")
    symboles = Counter(v.st.symbole for v in views if v.st is not None and getattr(v.st, "symbole", ""))

    evs = db.events_between(0, now, ("CASHFLOW",))                          # tous : comptes vidés suivis depuis le début
    evs += db.events_between(since, now, ("OBJECTIF_ATTEINT", "OBJECTIF_ANNULE", "OBJECTIF_COUPE", "OBJECTIF_AUTO"))
    flux: dict[str, list[dict]] = defaultdict(list)
    obj_evs: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for e in evs:
        if e["type"] == "CASHFLOW":
            a = _flow(e["text"])
            if a:
                flux[e["iid"]].append(dict(ts=int(e["ts"]), montant=a, apres=_solde_apres(e["text"])))
        else:
            obj_evs[e["iid"]].append((int(e["ts"]), e["type"]))

    acc: list[dict] = []                                                  # données de travail, un dict par compte
    for inst in db.list(include_archived=True):
        if inst.created_at > now or (inst.archived_at and inst.archived_at < since):
            continue
        pts = _releves(db, inst.id, since, now, lus, lus_depuis)
        start = db.balance_before(inst.id, since)
        if not len(pts) and start is None:
            continue
        absences = [(g, r) for g, r in db.absences(inst.id) if since < r <= now]
        for g, r in absences:                                              # supprimé au début de la période, revenu ensuite
            if g < since:
                pts, start = pts[pts[:, 0] >= r], None
        added = inst.created_at > since or (start is None and any(g < since for g, _ in absences)) or (start is None and len(pts) > 0 and pts[0, 0] > since + 3600)
        if added and len(pts):
            pts = _sans_zero_initial(pts, flux.get(inst.id, []))
        archived = bool(inst.archived_at and since <= inst.archived_at <= now)
        view = vmap.get(inst.id)
        if not archived and view is not None and view.st is not None:
            eq = float(getattr(view.st, "equity", 0) or 0) or float(view.st.solde)
            pts = np.vstack([pts, (now, float(view.st.solde), eq)])
        if not len(pts) and start is not None:                             # aucun point dans la période
            pts = np.array([(now, float(start), float(start))])
        if not len(pts):
            continue
        a = dict(inst=inst, label=inst.label, view=view, added=added, archived=archived, mv=[])
        if added:
            t0, b0 = int(pts[0, 0]), float(pts[0, 1])
            a.update(debut=0.0, t_first=t0, date_ajout=dt(t0))
            initial = debut_suivi is not None and t0 < debut_suivi + DAY
            # compte déjà ajouté au bot quand le wallet a été saisi, premier solde lu ensuite : argent déjà sorti du wallet
            a["mv"].append(dict(ts=t0, type="initial" if initial else "apport", montant=round(b0, 2),
                                ts_wallet=min(t0, int(inst.created_at))))
        else:
            debut = float(start) if start is not None else float(pts[0, 1])
            pts = np.vstack([(since, debut, debut), pts])
            a.update(debut=debut, t_first=since, date_ajout=None)
        for g, r in absences:                                              # supprimé puis recréé pendant la période
            if g >= since and g > a["t_first"]:
                pts = _absence(db, inst.id, g, r, pts, a["mv"])
        tous = sorted(flux.get(inst.id, []), key=lambda f: f["ts"])
        vid, coupures = _vidages(db, inst.id, now, tous)
        a["vidages"] = [v for v in vid if v["ts"] >= since]
        fl = [f for f in tous if f["ts"] >= since and not (added and f["ts"] <= a["t_first"])]
        if coupures:                                                       # solde lu à 0 pendant une coupure : ignoré
            garde = np.ones(len(pts), dtype=bool)
            for c0, c1 in coupures:
                garde &= ~((pts[:, 0] >= c0) & (pts[:, 0] < c1))
            pts = pts[garde] if garde.any() else pts
        pris: set[int] = set()
        for f in fl:
            reel = _instant_reel(pts, f, pris)
            if reel is None and _deja_au_depart(pts, f):
                continue
            typ = "retrait" if f["montant"] < 0 else _classer(db, inst.id, f)
            a["mv"].append(dict(ts=f["ts"], type=typ, montant=round(abs(f["montant"]), 2),
                                reel=reel, ts_wallet=w_ts if _deja_dans_solde(db, inst.id, f, w_ts) else f["ts"]))
        for c in (m for m in a["mv"] if m["type"] == "correction"):         # correction sans épisode vu : compte vidé
            if not any(v["ts"] - 3600 <= c["ts"] <= v["ts"] + 2 * DAY for v in a["vidages"]):
                a["vidages"].append(dict(ts=c["ts"], perte=_perte(db, inst.id, c["ts"], tous)))
        a["vidages"].sort(key=lambda v: v["ts"])
        if archived:
            a["mv"].append(dict(ts=int(inst.archived_at), type="sortie", montant=round(float(pts[-1, 1]), 2)))
            pts = np.vstack([pts, (int(inst.archived_at), 0.0, 0.0)])
        a["pts"] = pts
        acc.append(a)
    _transferts(acc)
    for a in acc:
        _ouvert_vide(a)

    cyc_rows: dict[str, list[int]] = defaultdict(list)
    for r in db.cycles_since(since):
        if r["ended_ts"] <= now:
            cyc_rows[r["iid"]].append(int(r["ended_ts"]))

    comptes, series, vidages, mouvements = [], [], [], []
    for a in acc:
        inst = a["inst"]
        mv = sorted(a["mv"], key=lambda m: m["ts"])
        pts = _hors_mouvements(a.pop("pts"), [m["ts"] for m in mv if m.get("reel") is None])
        mouvements += [dict(date=dt(m["ts"]), compte=a["label"], type=m["type"], montant=m["montant"],
                            autre=m.get("autre", ""), ts_wallet=m.get("ts_wallet", m["ts"]),
                            hors_wallet=m.get("hors_wallet", False)) for m in mv]
        cyc = list(cyc_rows.get(inst.id, []))                              # un transfert ne termine pas un cycle
        for m in mv:
            if m["type"] == "transfert_out":
                hit = [t for t in cyc if m["ts"] - 300 <= t <= m["ts"] + 3600]
                if hit:
                    cyc.remove(hit[0])
        o = _objectifs(obj_evs.get(inst.id, []), a["vidages"])
        signes = sorted((m["ts"] if m.get("reel") is None else m["reel"], SIGNE[m["type"]] * m["montant"]) for m in mv)
        # performance du compte à l'heure EXACTE de chaque relevé (solde − entrées + sorties déjà faites) : sommée
        # telle quelle, la performance globale n'a pas de faux pic quand un mouvement tombe entre deux points
        ts = pts[:, 0]
        cumul = np.concatenate([[0.0], np.cumsum([v for _, v in signes])])
        cum = cumul[np.searchsorted([t for t, _ in signes], ts, side="right")] if signes else np.zeros(len(ts))
        pb, pe = pts[:, 1] - cum, pts[:, 2] - cum
        n_vif = len(pts) - 1 if a["archived"] and len(pts) > 1 else len(pts)
        dd_e, dd_p, i_pic, i_creux = baisse_max(ts[:n_vif], pts[:n_vif, 2], pe[:n_vif], signes)
        dessin = np.unique(np.concatenate([np.searchsorted(ts, np.arange(since, now, step), side="right") - 1,
                                           [0, i_pic, i_creux, len(pts) - 1]]))
        dessin = dessin[dessin >= 0]
        vidages += [dict(date=dt(v["ts"]), compte=a["label"], perte=v["perte"]) for v in a["vidages"]]
        entrees = sum(m["montant"] for m in mv if SIGNE[m["type"]] > 0)
        sorties = sum(m["montant"] for m in mv if SIGNE[m["type"]] < 0)
        comptes.append(dict(
            numero=a["label"], solde_debut=round(a["debut"], 2), solde_fin=round(float(pts[-1, 1]), 2),
            equite_fin=round(float(pts[-1, 2]), 2), depots=round(entrees, 2), retraits=round(sorties, 2),
            cycles=len(cyc), rechargements=sum(1 for m in mv if m["type"] in ("depot", "recharge_vide")),
            objectifs_ok=o["ok"], objectifs_rates=o["rates"], objectifs_perdus=o["perdus"],
            objectifs_interrompus=o["interrompus"], objectifs_en_cours=o["en_cours"], lances=o["lances"],
            dd_eur=dd_e, dd_max=dd_p, vidages=len(a["vidages"]),
            statut=_statut(a["view"], a["archived"]), date_ajout=a["date_ajout"],
            courbe=[(dt(pts[i, 0]), float(pts[i, 1])) for i in dessin]))
        series.append((ts, pts[:, 1], pts[:, 2], pb, pe))

    def total(instants, *colonnes):
        """Somme des comptes à chaque instant (dernier relevé connu de chacun ; rien avant son premier)."""
        out = [np.zeros(len(instants)) for _ in colonnes]
        for s in series:
            i = np.searchsorted(s[0], instants, side="right") - 1
            for o, col in zip(out, colonnes):
                o += np.where(i >= 0, s[col][i], 0.0)
        return [np.round(o, 2) for o in out]

    # courbe globale : pas régulier, fins de journée (résultat par jour exact), sommet et creux de la plus forte baisse
    # cherchés sur tous les relevés de tous les comptes : rapport_pdf.calculer la retrouve donc exactement
    grille = {since, now, *range(since, now, step)}
    jour = datetime.fromtimestamp(since, z).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    while (minuit := int((jour := jour + timedelta(days=1)).replace(tzinfo=z).timestamp())) <= now:
        grille |= {minuit - 1, minuit}
    if series:
        tous_ts = np.array([since], dtype=float)
        for s in series:
            tous_ts = np.union1d(tous_ts, s[0])
        eq_tot, perf_tot = total(tous_ts, 2, 4)
        _, _, i_pic, i_creux = baisse_max(tous_ts, eq_tot, perf_tot, [])
        grille |= {int(tous_ts[i_pic]), int(tous_ts[i_creux])}
    grille = sorted(g for g in grille if since <= g <= now)
    courbe = [(dt(t), *(float(v) for v in x))         # (date, solde, équité, performance solde, performance équité)
              for t, *x in zip(grille, *total(np.array(grille, dtype=float), 1, 2, 3, 4))]
    series.clear()                                    # mémoire rendue avant la seconde passe
    data = dict(debut=dt(since), fin=dt(now), debut_demande=dt(demande) if since != demande else None,
                devise=devise, params=params_periode(db, since, views, preset, dt),
                courbe=courbe, mouvements=sorted(mouvements, key=lambda m: m["date"]), comptes=comptes,
                vidages=sorted(vidages, key=lambda v: v["date"]), symboles=dict(symboles),
                objectifs_lances=sum(c["lances"] for c in comptes), poche=None, cent=False)

    if poche.est_cent(pd, devise):                    # comptes cent : tous les montants MT5 en vrais euros (÷ 100)
        echelle(data, 0.01)
        data["cent"] = True
        data["devise"] = poche.devise_reelle(devise)
    if avec_poche and poche.configure(pd):
        b = poche.bilan(pd, now)
        b["wallet_date"] = dt(b["wallet_ts"]) if b["wallet_ts"] else None
        b["periode"] = round(sum(m["montant"] for m in pd["mouvements"] if since <= m["ts"] <= now), 2)
        # rapprochement du wallet : sur TOUT l'historique suivi (pas seulement la période du rapport)
        tout = data
        if debut_suivi is not None and since > debut_suivi + DAY:
            tout = collecter(db, views, debut_suivi, now, tz, preset, avec_poche=False, lus=lus)
        estimer_wallet(b, tout["mouvements"], pd["mouvements"], now)
        som = Counter()
        for m in tout["mouvements"]:
            som[m["type"]] += m["montant"]
        # O : retraits des comptes vers le wallet · E : dépôts du wallet vers les comptes (rechargements, comptes
        # ouverts ensuite) · K : corrections du courtier · S0 : soldes déjà présents au début du suivi
        # P0 : ta poche avant le début du suivi (supposée placée sur les comptes de départ)
        O = som["retrait"] + som["sortie"] + som["transfert_out"]
        E = som["depot"] + som["recharge_vide"] + som["transfert_in"] + som["apport"]
        K = som["correction"]
        S0 = tout["courbe"][0][1] + som["initial"]
        C = tout["courbe"][-1][1]
        P0 = 0.0
        if debut_suivi is not None:
            P0 = sum(m["montant"] for m in pd["mouvements"] if m["ts"] < debut_suivi + DAY)
        b.update(retraits_comptes=round(O, 2), depots_comptes=round(E, 2), corrections=round(K, 2),
                 soldes_debut_suivi=round(S0, 2), poche_avant_suivi=round(P0, 2),
                 debut_suivi=dt(debut_suivi) if debut_suivi is not None else None,
                 trading_suivi=round(C - S0 - E - K + O, 2),                  # résultat de tout l'historique suivi
                 avant_suivi=round(S0 - P0, 2))                               # gain fait avant le suivi (estimé)
        # autres entrées / sorties du wallet : ce qui manque pour que le wallet saisi tombe juste
        b["autres"] = round(b["wallet"] - (b["net"] - P0 + O - E), 2) if b["wallet_ts"] else None
        data["poche"] = b
    return data


def echelle(data: dict, f: float) -> None:
    """Comptes cent : multiplie par f tous les montants venant des comptes MT5 (pas ceux de la poche)."""
    data["courbe"] = [(x[0], *[round(v * f, 4) for v in x[1:]]) for x in data["courbe"]]
    for m in data["mouvements"]:
        m["montant"] = round(m["montant"] * f, 4)
    for v in data["vidages"]:
        v["perte"] = round(v["perte"] * f, 4)
    for p in data["params"]:
        p["seuil_min"], p["seuil_max"] = p["seuil_min"] * f, p["seuil_max"] * f
    for c in data["comptes"]:
        for key in ("solde_debut", "solde_fin", "equite_fin", "depots", "retraits", "dd_eur"):
            c[key] = round(c[key] * f, 4)
        c["courbe"] = [(t, v * f) for t, v in c["courbe"]]
