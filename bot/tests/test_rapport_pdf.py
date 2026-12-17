"""Bot 4.22.0 : 📄 rapport PDF consolidé (collecte depuis l'historique + rendu)."""
from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from core import rapport_data as rd
from storage.db import ARCHIVE, DEMARRE, Database, Instance

DAY = 86400


def _view(iid, solde, lo=200.0, hi=1000.0, code="OK"):
    return SimpleNamespace(inst=SimpleNamespace(id=iid),
                           st=SimpleNamespace(solde=solde, devise="EUR", seuil_reprise=lo, seuil_arret=hi),
                           health=SimpleNamespace(code=code))


def _db(tmp_path, now):
    """3 comptes : A (ancien, retrait), B (ancien, dépôt), C (ajouté il y a 5 jours avec 250)."""
    db = Database(tmp_path / "r.db")
    t0 = now - 30 * DAY
    db.add_instance(Instance("1_a", 1, "s", "Alpha", "x", int(t0 - 10 * DAY), "9", DEMARRE))
    db.add_instance(Instance("2_b", 2, "s", "Beta", "y", int(t0 - 10 * DAY), "9", DEMARRE))
    db.add_instance(Instance("3_c", 3, "s", "Gamma", "z", int(now - 5 * DAY), "9", DEMARRE))
    db.add_balance("1_a", 500, 500, 0, 1, "ACTIF", ts=int(t0 - 3600))
    db.add_balance("2_b", 300, 300, 0, 1, "ACTIF", ts=int(t0 - 3600))
    for h in range(0, 30 * 24):
        ts = int(t0 + h * 3600)
        a = 500 + h * 0.8                                    # +576 en 30 j…
        if ts >= now - 10 * DAY:
            a -= 700                                        # … retrait de 700 il y a 10 j
        b = 300 + h * 0.2 + (100 if ts >= now - 20 * DAY else 0)   # dépôt de 100 il y a 20 j
        db.add_balance("1_a", a, a, 0, 1, "ACTIF", ts=ts)
        db.add_balance("2_b", b, b, 0, 1, "ACTIF", ts=ts)
        if ts >= now - 5 * DAY:
            db.add_balance("3_c", 250 + (ts - (now - 5 * DAY)) / 3600 * 0.1, 0, 0, 1, "ACTIF", ts=ts)
    db.add_event("1_a", int(now - 10 * DAY), "CASHFLOW", 1, "💸 RETRAIT -700.00 EUR\n💼 Balance : 1 EUR")
    db.add_event("2_b", int(now - 20 * DAY), "CASHFLOW", 1, "💰 DÉPÔT +100.00 EUR\n💼 Balance : 1 EUR")
    db.add_event("1_a", int(now - 9 * DAY), "OBJECTIF_AUTO", 0, "")
    db.add_event("1_a", int(now - 9 * DAY), "OBJECTIF_ATTEINT", 0, "")
    db.add_event("2_b", int(now - 8 * DAY), "OBJECTIF_COUPE", 0, "")
    db.add_cycle("1_a", 1, int(t0), int(now - 10 * DAY), 1200, 700)
    return db


def test_collecte_apport_depot_retrait(tmp_path):
    now = time.time()
    db = _db(tmp_path, now)
    views = [_view("1_a", 375), _view("2_b", 544), _view("3_c", 262)]
    data = rd.collecter(db, views, int(now - 30 * DAY), int(now), "Europe/Paris", "Martin")
    by = {c["numero"]: c for c in data["comptes"]}
    assert set(by) == {"Alpha", "Beta", "Gamma"}
    assert by["Gamma"]["solde_debut"] == 0 and by["Gamma"]["date_ajout"] is not None
    assert by["Gamma"]["depots"] == pytest.approx(250, abs=1)          # capital de départ = apport, pas un gain
    assert by["Beta"]["depots"] == 100 and by["Beta"]["rechargements"] == 1
    assert by["Alpha"]["retraits"] == 700 and by["Alpha"]["cycles"] == 1
    assert by["Alpha"]["objectifs_ok"] == 1 and by["Beta"]["objectifs_rates"] == 1
    types = sorted(m["type"] for m in data["mouvements"])
    assert types == ["apport", "depot", "retrait"]
    # résultat consolidé = fin − début − entrées + sorties (l'apport n'est jamais un gain)
    from core.rapport_pdf import calculer
    k = calculer(data)
    attendu = sum(c["solde_fin"] - c["solde_debut"] - c["depots"] + c["retraits"] for c in data["comptes"])
    assert k["resultat"] == pytest.approx(attendu, abs=1)
    assert 0 < k["resultat"] < 800


def test_compte_supprime_sortie(tmp_path):
    now = time.time()
    db = _db(tmp_path, now)
    db.archive("2_b")
    db._exec("UPDATE instances SET archived_at=? WHERE id=?", (int(now - 2 * DAY), "2_b"))
    data = rd.collecter(db, [_view("1_a", 375), _view("3_c", 262)], int(now - 30 * DAY), int(now))
    beta = next(c for c in data["comptes"] if c["numero"] == "Beta")
    assert beta["statut"] == "supprimé" and beta["solde_fin"] == 0
    assert any(m["type"] == "sortie" for m in data["mouvements"])
    assert data["courbe"][-1][1] < 1500                                 # plus compté dans le capital total


def test_historique_des_reglages(tmp_path):
    db = Database(tmp_path / "h.db")
    v = [_view("a", 300), _view("b", 300)]
    assert rd.noter_reglages(db, v, "Martin", now=1000)
    assert not rd.noter_reglages(db, v, "Martin", now=2000)             # rien n'a changé
    v2 = [_view("a", 300, hi=1500), _view("b", 300, hi=1500)]
    assert rd.noter_reglages(db, v2, "Martin", now=3000)
    dt = datetime.fromtimestamp
    p = rd.params_periode(db, 1500, v2, "Martin", dt)
    assert [(x["seuil_max"]) for x in p] == [1000, 1500]                # début de période, puis le changement
    assert p[1]["date"] == dt(3000)
    assert rd.params_periode(db, 5000, v2, "Martin", dt)[0]["seuil_max"] == 1500


def test_parse_debut_et_borne():
    from bot import rapport_ui as ui
    now = datetime(2026, 12, 17, 12).timestamp()
    assert ui.parse_debut("01/11/2026", now) == int(datetime(2026, 11, 1).timestamp())
    assert ui.parse_debut("1/11", now) == int(datetime(2026, 11, 1).timestamp())
    assert ui.parse_debut("25/12", now) == int(datetime(2025, 12, 25).timestamp())   # date à venir → année d'avant
    assert ui.parse_debut("20/12/2026", now) is None
    assert ui.parse_debut("n'importe quoi", now) is None
    since, cut = ui.borner(int(now - (rd.MAX_JOURS + 200) * DAY), now)
    assert cut and since == int(now) - rd.MAX_JOURS * DAY
    assert ui.debut_du_mois(now) == int(datetime(2026, 12, 1).timestamp())


def test_pdf_genere(tmp_path):
    pytest.importorskip("reportlab")
    from core import rapport_pdf
    now = time.time()
    db = _db(tmp_path, now)
    v = [_view("1_a", 375), _view("2_b", 544, code="PARK"), _view("3_c", 262)]
    rd.noter_reglages(db, v, "Martin", now=now - 40 * DAY)
    db.meta_set(rd.HIST_KEY, db.meta_get(rd.HIST_KEY).replace("]", ',{"ts": %d, "min": 200, "max": 1500, "preset": "Martin"}]'
                                                             % int(now - 3 * DAY)))
    data = rd.collecter(db, v, int(now - 30 * DAY), int(now), "Europe/Paris", "Martin")
    assert len(data["params"]) == 2
    pdf = rapport_pdf.generer(data)
    assert pdf[:5] == b"%PDF-" and pdf.count(b"/Type /Page\n") + pdf.count(b"/Type /Page ") >= 5
    # beaucoup de comptes : pagination (tableau 30 / page, fiches 8 / page)
    data["comptes"] = data["comptes"] * 25
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"


def test_db_echantillonnage(tmp_path):
    db = Database(tmp_path / "s.db")
    for i in range(600):
        db.add_balance("x", float(i), 0, 0, 1, "A", ts=1000 + i * 60)
    rows = db.balances_sampled("x", 1000, 1000 + 600 * 60, 3600)
    assert len(rows) <= 11 and rows[-1]["balance"] == 599.0              # dernier point de chaque tranche
    assert ARCHIVE


def test_prune_detail_puis_reduit(tmp_path):
    """Bot 4.22.1 : détaillé `full_days`, puis 1 point par tranche jusqu'à `keep_days`, supprimé au-delà."""
    db = Database(tmp_path / "p.db")
    now = 10 * DAY
    for t in range(now - 6 * DAY, now, 60):
        db.add_balance("x", float(t), 0, 0, 1, "A", ts=t)
    db.prune(keep_days=5, full_days=1, step=3600, now=now)
    old = db.balances("x", 0)
    recent = [r for r in old if r["ts"] >= now - DAY]
    ancien = [r for r in old if r["ts"] < now - DAY]
    assert min(r["ts"] for r in old) >= now - 5 * DAY                     # au-delà de keep_days : supprimé
    assert len(recent) == DAY // 60                                        # dernier jour : 1 point/min intact
    assert len(ancien) == 4 * 24 and all(r["ts"] % 3600 == 3540 for r in ancien)   # dernier point de chaque heure
    n = len(old)
    db.prune(keep_days=5, full_days=1, step=3600, now=now)                 # rien de plus à faire
    assert len(db.balances("x", 0)) == n
    for t in range(now, now + DAY, 60):                                    # un jour de plus : seule la nouvelle tranche
        db.add_balance("x", float(t), 0, 0, 1, "A", ts=t)
    db.prune(keep_days=5, full_days=1, step=3600, now=now + DAY)
    rows = db.balances("x", 0)
    assert len([r for r in rows if r["ts"] >= now]) == DAY // 60
    assert len([r for r in rows if now - DAY <= r["ts"] < now]) == 24


def test_pdf_longue_periode(tmp_path):
    """1000 jours (historique réduit) : courbe, barres par semaine, mois nombreux, rendu sans erreur."""
    pytest.importorskip("reportlab")
    from core import rapport_pdf
    db = Database(tmp_path / "l.db")
    now = int(time.time())
    t0 = now - rd.MAX_JOURS * DAY
    for iid in ("1_a", "2_b"):
        db.add_instance(Instance(iid, int(iid[0]), "s", iid, "x", t0 - DAY, "9", DEMARRE))
    for i, t in enumerate(range(t0, now, 3 * 3600)):
        db.add_balance("1_a", 300 + (i % 400), 0, 0, 1, "A", ts=t)
        db.add_balance("2_b", 500 + (i % 250), 0, 0, 1, "A", ts=t)
    data = rd.collecter(db, [_view("1_a", 400), _view("2_b", 600)], t0, now)
    assert len(data["courbe"]) <= rd.POINTS + 2
    k = rapport_pdf.calculer(data)
    assert k["nb_jours"] > rapport_pdf.SEMAINES_DES and len(k["pnl_mois"]) >= 32
    assert rapport_pdf.pnl_barres(k)[2] == 5.0                              # barres hebdomadaires
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"
