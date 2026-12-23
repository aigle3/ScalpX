"""Bot 4.30.1 : date d'ajout d'origine gardée quand un compte est recréé (migration, échec de création, suppression)."""
from __future__ import annotations

import time

import pytest

from core import fullbackup as fb
from core import rapport_data as rd
from storage.db import ARCHIVE, DEMARRE, EN_CREATION, Database, Instance
from tests.test_rapport_pdf import _view

DAY, H = 86400, 3600
IID = "1_a"


def _inst(ts, state=EN_CREATION, alias="A"):
    return Instance(IID, 1, "a", alias, "absent", int(ts), "9", state)


def _soldes(db, lo, hi, solde):
    for t in range(int(lo), int(hi), H):
        db.add_balance(IID, solde, solde, 0, 1, "A", ts=t)


def _archive(db, ts, **kw):
    db.archive(IID, **kw)
    db._exec("UPDATE instances SET archived_at=? WHERE id=?", (int(ts), IID))
    db._exec("UPDATE absences SET left_ts=? WHERE back_ts IS NULL", (int(ts),))


@pytest.fixture
def base(tmp_path):
    """Compte suivi depuis 40 jours (un autre depuis 60 : le compte n'est pas « initial »), dernier solde il y a 2 jours."""
    now = int(time.time())
    db = Database(tmp_path / "x.db")
    db.add_instance(Instance("2_b", 2, "b", "B", "x", now - 60 * DAY, "9", DEMARRE))
    for t in range(now - 60 * DAY, now, 6 * H):
        db.add_balance("2_b", 300, 300, 0, 1, "A", ts=t)
    db.add_instance(_inst(now - 40 * DAY, DEMARRE))
    _soldes(db, now - 40 * DAY, now - 2 * DAY, 500)
    return db, now


def _rapport(db, now, jours, solde):
    data = rd.collecter(db, [_view(IID, solde), _view("2_b", 300)], now - jours * DAY, now)
    return data, next(c for c in data["comptes"] if c["numero"] == "A"), [
        (m["type"], m["montant"]) for m in data["mouvements"] if m["compte"] == "A"]


def test_migration_pas_d_apport(base, tmp_path):
    db, now = base
    assert IID in fb.archive_missing(db, tmp_path / "instances")
    db.add_instance(_inst(now - DAY))
    _soldes(db, now - DAY + H, now, 510)
    assert db.get(IID).created_at == now - 40 * DAY and db.get(IID).archived_at is None
    _, c, mv = _rapport(db, now, 30, 510)
    assert mv == [] and c["solde_debut"] == 500 and c["date_ajout"] is None and c["depots"] == 0
    assert _rapport(db, now, 50, 510)[2] == [("apport", 500)]                # rapport plus ancien que le compte : 1 seul apport


@pytest.mark.parametrize("sortie", [True, False])
def test_creation_ratee_remet_la_ligne_d_origine(base, sortie):
    db, now = base
    _archive(db, now - 2 * DAY, sortie=sortie)
    for essai in (now - 3000, now - 2000):
        db.add_instance(_inst(essai, alias=""))
        db.delete_instance(IID)
        i = db.get(IID)
        assert (i.desired_state, i.created_at, i.archived_at, i.alias) == (ARCHIVE, now - 40 * DAY, now - 2 * DAY, "A")
        assert not db.exists_active(IID) and db.absences(IID) == []
    db.add_instance(_inst(now - 1000))
    assert db.get(IID).created_at == now - 40 * DAY
    assert db.absences(IID) == ([(now - 2 * DAY, now - 1000)] if sortie else [])
    db.add_instance(Instance("9_z", 9, "z", "", "z", now, "", EN_CREATION))   # compte neuf : aucun fantôme
    db.delete_instance("9_z")
    assert db.get("9_z") is None


def test_suppression_volontaire_puis_retour(base):
    db, now = base
    db._exec("DELETE FROM balances WHERE iid=? AND ts>?", (IID, now - 20 * DAY))
    _archive(db, now - 20 * DAY)
    db.add_instance(_inst(now - 5 * DAY))
    _soldes(db, now - 5 * DAY + H, now, 200)
    data, c, mv = _rapport(db, now, 30, 200)
    assert mv == [("sortie", 500), ("apport", 200)] and c["solde_debut"] == 500 and c["solde_fin"] == 200
    assert c["solde_debut"] + c["depots"] - c["retraits"] == c["solde_fin"]     # ni gain ni perte
    assert {round(x[3], 2) for x in data["courbe"]} == {800.0} and c["dd_eur"] == 0
    j10 = min(data["courbe"], key=lambda x: abs((x[0] - data["fin"]).total_seconds() + 10 * DAY))
    assert j10[1] == 300                                                        # argent absent pendant la suppression
    _, c, mv = _rapport(db, now, 10, 200)                                     # période commencée pendant l'absence
    assert mv == [("apport", 200)] and c["solde_debut"] == 0
    assert _rapport(db, now, 3, 200)[2] == []


def test_supprime_puis_recree_sans_mouvement(base):
    db, now = base
    _archive(db, now - 2 * DAY)
    db.add_instance(_inst(now - DAY))
    _soldes(db, now - DAY + H, now, 500)
    assert _rapport(db, now, 30, 500)[2] == []


def _ancienne_version(db, ts):
    """Avant la 4.30.1 : date d'ajout remplacée, aucune absence notée."""
    db._exec("UPDATE instances SET created_at=? WHERE id=?", (int(ts), IID))


def test_reparation_des_dates_ecrasees(base):
    db, now = base
    _ancienne_version(db, now - DAY)
    assert db.reparer_dates_ajout(now) == 1
    assert db.get(IID).created_at == now - 40 * DAY and db.absences(IID) == []      # migration : suivi continu
    _ancienne_version(db, now - DAY)
    assert db.reparer_dates_ajout(now) == 0                                          # une seule fois


def test_reparation_suppression_volontaire(base):
    db, now = base
    _ancienne_version(db, now - DAY)
    db._exec("INSERT INTO actions(ts,iid,ok,text,result) VALUES(?,?,1,'COMPTE supprimé (archivé)','')", (now - 2 * DAY, IID))
    assert db.reparer_dates_ajout(now) == 1 and db.absences(IID) == [(now - 2 * DAY, now - DAY)]


def test_reparation_ligne_perdue_par_un_echec(base):
    db, now = base
    db._exec("DELETE FROM instances WHERE id=?", (IID,))                             # échec de création avant la 4.30.1
    db.add_instance(_inst(now - DAY))
    assert db.get(IID).created_at == now - 40 * DAY


def test_compte_recree_realigne_sur_le_preset(base):
    from types import SimpleNamespace
    from bot.router import Router
    db, now = base
    db.meta_set(f"preset_ok:{IID}", "1")
    r = SimpleNamespace(ctx=SimpleNamespace(db=db), NEW_ALIGN_S=Router.NEW_ALIGN_S)
    assert not Router._align_pending(r, db.get(IID))
    db.archive(IID, sortie=False)
    db.add_instance(_inst(now))
    assert Router._align_pending(r, db.get(IID))
    db.meta_set(f"preset_ok:{IID}", "1")
    assert not Router._align_pending(r, db.get(IID))
