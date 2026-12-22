"""Bot 4.29.0 : 📑 import des relevés du courtier (une seule fois), pour compléter l'historique du bot.

Fichier « scalpx-releve » (JSON, compressé gzip ou non), préparé à partir des relevés PDF du courtier et envoyé au bot
dans Telegram. Il contient des données personnelles : JAMAIS dans le dépôt GitHub (public).

  {"format": "scalpx-releve", "version": 1, "cent": true,
   "wallet": {"ts": …, "montant": 12.34},                       solde du wallet à la date du relevé (vrais euros)
   "poche": [[ts, montant], …],                                  dépôts (+) / retraits (−) de la poche (vrais euros)
   "comptes": {"<numéro>": {"fin": ts, "debut": solde avant le premier point,
                            "mouvements": [[ts, montant, solde après, origine], …],
                            "soldes": [[ts, solde], …]}}}         un point par changement de solde
  origine : « wallet », « compte <numéro> » (transfert direct), « correction » (solde négatif remis à zéro), « remise ».

Sur la période couverte par le relevé (du premier point à « fin »), le courtier fait foi :
- les mouvements notés par le bot sont remplacés par ceux du relevé, à l'heure exacte et avec leur origine ;
- les soldes du bot qui ne correspondent pas au relevé sont corrigés (lecture à 0, terminal arrêté…) ;
- les soldes manquants (avant le bot, terminal arrêté) sont ajoutés.
Rien n'est touché hors de cette période. Une copie de la base est faite avant. Renvoyer le même fichier ne change rien.
"""
from __future__ import annotations

import bisect
import gzip
import io
import json
import time
from pathlib import Path

FORMAT = "scalpx-releve"
KEY = "releve"                              # méta : {"ts", "fin", "premier": {iid: ts du premier point}}
MAX_BYTES = 100 * 2**20                     # taille décompressée maximale
TOL = 0.02                                  # écart de solde accepté
FENETRE = 120                               # le bot peut lire un solde jusqu'à 2 min avant / après le courtier
TROU = 300                                  # aucun point du bot à moins de 5 min : point du relevé ajouté
DOUBLON_POCHE = 3 * 3600                    # dépôt déjà saisi à la main (heure approximative, autre fuseau)
MARQUE = "📑 Relevé : "


def lire(blob: bytes) -> dict | None:
    """Contenu vérifié du fichier, None si ce n'est pas un relevé. ValueError si relevé abîmé."""
    if not blob:
        return None
    try:
        if blob[:2] == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=io.BytesIO(blob)) as g:
                blob = g.read(MAX_BYTES + 1)
        if len(blob) > MAX_BYTES or FORMAT.encode() not in blob[:300]:
            return None
        d = json.loads(blob.decode("utf-8"))
    except (OSError, EOFError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("format") != FORMAT:
        return None
    try:
        for c in d["comptes"].values():
            c["fin"], c["debut"] = int(c["fin"]), float(c["debut"])
            c["mouvements"] = sorted((int(t), float(m), float(a), str(o)) for t, m, a, o in c["mouvements"])
            c["soldes"] = [(int(t), float(b)) for t, b in c["soldes"]]
            if [t for t, _ in c["soldes"]] != sorted(t for t, _ in c["soldes"]):
                raise ValueError("soldes non triés")
        d["poche"] = [(int(t), float(m)) for t, m in d.get("poche", [])]
        if d.get("wallet"):
            d["wallet"] = {"ts": int(d["wallet"]["ts"]), "montant": float(d["wallet"]["montant"])}
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"relevé illisible : {exc}") from exc
    return d


def texte(montant: float, apres: float, origine: str) -> str:
    """Même forme que l'événement CASHFLOW de l'EA, plus l'origine."""
    return (f"{'💰 DÉPÔT' if montant > 0 else '💸 RETRAIT'} {montant:+.2f} EUR\n💼 Balance : {apres:.2f} EUR\n{MARQUE}{origine}")


def origine(text: str) -> str:
    """Origine d'un mouvement importé, « » s'il a été noté par l'EA."""
    _, sep, o = (text or "").partition(MARQUE)
    return o.split("\n")[0].strip() if sep else ""


def etat(db) -> dict:
    try:
        d = json.loads(db.meta_get(KEY) or "{}")
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


def _compte(db, iid: str, c: dict) -> dict:
    """Corrections à faire pour un compte (lecture seule)."""
    ts_o = [t for t, _ in c["soldes"]]
    bal = [b for _, b in c["soldes"]]
    t0, fin = ts_o[0], c["fin"]
    maj, vus = [], []
    for rid, ts, b, eq in db.balances_raw(iid, t0, fin):
        vus.append(ts)
        i0 = max(0, bisect.bisect_right(ts_o, ts - FENETRE) - 1)
        i1 = bisect.bisect_right(ts_o, ts + FENETRE)
        proches = bal[i0:i1]
        if min(proches) - TOL <= b <= max(proches) + TOL:
            continue
        vrai = bal[bisect.bisect_right(ts_o, ts) - 1]
        eq = max(0.0, eq + vrai - b) if eq > 0 and b > 0 else max(0.0, vrai)
        maj.append((round(vrai, 2), round(eq, 2), rid))
    ajout = []
    mv = {t for t, *_ in c["mouvements"]}
    for n, (t, b) in enumerate(c["soldes"]):
        suivant = ts_o[n + 1] if n + 1 < len(ts_o) else None
        if n and t not in mv and suivant is not None and suivant // 60 == t // 60 and suivant not in mv:
            continue                                                       # un point par minute suffit
        i = bisect.bisect_left(vus, t - TROU)
        if (n == 0 and t not in vus[:1]) or i >= len(vus) or vus[i] > t + TROU:
            ajout.append((t, round(b, 2)))
    return dict(t0=t0, fin=fin, maj=maj, ajout=ajout,
                ev=[(t, texte(m, a, o)) for t, m, a, o in c["mouvements"]])


def importer(db, d: dict, data_dir: Path | str, now: float | None = None) -> dict:
    """Complète la base. Renvoie un résumé."""
    from core import poche
    now = int(now if now is not None else time.time())
    copie = Path(data_dir) / f"scalpx.db.avant_releve_{time.strftime('%Y%m%d_%H%M%S', time.localtime(now))}"
    db.backup_to(copie)
    par_login: dict[str, str] = {}
    for inst in db.list(include_archived=True):                            # un compte actif passe devant un ancien supprimé
        k = str(inst.login)
        if k not in par_login or not inst.archived_at:
            par_login[k] = inst.id
    r = dict(comptes=0, inconnus=[], mouvements=0, remplaces=0, corriges=0, ajoutes=0, poche=0, premier=None,
             fin=None, copie=copie.name)
    premier = dict(etat(db).get("premier") or {})
    for login, c in d["comptes"].items():
        iid = par_login.get(str(login))
        if iid is None or not c["soldes"]:
            r["inconnus"].append(str(login))
            continue
        x = _compte(db, iid, c)
        r["remplaces"] += db.releve_appliquer(iid, x["t0"], x["fin"], x["maj"], x["ajout"], x["ev"])
        premier[iid] = min(int(premier.get(iid, x["t0"])), x["t0"])
        r["comptes"] += 1
        r["mouvements"] += len(x["ev"])
        r["corriges"] += len(x["maj"])
        r["ajoutes"] += len(x["ajout"])
        r["premier"] = min(x["t0"], r["premier"] or x["t0"])
        r["fin"] = max(x["fin"], r["fin"] or 0)
    deja = [(m["ts"], m["montant"]) for m in poche.lire(db)["mouvements"]]
    for ts, m in d["poche"]:
        hit = next((p for p in deja if abs(p[0] - ts) <= DOUBLON_POCHE and abs(p[1] - m) < 0.005), None)
        if hit is not None:
            deja.remove(hit)
            continue
        r["poche"] += poche.ajouter(db, [(ts, abs(m))], 1 if m > 0 else -1)
    w = d.get("wallet")
    actuel = poche.lire(db)["wallet"]
    if w and (actuel is None or actuel["ts"] <= w["ts"]):                  # une saisie plus récente est gardée
        poche.regler_wallet(db, w["montant"], w["ts"])
    if d.get("cent") is not None and poche.lire(db).get("cent") is None:
        poche.regler_cent(db, bool(d["cent"]))
    db.meta_set(KEY, json.dumps({"ts": now, "fin": r["fin"], "premier": premier}))
    return r
