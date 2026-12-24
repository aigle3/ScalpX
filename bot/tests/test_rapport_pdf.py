"""📄 Rapport PDF consolidé (Bot 4.22.0 → 4.24.0) : collecte depuis l'historique, indicateurs, rendu."""
from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from core import rapport_data as rd
from storage.db import DEMARRE, Database, Instance

DAY = 86400
H = 3600


def _view(iid, solde, lo=200.0, hi=1000.0, code="OK", equity=None):
    return SimpleNamespace(inst=SimpleNamespace(id=iid),
                           st=SimpleNamespace(solde=solde, equity=solde if equity is None else equity, devise="EUR",
                                              seuil_reprise=lo, seuil_arret=hi, symbole="XAUUSD"),
                           health=SimpleNamespace(code=code))


def _cash(db, iid, ts, montant, apres):
    kind = "💰 DÉPÔT" if montant > 0 else "💸 RETRAIT"
    db.add_event(iid, int(ts), "CASHFLOW", 1, f"{kind} {montant:+.2f} EUR\n💼 Balance : {apres:.2f} EUR")


def _scenario(tmp_path, now):
    """6 comptes sur 30 jours :
    Alpha : retrait de 700 (cycle) à J-10, puis transfert de 234 vers Beta à J-2 (pas un cycle)
    Beta  : rechargement volontaire de 100 à J-20, reçoit le transfert
    Gamma : ajouté à J-5 avec 250
    Delta : vidé à J-3 (solde −6,06 → correction du courtier +6,06), rechargé 350 ; objectif en cours perdu
    Echo  : vidé à J-3 (solde 0,40), rechargé 350
    Fox   : solde à 0 pendant 10 min à J-4 puis revenu seul (coupure de connexion, pas un compte vidé)"""
    db = Database(tmp_path / "r.db")
    t0 = now - 30 * DAY
    for i, (iid, name) in enumerate((("1_a", "Alpha"), ("2_b", "Beta"), ("4_d", "Delta"), ("5_e", "Echo"), ("6_f", "Fox"))):
        db.add_instance(Instance(iid, i + 1, "s", name, "x", int(t0 - 10 * DAY), "9", DEMARRE))
    db.add_instance(Instance("3_c", 3, "s", "Gamma", "z", int(now - 5 * DAY), "9", DEMARRE))
    crash = now - 3 * DAY
    for iid, b in (("1_a", 500), ("2_b", 300), ("4_d", 400), ("5_e", 600), ("6_f", 500)):
        db.add_balance(iid, b, b, 0, 1, "ACTIF", ts=int(t0 - H))
    for h in range(30 * 24):
        ts = int(t0 + h * H)
        a = 500 + h * 0.8 - (700 if ts >= now - 10 * DAY else 0) - (234 if ts >= now - 2 * DAY else 0)
        b = 300 + h * 0.2 + (100 if ts >= now - 20 * DAY else 0) + (234 if ts >= now - 2 * DAY + 300 else 0)
        d = 400 + h * 0.1 if ts < crash else (-6.06 if ts < crash + H else (0.0 if ts < crash + 2 * H else 350.0))
        e = 600 + h * 0.1 if ts < crash else (0.40 if ts < crash + 3 * H else 350.0)
        f = 500.0
        eq_a = a - 50 if ts >= now - 6 * H else a                        # positions ouvertes : latent −50
        for iid, v, eq in (("1_a", a, eq_a), ("2_b", b, b), ("4_d", d, d), ("5_e", e, e), ("6_f", f, f)):
            db.add_balance(iid, v, eq, 0, 1, "ACTIF", ts=ts)
        if ts >= now - 5 * DAY:
            g = 250 + (ts - (now - 5 * DAY)) / H * 0.1
            db.add_balance("3_c", g, g, 0, 1, "ACTIF", ts=ts)
    for m in range(0, 600, 60):                                            # Fox : coupure, solde 0 sans dépôt
        db.add_balance("6_f", 0.0, 0.0, 0, 1, "ACTIF", ts=int(now - 4 * DAY + m))
    _cash(db, "1_a", now - 10 * DAY, -700, 300)
    _cash(db, "2_b", now - 20 * DAY, 100, 400)
    _cash(db, "4_d", crash + H, 6.06, 0.0)                                  # remise à zéro du solde négatif
    _cash(db, "4_d", crash + 2 * H, 350, 350)
    _cash(db, "5_e", crash + 3 * H, 349.60, 350)
    _cash(db, "1_a", now - 2 * DAY, -234, 400)                             # transfert Alpha → Beta
    _cash(db, "2_b", now - 2 * DAY + 300, 234, 800)
    db.add_cycle("1_a", 1, int(t0), int(now - 10 * DAY + 60), 1000, 700)
    db.add_cycle("1_a", 2, int(t0), int(now - 2 * DAY + 60), 634, 234)    # retrait du transfert : pas un cycle
    for iid, ts, typ in (("1_a", now - 9 * DAY, "OBJECTIF_AUTO"), ("1_a", now - 9 * DAY + 60, "OBJECTIF_ATTEINT"),
                         ("2_b", now - 8 * DAY, "OBJECTIF_AUTO"), ("2_b", now - 8 * DAY + 60, "OBJECTIF_COUPE"),
                         ("4_d", crash - H, "OBJECTIF_AUTO"),                       # perdu : compte vidé pendant
                         ("5_e", now - 7 * DAY, "OBJECTIF_AUTO"), ("5_e", now - 6 * DAY, "OBJECTIF_AUTO"),  # 1 interrompu
                         ("5_e", now - 6 * DAY + 60, "OBJECTIF_ATTEINT"), ("6_f", now - H, "OBJECTIF_AUTO")):   # en cours
        db.add_event(iid, int(ts), typ, 0, "")
    views = [_view("1_a", a, equity=a - 50), _view("2_b", b), _view("3_c", 262), _view("4_d", 350), _view("5_e", 350),
             _view("6_f", 500)]
    return db, views


def _data(tmp_path, since_days=30):
    now = time.time()
    db, views = _scenario(tmp_path, now)
    return db, rd.collecter(db, views, int(now - since_days * DAY), int(now), "Europe/Paris", "Martin")


def test_mouvements_classes(tmp_path):
    _, data = _data(tmp_path)
    types = sorted(m["type"] for m in data["mouvements"])
    assert types == ["apport", "correction", "depot", "recharge_vide", "recharge_vide", "retrait",
                     "transfert_in", "transfert_out"]                    # Gamma, ouvert à J-5 : dépôt initial
    tr = next(m for m in data["mouvements"] if m["type"] == "transfert_out")
    assert tr["compte"] == "Alpha" and tr["autre"] == "Beta" and tr["montant"] == 234
    by = {c["numero"]: c for c in data["comptes"]}
    assert by["Gamma"]["solde_debut"] == 0 and by["Gamma"]["date_ajout"] is not None
    assert by["Gamma"]["depots"] == pytest.approx(250, abs=1)              # capital de départ = apport, pas un gain
    assert by["Alpha"]["cycles"] == 1                                       # le transfert ne termine pas un cycle


def test_comptes_vides_et_objectifs(tmp_path):
    _, data = _data(tmp_path)
    assert sorted(v["compte"] for v in data["vidages"]) == ["Delta", "Echo"]   # Fox : coupure, pas un compte vidé
    assert all(v["perte"] > 300 for v in data["vidages"])
    by = {c["numero"]: c for c in data["comptes"]}
    assert by["Delta"]["objectifs_perdus"] == 1 and by["Delta"]["vidages"] == 1
    assert by["Echo"]["objectifs_interrompus"] == 1 and by["Echo"]["objectifs_ok"] == 1
    assert by["Fox"]["objectifs_en_cours"] == 1 and by["Fox"]["vidages"] == 0
    assert min(v for _, v in by["Fox"]["courbe"]) > 1                       # la coupure n'apparaît pas dans les courbes
    assert by["Beta"]["objectifs_rates"] == 1


def test_indicateurs(tmp_path):
    from core.rapport_pdf import calculer
    _, data = _data(tmp_path)
    k = calculer(data)
    attendu = sum(c["solde_fin"] - c["solde_debut"] - c["depots"] + c["retraits"] for c in data["comptes"])
    assert k["resultat"] == pytest.approx(attendu, abs=1)
    # passage : début + entrées − sorties + résultat = fin
    assert k["cap_debut"] + k["entrees"] - k["sorties"] + k["resultat"] == pytest.approx(k["cap_fin"], abs=0.01)
    assert -100 <= k["dd_pct"] < 0 and k["dd_eur"] < -300                    # en €, et en % borné
    assert k["latent"] == pytest.approx(-50, abs=1)
    # argent net engagé : début + apports + rechargements − retraits (transferts et corrections exclus)
    s = k["som"]
    net = k["cap_debut"] + s["apport"] + s["depot"] + s["recharge_vide"] - s["retrait"]
    assert k["net_fin"] == pytest.approx(net, abs=0.01) and k["net_max"] >= k["net_fin"]
    assert k["rendement"] == pytest.approx(100 * k["resultat"] / k["net_max"])
    assert k["vid_nb"] == 2 and k["vid_jour"][1] == 2                     # 2 comptes vidés le même jour
    assert k["obj_perdus"] == 1 and k["obj_taux"] == pytest.approx(100 * 2 / 4)
    assert k["pire_pct"] is not None and k["pire_pct"] < 0


def test_libelles_baisse_et_argent_engage(tmp_path):
    """4.29.2 : dates de la plus forte baisse, pas de DD dans la ligne TOTAL (ce n'est pas la somme des comptes)."""
    from core import rapport_pdf as rp
    _, data = _data(tmp_path)
    k = rp.calculer(data)
    assert k["dd_du"] < k["dd_au"] and rp.dd_dates(k).startswith(("du ", "le "))
    assert rp.ligne_total(k, data)[0][-1] == "—"
    assert not rp.depuis_debut(k)                                           # la période commence avec du capital déjà là
    assert rp.depuis_debut(dict(cap_debut=1.0, net_max=30.0))
    assert rp.dd_dates(dict(dd_du=None)) == "aucune baisse"
    j = datetime(2026, 12, 1, 10)
    assert rp.dd_dates(dict(dd_du=j, dd_au=j)) == "le 01/12"


def test_drawdown_borne():
    """Rechargements après pertes : la baisse dépasse le capital au sommet, le % reste ≥ −100."""
    e, p, _, creux = rd.baisse_max(np.array([0, 1, 2, 3]), np.array([100.0, 0, 100, 0]),       # rechargé de 100
                                   np.array([100.0, 0, 0, -100]), [(2, 100.0)])                # puis reperdu
    assert e == -200 and p == -100 and creux == 3
    v = np.array([1000.0, 900.0, 1100.0])
    e, p, pic, creux = rd.baisse_max(np.array([0, 1, 2]), v, v, [])
    assert e == -100 and p == -10 and (pic, creux) == (0, 1)


def test_periode_commence_a_l_activite(tmp_path):
    _, data = _data(tmp_path, since_days=200)
    assert data["debut_demande"] is not None
    assert (data["fin"] - data["debut"]).days <= 32                          # pas 200 jours de vide
    from core.rapport_pdf import calculer
    assert len(calculer(data)["pnl_mois"]) <= 2                              # aucun mois vide


def test_historique_des_reglages(tmp_path):
    db = Database(tmp_path / "h.db")
    v = [_view("a", 300), _view("b", 300)]
    assert rd.noter_reglages(db, v, "Martin", now=1000)
    assert not rd.noter_reglages(db, v, "Martin", now=2000)
    v2 = [_view("a", 300, hi=1500), _view("b", 300, hi=1500)]
    assert rd.noter_reglages(db, v2, "Martin", now=3000)
    dt = datetime.fromtimestamp
    p = rd.params_periode(db, 1500, v2, "Martin", dt)
    assert [x["seuil_max"] for x in p] == [1000, 1500] and p[1]["date"] == dt(3000)
    assert rd.params_periode(db, 5000, v2, "Martin", dt)[0]["seuil_max"] == 1500


def test_parse_debut_et_borne():
    from bot import rapport_ui as ui
    now = datetime(2026, 12, 17, 12).timestamp()
    assert ui.parse_debut("01/11/2026", now) == int(datetime(2026, 11, 1).timestamp())
    assert ui.parse_debut("1/11", now) == int(datetime(2026, 11, 1).timestamp())
    assert ui.parse_debut("25/12", now) == int(datetime(2025, 12, 25).timestamp())
    assert ui.parse_debut("20/12/2026", now) is None
    assert ui.parse_debut("n'importe quoi", now) is None
    since, cut = ui.borner(int(now - (rd.MAX_JOURS + 200) * DAY), now)
    assert cut and since == int(now) - rd.MAX_JOURS * DAY
    assert ui.debut_du_mois(now) == int(datetime(2026, 12, 1).timestamp())


def test_pdf_genere(tmp_path):
    pytest.importorskip("reportlab")
    from core import rapport_pdf
    db, data = _data(tmp_path)
    pdf = rapport_pdf.generer(data)
    assert pdf[:5] == b"%PDF-"
    data["comptes"] = data["comptes"] * 20                                  # pagination (tableau, fiches)
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"


def test_pdf_sans_objectif_ni_mouvement(tmp_path):
    pytest.importorskip("reportlab")
    from core import rapport_pdf
    db = Database(tmp_path / "v.db")
    now = int(time.time())
    db.add_instance(Instance("1_a", 1, "s", "A", "x", now - 40 * DAY, "9", DEMARRE))
    for t in range(now - 10 * DAY, now, H):
        db.add_balance("1_a", 300.0, 300.0, 0, 1, "A", ts=t)
    data = rd.collecter(db, [_view("1_a", 300)], now - 10 * DAY, now)
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"


def test_db_echantillonnage(tmp_path):
    db = Database(tmp_path / "s.db")
    for i in range(600):
        db.add_balance("x", float(i), float(i) - 1, 0, 1, "A", ts=1000 + i * 60)
    rows = db.balances_sampled("x", 1000, 1000 + 600 * 60, 3600)
    assert len(rows) <= 11 and rows[-1]["balance"] == 599.0 and rows[-1]["equity"] == 598.0


def test_prune_detail_puis_reduit(tmp_path):
    db = Database(tmp_path / "p.db")
    now = 10 * DAY
    for t in range(now - 6 * DAY, now, 60):
        db.add_balance("x", float(t), 0, 0, 1, "A", ts=t)
    db.prune(keep_days=5, full_days=1, step=3600, now=now)
    old = db.balances("x", 0)
    recent = [r for r in old if r["ts"] >= now - DAY]
    ancien = [r for r in old if r["ts"] < now - DAY]
    assert min(r["ts"] for r in old) >= now - 5 * DAY
    assert len(recent) == DAY // 60
    assert len(ancien) == 4 * 24 and all(r["ts"] % 3600 == 3540 for r in ancien)
    n = len(old)
    db.prune(keep_days=5, full_days=1, step=3600, now=now)
    assert len(db.balances("x", 0)) == n
    for t in range(now, now + DAY, 60):
        db.add_balance("x", float(t), 0, 0, 1, "A", ts=t)
    db.prune(keep_days=5, full_days=1, step=3600, now=now + DAY)
    rows = db.balances("x", 0)
    assert len([r for r in rows if r["ts"] >= now]) == DAY // 60
    assert len([r for r in rows if now - DAY <= r["ts"] < now]) == 24


def test_pdf_longue_periode(tmp_path):
    pytest.importorskip("reportlab")
    from core import rapport_pdf
    db = Database(tmp_path / "l.db")
    now = int(time.time())
    t0 = now - rd.MAX_JOURS * DAY
    for iid in ("1_a", "2_b"):
        db.add_instance(Instance(iid, int(iid[0]), "s", iid, "x", t0 - DAY, "9", DEMARRE))
    for i, t in enumerate(range(t0, now, 3 * H)):
        db.add_balance("1_a", 300 + (i % 400), 0, 0, 1, "A", ts=t)
        db.add_balance("2_b", 500 + (i % 250), 0, 0, 1, "A", ts=t)
    data = rd.collecter(db, [_view("1_a", 400), _view("2_b", 600)], t0, now)
    assert len(data["courbe"]) <= rd.POINTS + 2 * (rd.MAX_JOURS + 1) + 4           # + fins de journée, sommet et creux
    k = rapport_pdf.calculer(data)
    assert k["nb_jours"] > rapport_pdf.SEMAINES_DES and len(k["pnl_mois"]) >= 32
    assert rapport_pdf.pnl_barres(k)[2] == 5.0
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"


def test_poche_saisie_et_bilan(tmp_path):
    from core import poche
    db = Database(tmp_path / "pk.db")
    now = datetime(2026, 12, 18, 12).timestamp()
    lignes = poche.parse_lignes("29/10/2026 00:11 10\n29/10/2026 22:30 10 €\n12/11 01:31 10,00\n", now)
    assert [v for _, v in lignes] == [10, 10, 10] and lignes[0][0] == int(datetime(2026, 10, 29, 0, 11).timestamp())
    assert poche.ajouter(db, lignes, 1) == 3 and poche.ajouter(db, lignes, 1) == 0          # doublons ignorés
    poche.regler_wallet(db, 41.70, now)
    b = poche.bilan(poche.lire(db), now)
    assert b["depots"] == 30 and b["retraits"] == 0 and b["net"] == 30 and b["wallet"] == 41.70
    poche.ajouter(db, poche.parse_lignes("15/12/2026 500", now), -1)
    assert poche.bilan(poche.lire(db), now)["net"] == -470
    assert poche.annuler(db) == "1 mouvement(s)" and poche.bilan(poche.lire(db), now)["net"] == 30
    with pytest.raises(ValueError):
        poche.parse_lignes("bonjour", now)
    with pytest.raises(ValueError):
        poche.parse_lignes("25/12/2026 10", now)                                            # à venir


def test_rapport_avec_poche(tmp_path):
    from core import poche, rapport_pdf
    now = time.time()
    db, views = _scenario(tmp_path, now)
    poche.ajouter(db, [(int(now - 40 * DAY), 10.0), (int(now - 39 * DAY), 10.0), (int(now - 35 * DAY), 10.0)], 1)
    poche.regler_wallet(db, 41.70, now)
    data = rd.collecter(db, views, int(now - 30 * DAY), int(now), "Europe/Paris", "Martin")
    k = rapport_pdf.calculer(data)
    assert data["poche"]["net"] == 30 and data["poche"]["periode"] == 0
    assert k["total"] == pytest.approx(k["cap_fin"] + 41.70)
    assert k["gain_total"] == pytest.approx(k["total"] - 30) and k["multiple"] == pytest.approx(k["total"] / 30)
    pytest.importorskip("reportlab")
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"


def test_comptes_cent_et_rapprochement(tmp_path):
    """Comptes cent : tout ce qui vient des comptes MT5 est divisé par 100 ; la poche reste en vrais euros ;
    le rapprochement du wallet tombe juste grâce à la ligne « autres entrées / sorties »."""
    from core import poche, rapport_pdf
    now = time.time()
    db, views = _scenario(tmp_path, now)
    brut = rd.collecter(db, views, int(now - 30 * DAY), int(now), "Europe/Paris", "Martin")
    poche.ajouter(db, [(int(now - 40 * DAY), 10.0), (int(now - 39 * DAY), 10.0), (int(now - 35 * DAY), 10.0)], 1)
    poche.regler_wallet(db, 41.70, now)
    poche.regler_cent(db, True)
    data = rd.collecter(db, views, int(now - 30 * DAY), int(now), "Europe/Paris", "Martin")
    assert data["cent"] is True
    assert data["comptes"][0]["solde_fin"] == pytest.approx(brut["comptes"][0]["solde_fin"] / 100)
    assert data["courbe"][-1][1] == pytest.approx(brut["courbe"][-1][1] / 100)
    assert data["params"][-1]["seuil_max"] == pytest.approx(10.0)                   # 1000 cents = 10 €
    k, kb = rapport_pdf.calculer(data), rapport_pdf.calculer(brut)
    assert k["resultat"] == pytest.approx(kb["resultat"] / 100, abs=0.01)
    p = data["poche"]
    assert p["net"] == 30 and k["total"] == pytest.approx(k["cap_fin"] + 41.70)
    assert p["net"] - p["poche_avant_suivi"] + p["retraits_comptes"] - p["depots_comptes"] + p["autres"] == pytest.approx(41.70)
    # d'où vient le gain : trading suivi + avant le suivi + corrections + autres = gain réel
    assert (p["trading_suivi"] + p["avant_suivi"] + p["corrections"] + p["autres"]) == pytest.approx(k["gain_total"], abs=0.01)
    assert p["poche_avant_suivi"] == 30                                   # les 30 € versés avant le suivi
    assert p["retraits_comptes"] == pytest.approx((700 + 234) / 100)
    # rapport sur une partie de la période : le rapprochement porte quand même sur tout l'historique suivi
    part = rd.collecter(db, views, int(now - 5 * DAY), int(now), "Europe/Paris", "Martin")
    assert part["poche"]["retraits_comptes"] == pytest.approx(p["retraits_comptes"])
    assert part["poche"]["autres"] == pytest.approx(p["autres"], abs=0.02)
    pytest.importorskip("reportlab")
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"


def test_detection_cent():
    from core import poche
    assert poche.est_cent({"cent": None}, "USC") and poche.est_cent({"cent": None}, "EUC")
    assert not poche.est_cent({"cent": None}, "EUR") and poche.est_cent({"cent": True}, "EUR")
    assert not poche.est_cent({"cent": False}, "USC")
    assert poche.devise_reelle("USC") == "USD" and poche.devise_reelle("EUR") == "EUR"


def _vid(tmp_path, now, points, flux, since_h=48, jours=0):
    """Un compte : points = [(heure, solde)] tenus chaque minute jusqu'au suivant (None = rien de noté), flux = [(ts, montant, après)]."""
    db = Database(tmp_path / f"vid{len(list(tmp_path.iterdir()))}.db")
    t0 = now - since_h * H
    db.add_instance(Instance("1_a", 1, "s", "A", "x", int(t0 - 10 * DAY), "9", DEMARRE))
    db.add_balance("1_a", points[0][1], points[0][1], 0, 1, "A", ts=int(t0 - H))
    for (h, v), (h2, _) in zip(points, points[1:] + [(since_h, 0)]):
        if v is not None:
            for ts in range(int(t0 + h * H), int(t0 + h2 * H), 60):
                db.add_balance("1_a", v, v, 0, 1, "A", ts=ts)
    for ts, m, ap in flux:
        _cash(db, "1_a", ts, m, ap)
    fin = [v for _, v in points if v is not None][-1]
    data = rd.collecter(db, [_view("1_a", fin)], int(t0 + jours * DAY), int(now), "Europe/Paris", "Martin")
    return data, [m["type"] for m in data["mouvements"]]


def test_vide_puis_recharge_notee_en_retard(tmp_path):
    """4.28.1 : le solde rechargé est noté AVANT l'événement de dépôt : compte vidé, pas coupure de connexion."""
    now = int(time.time())
    t0 = now - 48 * H
    for retard in (30, 300, 1800):
        data, typ = _vid(tmp_path, now, [(0, 330), (10, 0), (20, 375)], [(t0 + 20 * H + retard, 375, 375)])
        assert [v["perte"] for v in data["vidages"]] == [330] and typ == ["recharge_vide"]
        assert min(b for _, b in data["comptes"][0]["courbe"]) == 0        # la chute se voit sur la courbe
        assert data["comptes"][0]["vidages"] == 1


def test_vide_en_plusieurs_fois_ou_avec_un_reste(tmp_path):
    now = int(time.time())
    t0 = now - 48 * H
    data, typ = _vid(tmp_path, now, [(0, 277), (10, 3), (10.1, 0), (20, 370)], [(t0 + 20 * H, 370, 370)])
    assert [v["perte"] for v in data["vidages"]] == [277] and typ == ["recharge_vide"]
    data, typ = _vid(tmp_path, now, [(0, 376), (10, 4), (20, 454)], [(t0 + 20 * H, 450, 454)])     # reste 4
    assert [v["perte"] for v in data["vidages"]] == [376] and typ == ["recharge_vide"]


def test_vide_sans_chute_relevee(tmp_path):
    """Rien de noté entre le dernier bon solde et le rechargement (terminal arrêté)."""
    now = int(time.time())
    t0 = now - 48 * H
    data, typ = _vid(tmp_path, now, [(0, 285), (10, None), (40, 380)], [(t0 + 40 * H + 120, 380, 380)])
    assert [v["perte"] for v in data["vidages"]] == [285] and typ == ["recharge_vide"]


def test_retrait_total_puis_recharge_nest_pas_vide(tmp_path):
    now = int(time.time())
    t0 = now - 48 * H
    for retard in (0, 300):
        data, typ = _vid(tmp_path, now, [(0, 234), (10, 0), (20, 360)],
                         [(t0 + 10 * H + retard, -234, 0), (t0 + 20 * H, 360, 360)])
        assert data["vidages"] == [] and typ == ["retrait", "depot"]
    # retrait et dépôt vus en même temps, sans jamais lire le solde à zéro
    data, typ = _vid(tmp_path, now, [(0, 578), (10, 200)], [(t0 + 10 * H, -578, 0), (t0 + 10 * H + 2, 200, 200)])
    assert data["vidages"] == [] and typ == ["retrait", "depot"]


@pytest.mark.parametrize("decalage", (0, 300, 840))                        # 840 : relevé pris 40 s avant l'événement
def test_retrait_partiel_puis_vide_et_deux_fois(tmp_path, decalage):
    now = int(time.time()) // 900 * 900 - 900 + decalage
    t0 = now - 48 * H
    data, _ = _vid(tmp_path, now, [(0, 1000), (5, 350), (10, 0), (12, 400), (18, 0), (30, 460)],
                   [(t0 + 5 * H, -650, 350), (t0 + 12 * H + 40, 400, 400), (t0 + 30 * H + 40, 460, 460)])
    assert [v["perte"] for v in data["vidages"]] == [350, 400]               # rien compté deux fois


def test_coupure_puis_vrai_vidage(tmp_path):
    now = int(time.time())
    t0 = now - 48 * H
    data, _ = _vid(tmp_path, now, [(0, 300), (10, 0), (10.1, 300), (10.4, 0), (10.8, 300)], [(t0 + 10.8 * H + 20, 300, 300)])
    assert [v["perte"] for v in data["vidages"]] == [300]


def test_vide_avant_la_periode(tmp_path):
    """Compte vidé avant le début du rapport, rechargé pendant : pas compté dans la période, dépôt bien classé."""
    now = int(time.time())
    t0 = now - 48 * H
    data, typ = _vid(tmp_path, now, [(0, 330), (10, 0), (30, 375)], [(t0 + 30 * H + 60, 375, 375)], jours=1)
    assert data["vidages"] == [] and typ == ["recharge_vide"]


def test_taux_jamais_arrondi_a_100():
    from core.rapport_pdf import taux
    assert taux(100) == "100 %" and taux(99.97) == "99,9 %" and taux(99.56) == "99,6 %"


# ------------------------------------------------------------------ Bot 4.36.0 : wallet estimé depuis le dernier solde saisi
def _wallet(tmp_path, now, saisi=41.70, il_y_a=2 * DAY):
    """Un compte cent suivi depuis 20 jours (500 cents), wallet saisi il y a `il_y_a` secondes."""
    from core import poche
    db = Database(tmp_path / "w.db")
    db.add_instance(Instance("1_a", 1, "s", "Alpha", "x", int(now - 30 * DAY), "9", DEMARRE))
    for h in range(20 * 24):
        db.add_balance("1_a", 500, 500, 0, 1, "ACTIF", ts=int(now - 20 * DAY + h * H))
    poche.ajouter(db, [(int(now - 25 * DAY), 30.0)], 1)
    poche.regler_cent(db, True)
    poche.regler_wallet(db, saisi, now - il_y_a)
    return db, [_view("1_a", 500)]


def _ouvrir(db, views, i, ts, montant, created=None):
    iid = f"9_{i}"
    db.add_instance(Instance(iid, 90 + i, "s", f"Neuf{i}", "x", int(created or ts), "9", DEMARRE))
    for t in range(int(ts), int(time.time()), 1800):
        db.add_balance(iid, montant, montant, 0, 1, "ACTIF", ts=t)
    views.append(_view(iid, montant))


def _rapport(db, views, now, jours=20):
    from core import rapport_pdf
    data = rd.collecter(db, views, int(now - jours * DAY), int(now), "Europe/Paris", "Martin")
    return data, data["poche"], rapport_pdf.calculer(data)


def test_wallet_deduit_les_comptes_ouverts(tmp_path):
    """Cas réel du 24/12 : 41,70 saisis, puis 4 comptes ouverts (3,50 + 3,60 + 3,70 + 3,80) → 27,10."""
    from core import rapport_pdf
    now = time.time()
    db, views = _wallet(tmp_path, now)
    avant = _rapport(db, views, now)[2]["total"]
    for i, m in enumerate((350, 360, 370, 380)):
        _ouvrir(db, views, i, now - DAY, m)
    data, p, k = _rapport(db, views, now)
    assert p["wallet"] == pytest.approx(27.10) and p["wallet_saisi"] == 41.70 and p["wallet_estime"]
    assert p["wallet_depuis"] == pytest.approx(-14.60) and p["wallet_manque"] == 0
    assert k["total"] == pytest.approx(avant)                              # l'argent a seulement changé de place
    # « autres » : écart déjà présent à la saisie, sans les 14,60 ; les quatre parts font toujours le gain réel
    assert p["autres"] == pytest.approx(41.70)
    assert (p["trading_suivi"] + p["avant_suivi"] + p["corrections"] + p["autres"]) == pytest.approx(k["gain_total"], abs=0.01)
    # même wallet quelle que soit la période, et sur l'écran Telegram
    assert _rapport(db, views, now, jours=1)[1]["wallet"] == pytest.approx(27.10)
    assert rd.poche_du_jour(db, views, int(now))["wallet"] == pytest.approx(27.10)
    assert rapport_pdf.wallet_libelle(p) == "Wallet estimé" and "41,70" in rapport_pdf.wallet_note(p)
    pytest.importorskip("reportlab")
    assert rapport_pdf.generer(data)[:5] == b"%PDF-"


def test_wallet_mouvements_apres_la_saisie(tmp_path):
    """Rechargement −1, retrait +2, dépôt de la poche +10, banque −3 ; transfert interne et correction sans effet."""
    from core import poche
    now = time.time()
    db, views = _wallet(tmp_path, now, il_y_a=2 * DAY)
    _ouvrir(db, views, 1, now - 10 * DAY, 500)
    _cash(db, "1_a", now - 3 * DAY, 400, 900)                              # avant la saisie : déjà compris
    _cash(db, "1_a", now - 40 * H, 100, 600)
    _cash(db, "1_a", now - 30 * H, -200, 400)
    _cash(db, "1_a", now - 20 * H, -300, 200)                              # transfert vers l'autre compte
    _cash(db, "9_1", now - 20 * H + 300, 300, 800)
    _cash(db, "9_1", now - 10 * H, 6.06, 0.0)                              # remise à zéro par le courtier
    poche.ajouter(db, [(int(now - 5 * H), 10.0)], 1)
    poche.ajouter(db, [(int(now - 4 * H), 3.0)], -1)
    p = _rapport(db, views, now)[1]
    assert p["wallet"] == pytest.approx(41.70 - 1 + 2 + 10 - 3)
    poche.regler_wallet(db, 50, now)                                       # nouvelle saisie : on repart d'elle
    p = _rapport(db, views, now)[1]
    assert p["wallet"] == 50 and not p["wallet_estime"]


def test_wallet_saisi_juste_apres_le_mouvement(tmp_path):
    """Mouvement fait avant la saisie mais noté après : pas déduit deux fois."""
    now = time.time()
    db, views = _wallet(tmp_path, now, il_y_a=2 * H + 600)
    saisie = int(now - 2 * H - 600)
    db.add_balance("1_a", 700, 700, 0, 1, "ACTIF", ts=saisie - 60)         # solde déjà rechargé à la saisie
    _cash(db, "1_a", saisie + 600, 200, 700)
    _ouvrir(db, views, 1, saisie + 300, 350, created=saisie - 120)         # ajouté avant, premier solde lu après
    assert _rapport(db, views, now)[1]["wallet"] == 41.70
    db.add_balance("1_a", 700, 700, 0, 1, "ACTIF", ts=saisie + 1000)
    _cash(db, "1_a", saisie + 1200, 100, 800)                              # vraiment fait après
    assert _rapport(db, views, now)[1]["wallet"] == pytest.approx(40.70)


def test_wallet_compte_recree(tmp_path):
    """Compte supprimé puis recréé avec son argent, ou restauré : rien n'est passé par le wallet."""
    now = time.time()
    db, views = _wallet(tmp_path, now, il_y_a=3 * DAY)
    _ouvrir(db, views, 1, now - 10 * DAY, 400)
    db._exec("DELETE FROM balances WHERE iid='9_1' AND ts>?", (int(now - 2 * DAY),))
    for h in range(24):
        db.add_balance("9_1", 450, 450, 0, 1, "ACTIF", ts=int(now - DAY + h * H))
    db._exec("INSERT INTO absences(iid,left_ts,back_ts) VALUES('9_1',?,?)", (int(now - 2 * DAY), int(now - DAY)))
    data, p, _ = _rapport(db, views, now)
    assert sorted(m["type"] for m in data["mouvements"] if m["compte"] == "Neuf1")[-1] == "sortie"
    assert p["wallet"] == 41.70


def test_wallet_jamais_negatif(tmp_path):
    from core import rapport_pdf
    now = time.time()
    db, views = _wallet(tmp_path, now, saisi=2.0)
    _ouvrir(db, views, 1, now - DAY, 500)
    p = _rapport(db, views, now)[1]
    assert p["wallet"] == 0 and p["wallet_manque"] == pytest.approx(3.0)
    assert "il manque 3,00" in rapport_pdf.wallet_note(p)


def test_wallet_estime_dans_telegram(tmp_path):
    import asyncio
    from bot import rapport_ui
    now = time.time()
    db, views = _wallet(tmp_path, now)
    router = SimpleNamespace(ctx=SimpleNamespace(db=db, views=lambda: views,
                                                 cfg=SimpleNamespace(reports=SimpleNamespace(timezone="Europe/Paris"))))
    assert "Wallet : <b>41.70</b>" in asyncio.run(rapport_ui.poche_texte(router))
    _ouvrir(db, views, 1, now - DAY, 350)
    txt = asyncio.run(rapport_ui.poche_texte(router))
    assert "Wallet estimé : <b>38.20</b> (saisi 41.70 le " in txt and "-3.50 depuis" in txt


# ------------------------------------------------------------------ Bot 4.36.1 : baisses calculées sur tous les relevés
def _marche(tmp_path, now, jours=40):
    """2 comptes relevés chaque minute, équité en marche aléatoire (graine fixe) ; chute de 2 min à J-20 sur les deux ; un
    3e ouvert à J-9,3 ; rechargement noté 30 min APRÈS le solde qui le contient à J-15."""
    import random
    rnd = random.Random(7)
    db = Database(tmp_path / "m.db")
    t0 = now - jours * DAY
    lignes = []
    for iid, base, debut in (("1_a", 500.0, t0), ("2_b", 800.0, t0), ("3_c", 350.0, int(now - 9.3 * DAY))):
        db.add_instance(Instance(iid, int(iid[0]), "s", iid, "x", int(debut), "9", DEMARRE))
        solde = base
        for n, ts in enumerate(range(int(debut), now, 60)):
            solde = round(solde + rnd.gauss(0.001, 0.15), 2)
            if iid == "1_a" and n == (jours - 15) * 1440:
                solde = round(solde + 200, 2)
                _cash(db, iid, ts + 1800, 200, solde)
            chute = 120 if iid != "3_c" and 0 <= ts - (now - 20 * DAY) < 120 else 0
            lignes.append((iid, ts, solde, round(solde - abs(rnd.gauss(0, 4)) - chute, 2), 0, 1, "A"))
    db._cx.executemany("INSERT INTO balances VALUES(?,?,?,?,?,?,?)", lignes)
    db._cx.commit()
    return db


def test_baisses_identiques_d_un_rapport_a_l_autre(tmp_path):
    """Même historique, rapports générés à des heures différentes : baisses, dépôt initial et heure d'ouverture identiques."""
    from core import rapport_pdf
    now = int(time.time())
    db = _marche(tmp_path, now)
    veille = datetime.fromtimestamp(now - DAY, ZoneInfo("Europe/Paris")).strftime("%Y-%m-%d")   # jours finis (le soir, le dernier rapport passe minuit)
    vus = []
    for plus_tard in (0, 1234, 8400, 5 * H + 17):
        data = rd.collecter(db, [], now - 40 * DAY, now + plus_tard)
        k = rapport_pdf.calculer(data)
        vus.append((round(k["dd_eur"], 2), round(k["dd_pct"], 2), k["dd_du"], k["dd_au"],
                    tuple((c["dd_eur"], c["dd_max"], c["date_ajout"]) for c in data["comptes"]),
                    tuple((m["date"], m["type"], m["montant"]) for m in data["mouvements"]),
                    tuple((j, round(v, 2)) for j, v in k["pnl_jour"] if str(j)[:10] < veille)))
    assert vus[0][6] and all(v == vus[0] for v in vus)
    # chute de 2 minutes sur deux comptes : vue en entier, et le dépôt noté en retard n'est ni un gain ni une perte
    assert -300 < vus[0][0] <= -240 and abs((vus[0][3] - datetime.fromtimestamp(now - 20 * DAY)).total_seconds()) < DAY
    par_compte = [c[0] for c in vus[0][4]]
    assert -160 < par_compte[0] <= -120 and -160 < par_compte[1] <= -120 and -60 < par_compte[2] < 0
    premier = db.balances_tous("3_c", 0, now)[0]
    assert vus[0][4][2][2] == datetime.fromtimestamp(premier[0], ZoneInfo("Europe/Paris")).replace(tzinfo=None)
    assert [m[2] for m in vus[0][5] if m[1] in ("apport", "initial")][-1] == pytest.approx(premier[1])


def test_premier_solde_a_zero_avant_connexion(tmp_path):
    """Solde lu à 0 avant la première connexion : le dépôt initial est le premier vrai solde, pas un gain."""
    now = int(time.time())
    db = _marche(tmp_path, now, jours=12)
    db.add_instance(Instance("4_d", 4, "s", "D", "x", now - 5 * DAY, "9", DEMARRE))
    for i, ts in enumerate(range(now - 5 * DAY, now - 5 * DAY + 200 * 60, 60)):
        solde = 0.0 if i < 3 else 360.0
        db.add_balance("4_d", solde, solde, 0, 1, "A", ts=ts)
    _cash(db, "4_d", now - 5 * DAY + 600, 360, 360)                        # même argent, noté ensuite par l'EA
    data = rd.collecter(db, [], now - 12 * DAY, now)
    assert [(m["type"], m["montant"]) for m in data["mouvements"] if m["compte"] == "D"] == [("apport", 360.0)]
    c = next(c for c in data["comptes"] if c["numero"] == "D")
    assert c["dd_eur"] == 0 and c["solde_fin"] == 360


@pytest.mark.parametrize("minutes_a_zero,retard", ((14, 0), (14, 600), (3, 40), (50, 0)))
@pytest.mark.parametrize("transfert", (True, False))
def test_compte_ouvert_a_zero_puis_alimente(tmp_path, minutes_a_zero, retard, transfert):
    """Bot 4.36.3 : compte ouvert à 0 puis alimenté depuis un autre compte : transfert interne, pas un cycle. Sans retrait
    en face : dépôt initial. Identique quelle que soit l'heure du rapport."""
    now = int(time.time())
    db = Database(tmp_path / "z.db")
    t0, t1 = now - 20 * DAY, now - 9 * DAY
    vire = t1 + minutes_a_zero * 60
    db.add_instance(Instance("1_a", 1, "s", "A", "x", t0, "9", DEMARRE))
    db.add_instance(Instance("2_b", 2, "s", "B", "x", t1, "9", DEMARRE))
    lignes = [("1_a", ts, 1000.0 if ts < vire - 60 or not transfert else 430.0) for ts in range(t0, now, 60)]
    lignes += [("2_b", ts, 0.0 if ts < vire else 570.0) for ts in range(t1, now, 60)]
    db._cx.executemany("INSERT INTO balances VALUES(?,?,?,?,0,1,'A')", [(i, t, b, b) for i, t, b in lignes])
    db._cx.commit()
    if transfert:
        _cash(db, "1_a", vire - 60, -570, 430)
        db.add_cycle("1_a", 1, t0, vire, 1000, 570)
    _cash(db, "2_b", vire + retard, 570, 570)
    for plus_tard in (0, 1234, 8400):
        data = rd.collecter(db, [], now - 20 * DAY, now + plus_tard)
        mv = [(m["compte"], m["type"], m["montant"]) for m in data["mouvements"] if m["compte"] == "B" or m["type"] != "initial"]
        if transfert:
            assert mv == [("B", "apport", 0.0), ("A", "transfert_out", 570.0), ("B", "transfert_in", 570.0)]
        else:
            assert mv == [("B", "apport", 570.0)]
        assert sum(c["cycles"] for c in data["comptes"]) == 0 and all(c["dd_eur"] == 0 for c in data["comptes"])
