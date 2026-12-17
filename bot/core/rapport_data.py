"""Bot 4.22.0 : données du 📄 rapport PDF consolidé, lues dans l'historique du bot.

- Soldes : table balances (1 point/min/compte pendant 120 j, puis 1 point/15 min jusqu'à MAX_JOURS j), échantillonnés en SQL.
- Dépôts / retraits : événements CASHFLOW de l'EA (montant signé dans le texte).
- Compte ajouté pendant la période : son premier solde est un « apport » (jamais compté comme un gain).
- Compte supprimé pendant la période : son dernier solde est une « sortie ».
- Cycles : table cycles ; objectifs : événements OBJECTIF_*.
- Réglages : historique (min, max, preset) noté par `noter_reglages` à chaque changement (meta « reglages_hist »).
"""
from __future__ import annotations

import bisect
import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime

from storage.db import KEEP_DAYS

MAX_JOURS = KEEP_DAYS               # = Database.prune : au-delà, plus de soldes
HIST_KEY = "reglages_hist"
HIST_MAX = 300
POINTS = 1500                       # points de la courbe globale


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


# ------------------------------------------------------------------ collecte
_FLOW = re.compile(r"(DÉPÔT|RETRAIT) ([+-]?\d[\d ]*(?:\.\d+)?)")


def _flow(text: str) -> float:
    """Montant signé d'un CASHFLOW (« 💰 DÉPÔT +100.00 EUR », « 💸 RETRAIT -375.00 EUR ») ; même lecture que bot/reports."""
    m = _FLOW.search(text or "")
    if not m:
        return 0.0
    try:
        return float(m.group(2).replace(" ", ""))
    except ValueError:
        return 0.0


def _statut(inst, view, archived: bool) -> str:
    if archived:
        return "supprimé"
    code = view.health.code if view is not None else ""
    return {"PARK": "garé", "PARKLOW": "sous_min", "WEEKEND": "weekend", "ARRETE": "arrêté"}.get(code, "actif")


def collecter(db, views, since: int, now: int, tz: str = "Europe/Paris", preset: str = "") -> dict:
    """Prépare `data` pour core.rapport_pdf.generer (période since → now, secondes Unix)."""
    try:
        from zoneinfo import ZoneInfo
        z = ZoneInfo(tz)
    except Exception:
        z = None

    def dt(ts: float) -> datetime:
        return datetime.fromtimestamp(ts, z).replace(tzinfo=None)

    since, now = int(since), int(now)
    step = max(300, (now - since) // POINTS)
    vmap = {v.inst.id: v for v in views}
    devise = next((v.st.devise for v in views if v.st and v.st.devise), "EUR")

    evs = db.events_between(since, now, ("CASHFLOW", "OBJECTIF_ATTEINT", "OBJECTIF_ANNULE", "OBJECTIF_COUPE", "OBJECTIF_AUTO"))
    flows: dict[str, list[tuple[int, float]]] = defaultdict(list)
    obj: dict[str, Counter] = defaultdict(Counter)
    for e in evs:
        t = e["type"]
        if t == "CASHFLOW":
            a = _flow(e["text"])
            if a:
                flows[e["iid"]].append((int(e["ts"]), a))
        elif t == "OBJECTIF_ATTEINT":
            obj[e["iid"]]["ok"] += 1
        elif t in ("OBJECTIF_ANNULE", "OBJECTIF_COUPE"):
            obj[e["iid"]]["rate"] += 1
        elif t == "OBJECTIF_AUTO":
            obj[e["iid"]]["lance"] += 1
    cycles = Counter(r["iid"] for r in db.cycles_since(since) if r["ended_ts"] <= now)

    comptes, mouvements, series = [], [], []
    for inst in db.list(include_archived=True):
        if inst.created_at > now or (inst.archived_at and inst.archived_at < since):
            continue
        rows = db.balances_sampled(inst.id, since, now, step)
        pts = [(int(r["ts"]), float(r["balance"])) for r in rows]
        start = db.balance_before(inst.id, since)
        added = inst.created_at > since or (start is None and bool(pts) and pts[0][0] > since + 3600)
        if not pts and start is None:
            continue
        archived = bool(inst.archived_at and since <= inst.archived_at <= now)
        view = vmap.get(inst.id)
        if not archived and view is not None and view.st is not None:
            pts.append((now, float(view.st.solde)))
        label = inst.label
        depots = retraits = 0.0
        recharges = 0
        if added:
            debut = 0.0
            t0, b0 = pts[0]
            depots += b0
            mouvements.append(dict(date=dt(t0), compte=label, type="apport", montant=round(b0, 2)))
            date_ajout = dt(t0)
        else:
            debut = float(start) if start is not None else pts[0][1]
            pts.insert(0, (since, debut))
            date_ajout = None
        t_first = pts[0][0]
        net: list[tuple[int, float]] = []                 # flux nets (+ entrée / − sortie), pour la performance du compte
        for ts, a in sorted(flows.get(inst.id, [])):
            if added and ts <= t_first:                   # capital déjà compté comme apport
                continue
            if a > 0:
                depots += a
                recharges += 1
                mouvements.append(dict(date=dt(ts), compte=label, type="depot", montant=round(a, 2)))
            else:
                retraits += -a
                mouvements.append(dict(date=dt(ts), compte=label, type="retrait", montant=round(-a, 2)))
            net.append((ts, a))
        fin = pts[-1][1] if pts else debut
        if archived:
            retraits += fin
            mouvements.append(dict(date=dt(inst.archived_at), compte=label, type="sortie", montant=round(fin, 2)))
            pts.append((int(inst.archived_at), 0.0))
            fin_aff = 0.0
        else:
            fin_aff = fin
        # drawdown du compte, flux retirés
        pic, dd, j, cum = None, 0.0, 0, 0.0
        for ts, b in pts[:-1] if archived else pts:
            while j < len(net) and net[j][0] <= ts:
                cum += net[j][1]
                j += 1
            perf = b - cum
            if pic is None or perf > pic:
                pic = perf
            if pic and pic > 0:
                dd = min(dd, 100 * (perf - pic) / pic)
        o = obj.get(inst.id, Counter())
        comptes.append(dict(numero=label, solde_debut=round(debut, 2), solde_fin=round(fin_aff, 2), depots=round(depots, 2),
                            retraits=round(retraits, 2), cycles=cycles.get(inst.id, 0), rechargements=recharges,
                            objectifs_ok=o["ok"], objectifs_rates=o["rate"], lances=o["lance"], dd_max=round(dd, 2),
                            statut=_statut(inst, view, archived), date_ajout=date_ajout,
                            courbe=[(dt(t), b) for t, b in pts]))
        series.append(([t for t, _ in pts], [b for _, b in pts], t_first, added))

    # points de la courbe = fins des tranches d'échantillonnage (GROUP BY ts / step) : le solde lu y est toujours le
    # dernier de la tranche, cohérent avec les dépôts / retraits datés (sinon pic +retrait / −retrait sur 2 points)
    g0 = (since // step + 1) * step - 1
    grille = [since] + [g for g in range(g0, now, step) if g > since] + [now]
    courbe = []
    for t in grille:
        tot = 0.0
        for ts, bs, t_first, added in series:
            if added and t < t_first:
                continue
            i = bisect.bisect_right(ts, t) - 1
            if i >= 0:
                tot += bs[i]
        courbe.append((dt(t), round(tot, 2)))
    return dict(debut=dt(since), fin=dt(now), devise=devise, params=params_periode(db, since, views, preset, dt),
                courbe=courbe, mouvements=mouvements, comptes=comptes,
                objectifs_lances=sum(c["lances"] for c in comptes))
