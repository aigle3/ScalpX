"""📑 Import d'un relevé du courtier (Bot 4.29.0) : comptes et montants inventés."""
from __future__ import annotations

import asyncio
import gzip
import json
import time
from types import SimpleNamespace

import pytest

from core import poche, rapport_data as rd, releve
from storage.db import DEMARRE, Database, Instance

H, DAY = 3600, 86400


def _view(iid, solde):
    return SimpleNamespace(inst=SimpleNamespace(id=iid), health=SimpleNamespace(code="OK"),
                           st=SimpleNamespace(solde=solde, equity=solde, devise="EUR", seuil_reprise=200.0,
                                              seuil_arret=1000.0, symbole="XAUUSD"))


def _cas(tmp_path):
    """A (n° 1) : 50 déjà là + 100 du wallet à J-20, monte à 300, −200 vers le wallet à J-10, −60 vers B à J-6, +1 de remise.
    B (n° 2) : ouvert à J-6 avec les 60 de A. Le bot ne suit A que depuis J-8, avec une lecture à 0 et un transfert manqué."""
    now = int(time.time()) // 60 * 60
    t = lambda j, s=0: now - j * DAY + s
    d = {"format": "scalpx-releve", "version": 1, "cent": True, "wallet": {"ts": t(1), "montant": 11.0},
         "poche": [[t(20, -H), 10.0]],
         "comptes": {
             "1": {"fin": t(1), "debut": 50.0,
                   "mouvements": [[t(20), 100.0, 150.0, "wallet"], [t(10), -200.0, 100.0, "wallet"],
                                  [t(6), -60.0, 40.0, "compte 2"], [t(5), 1.0, 41.0, "remise"]],
                   "soldes": [[t(20, -1), 50.0], [t(20), 150.0], [t(15), 300.0], [t(10), 100.0], [t(6), 40.0], [t(5), 41.0]]},
             "2": {"fin": t(1), "debut": 0.0, "mouvements": [[t(6), 60.0, 60.0, "compte 1"]],
                   "soldes": [[t(6), 60.0], [t(6, 30), 65.0]]},
             "99": {"fin": t(1), "debut": 0.0, "mouvements": [], "soldes": [[t(3), 1.0]]}}}
    db = Database(tmp_path / "scalpx.db")
    db.add_instance(Instance("a", 1, "s", "Alpha", "x", t(8), "9", DEMARRE))
    db.add_instance(Instance("b", 2, "s", "Beta", "x", t(6, 600), "9", DEMARRE))
    for ts in range(t(8), now, 600):
        v = 100.0 if ts < t(6) else 40.0 if ts < t(5) else 41.0
        v = 0.0 if t(7) <= ts < t(7, 1800) else v                           # terminal déconnecté
        db.add_balance("a", v, v, 0, 1, "A", ts=ts)
        if ts >= t(6, 600):
            db.add_balance("b", 65.0, 65.0, 0, 1, "A", ts=ts)
    db.add_event("a", t(5, 900), "CASHFLOW", 1, "💰 DÉPÔT +1.00 EUR\n💼 Balance : 41.00 EUR")          # noté en retard
    return db, d, now, [_view("a", 41.0), _view("b", 65.0)]


def test_lecture(tmp_path):
    _, d, *_ = _cas(tmp_path)
    brut = json.dumps(d).encode()
    assert releve.lire(brut)["comptes"]["1"]["debut"] == 50 and releve.lire(gzip.compress(brut))["wallet"]["montant"] == 11
    for autre in (b"", b"bonjour", b"\x1f\x8babc", b'{"presets": {}}', gzip.compress(b"[]")):
        assert releve.lire(autre) is None
    with pytest.raises(ValueError):
        releve.lire(b'{"format": "scalpx-releve", "comptes": {"1": {}}}')


def test_import_et_rapport(tmp_path):
    db, d, now, views = _cas(tmp_path)
    poche.ajouter(db, [(now - 20 * DAY + H, 10.0)], 1)                      # même dépôt, saisi à la main à 2 h près
    d = releve.lire(json.dumps(d).encode())
    r = releve.importer(db, d, tmp_path, now)
    assert (r["comptes"], r["mouvements"], r["remplaces"], r["poche"]) == (2, 5, 1, 0)
    assert r["inconnus"] == ["99"] and r["corriges"] == 3 and (tmp_path / r["copie"]).is_file()
    assert min(x[2] for x in db.balances_raw("a", 0, now)) == 40            # plus de lecture à 0
    since = db.first_balance_ts()
    data = rd.collecter(db, views, since, now, preset="Martin")
    mv = {(m["compte"], m["type"]): m["montant"] for m in data["mouvements"]}
    assert mv == {("Alpha", "initial"): 0.5, ("Alpha", "depot"): 1.0, ("Alpha", "retrait"): 2.0,
                  ("Alpha", "transfert_out"): 0.6, ("Alpha", "remise"): 0.01, ("Beta", "transfert_in"): 0.6}
    p = data["poche"]
    assert p["net"] == 10 and p["wallet"] == 11 and p["autres"] == 0
    assert p["trading_suivi"] == pytest.approx(1.55) and p["remises"] == 0.01 and data["vidages"] == []
    # un nouveau rapport après d'autres mouvements : le wallet suit tout seul
    db.add_event("a", now - 60, "CASHFLOW", 1, "💸 RETRAIT -30.00 EUR\n💼 Balance : 11.00 EUR")
    assert rd.collecter(db, views, now - 2 * DAY, now)["poche"]["wallet"] == pytest.approx(11.30)


def test_reimport_sans_effet(tmp_path):
    db, d, now, _ = _cas(tmp_path)
    d = releve.lire(json.dumps(d).encode())
    releve.importer(db, d, tmp_path, now)
    avant = [tuple(x) for i in "ab" for x in db.balances_raw(i, 0, now)], len(db.events_since(0)), poche.lire(db)["mouvements"]
    r = releve.importer(db, d, tmp_path, now + 1)
    assert r["corriges"] == r["ajoutes"] == r["poche"] == 0
    assert avant == ([tuple(x) for i in "ab" for x in db.balances_raw(i, 0, now)], len(db.events_since(0)),
                     poche.lire(db)["mouvements"])


def test_reception_telegram(tmp_path):
    from bot import rapport_ui as ui
    db, d, _, _ = _cas(tmp_path)
    msgs = []

    async def send(chat, text, kb=None, son=False):
        msgs.append(text)

    def doc(blob):
        async def dl():
            return bytearray(blob)

        async def gf():
            return SimpleNamespace(download_as_bytearray=dl)
        return SimpleNamespace(file_size=len(blob), get_file=gf, file_name="ScalpX_releve.json.gz")
    cfg = SimpleNamespace(paths=SimpleNamespace(data=tmp_path), reports=SimpleNamespace(timezone="Europe/Paris"))
    router = SimpleNamespace(chat_id=1, sender=SimpleNamespace(send=send), ctx=SimpleNamespace(db=db, cfg=cfg))
    asyncio.run(ui.releve_recu(router, doc(gzip.compress(json.dumps(d).encode()))))
    assert "Historique complété" in msgs[-1] and "99" in msgs[-1]
    asyncio.run(ui.releve_recu(router, doc(b"autre chose")))
    assert "non importé" in msgs[-1] and router._releve_busy is False
