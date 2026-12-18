"""Bot 4.25.0 : 👛 ta poche — l'argent qui entre ou sort vraiment (carte, virement), et le wallet du courtier.

Les dépôts / retraits des comptes MT5 passent par le wallet du courtier : ce n'est que de l'argent qui circule.
Ce que l'utilisateur a réellement mis = dépôts « de sa poche » − retraits « vers sa banque », saisis dans Telegram
(📈 Rapports → 📄 Rapport PDF → 👛). Le solde du wallet est saisi aussi (le bot ne le voit pas).
Gardé en méta « poche » (base sauvegardée), jamais dans le dépôt GitHub.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime

KEY = "poche"
MAX = 500
_LIGNE = re.compile(r"^\s*(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?(?:\s+(\d{1,2})[:h](\d{2})(?::\d{2})?)?\s+"
                    r"\+?(\d[\d ]*(?:[.,]\d+)?)\s*(?:€|eur|EUR|usd|USD|\$)?\s*$")


def lire(db) -> dict:
    try:
        d = json.loads(db.meta_get(KEY) or "{}")
    except (ValueError, TypeError):
        d = {}
    if not isinstance(d, dict):
        d = {}
    mv = [m for m in d.get("mouvements", []) if isinstance(m, dict) and {"ts", "montant"} <= set(m)]
    w = d.get("wallet") if isinstance(d.get("wallet"), dict) and {"ts", "montant"} <= set(d.get("wallet")) else None
    return {"mouvements": sorted(mv, key=lambda m: m["ts"]), "wallet": w, "dernier": d.get("dernier"),
            "cent": d.get("cent")}                    # comptes cent : None = selon la devise (USC, EUC…), True / False


def _ecrire(db, d: dict) -> None:
    d["mouvements"] = d["mouvements"][-MAX:]
    db.meta_set(KEY, json.dumps(d, ensure_ascii=False))


def _montant(s: str) -> float:
    return float(s.replace(" ", "").replace(",", "."))


def parse_lignes(text: str, now: float, tz=None) -> list[tuple[int, float]]:
    """Une ligne par mouvement : « 29/10/2026 00:11 10 », « 12/11 10 » (année en cours, ou d'avant si à venir ;
    midi si pas d'heure). ValueError avec la ligne fautive."""
    out = []
    today = datetime.fromtimestamp(now, tz)
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        m = _LIGNE.match(raw)
        if not m:
            raise ValueError(raw.strip())
        j, mo, a, hh, mm, v = m.groups()
        an = int(a) + (2000 if a and len(a) == 2 else 0) if a else today.year
        try:
            d = datetime(an, int(mo), int(j), int(hh) if hh else 12, int(mm) if mm else 0, tzinfo=tz)
        except ValueError:
            raise ValueError(raw.strip()) from None
        if not a and d > today:
            d = d.replace(year=an - 1)
        ts = int(d.timestamp())
        if ts > now + 60:
            raise ValueError(raw.strip() + " (date à venir)")
        montant = _montant(v)
        if montant <= 0:
            raise ValueError(raw.strip())
        out.append((ts, montant))
    if not out:
        raise ValueError("aucune ligne")
    return out


def ajouter(db, lignes: list[tuple[int, float]], signe: int) -> int:
    """Ajoute des dépôts (signe +1) ou des retraits vers la banque (−1) ; ignore un doublon exact. Renvoie le nombre ajouté."""
    d = lire(db)
    deja = {(m["ts"], m["montant"]) for m in d["mouvements"]}
    new = [(ts, round(signe * v, 2)) for ts, v in lignes if (ts, round(signe * v, 2)) not in deja]
    d["mouvements"] += [{"ts": ts, "montant": v} for ts, v in new]
    d["mouvements"].sort(key=lambda m: m["ts"])
    if new:
        d["dernier"] = {"type": "mv", "cles": [[ts, v] for ts, v in new]}
        _ecrire(db, d)
    return len(new)


def regler_wallet(db, montant: float, now: float | None = None) -> None:
    d = lire(db)
    d["dernier"] = {"type": "wallet", "avant": d["wallet"]}
    d["wallet"] = {"ts": int(now if now is not None else time.time()), "montant": round(float(montant), 2)}
    _ecrire(db, d)


def annuler(db) -> str:
    """Annule la dernière saisie. Renvoie ce qui a été annulé (texte), "" si rien."""
    d = lire(db)
    last = d.get("dernier")
    if not isinstance(last, dict):
        return ""
    if last.get("type") == "wallet":
        d["wallet"] = last.get("avant")
        msg = "solde du wallet"
    else:
        cles = {tuple(c) for c in last.get("cles", [])}
        d["mouvements"] = [m for m in d["mouvements"] if (m["ts"], m["montant"]) not in cles]
        msg = f"{len(cles)} mouvement(s)"
    d["dernier"] = None
    _ecrire(db, d)
    return msg


def regler_cent(db, valeur: bool | None) -> None:
    d = lire(db)
    d["cent"] = valeur
    _ecrire(db, d)


def est_cent(d: dict, devise: str) -> bool:
    """Comptes cent (montants en centimes) : réglage, sinon devise en « …C » (USC, EUC, GBC…)."""
    if d.get("cent") is not None:
        return bool(d["cent"])
    dv = (devise or "").upper()
    return len(dv) == 3 and dv.endswith("C") and dv not in ("BTC",)


def devise_reelle(devise: str) -> str:
    """USC → USD, EUC → EUR ; sinon inchangée."""
    dv = (devise or "EUR").upper()
    return {"USC": "USD", "EUC": "EUR", "GBC": "GBP"}.get(dv, dv)


def configure(d: dict) -> bool:
    return bool(d["mouvements"]) or d["wallet"] is not None


def bilan(d: dict, now: float) -> dict:
    """Totaux depuis le début (jusqu'à now)."""
    mv = [m for m in d["mouvements"] if m["ts"] <= now]
    dep = sum(m["montant"] for m in mv if m["montant"] > 0)
    ret = -sum(m["montant"] for m in mv if m["montant"] < 0)
    return {"depots": round(dep, 2), "retraits": round(ret, 2), "net": round(dep - ret, 2),
            "wallet": d["wallet"]["montant"] if d["wallet"] else 0.0, "wallet_ts": d["wallet"]["ts"] if d["wallet"] else None,
            "nb": len(mv), "premier": mv[0]["ts"] if mv else None}
