"""Bot 4.30.0 : délais de création, terminal mort, compte déjà actif ailleurs, nouvel essai des échecs, migration de config.toml."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from core.config import load_config, migrate_config
from core.ids import make_id
from mt5 import creator as cmod
from mt5 import mt5log
from mt5.creator import InstanceCreator
from mt5.procs import norm_path
from storage.db import DEMARRE, EN_CREATION

SRV = "Demo-Server 1"
IID = make_id(4242, SRV)
PWD = "Tr3s-Secret-PW"
_real_sleep = asyncio.sleep


class Clock:
    """Horloge du créateur : 1 s d'attente = 1 s simulée, quelques ms réelles."""

    def __init__(self):
        self.t = 1000.0
        self.each = None

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s
        if self.each:
            self.each()
        await _real_sleep(0.004)


@pytest.fixture
def sim(stack, monkeypatch):
    cfg, db, procs, status, cmdq, mgr, ea = stack
    t = cfg.timing
    t.create_timeout_s, t.create_max_s, t.create_progress_s, t.create_dead_s = 300, 600, 90, 30
    clk = Clock()
    monkeypatch.setattr(cmod, "_mono", clk)
    monkeypatch.setattr(cmod, "_sleep", clk.sleep)
    ea.clock = clk
    return clk


async def _create(stack, **kw):
    cfg, db, procs, status, cmdq, mgr, ea = stack
    cr = InstanceCreator(cfg, db, mgr, status)
    ea.start()
    try:
        return cr, await cr.create("4242", PWD, SRV, **kw)
    finally:
        await ea.stop()


def _journal(folder: Path, line: str) -> None:
    d = folder / "logs"
    d.mkdir(exist_ok=True)
    f = d / "20261223.log"
    new = not f.exists()
    with open(f, "ab") as h:
        h.write((b"\xff\xfe" if new else b"") + (line + "\r\n").encode("utf-16-le"))


# ---------------------------------------------------------------- délais
async def test_ea_qui_repond_a_150_s(stack, sim):
    stack[6].boot = [150]
    _, r = await _create(stack)
    assert r.ok, r.message
    assert sim.t - 1000 >= 150 and stack[1].get(IID).desired_state == DEMARRE


async def test_relance_de_controle_a_150_s(stack, sim):
    stack[6].boot = [10, 150]
    _, r = await _create(stack)
    assert r.ok, r.message
    assert sim.t - 1000 >= 160 and stack[2].launches == [(IID, True), (IID, False)]


async def test_ea_lent_mais_mt5_progresse_encore(stack, sim):
    """400 s, au-delà de create_timeout_s : le terminal n'est pas tué tant que Bases/ change."""
    cfg, ea = stack[0], stack[6]
    ea.boot = [400]
    n = [0]

    def work():
        n[0] += 1
        d = cfg.paths.instances / IID / "Bases"
        if d.parent.is_dir():
            d.mkdir(exist_ok=True)
            (d / "h.dat").write_bytes(b"x" * n[0])
    sim.each = work
    steps = []

    async def prog(t):
        steps.append(t)
    _, r = await _create(stack, progress=prog)
    assert r.ok, r.message
    assert any("MT5 charge encore" in s for s in steps)
    # même activité mais l'EA ne vient jamais : plafond absolu
    ea.boot, sim.t = [10_000], 1000.0
    stack[1].delete_instance(IID)
    os.rename(cfg.paths.instances / IID, cfg.paths.instances.parent / "vieux")
    _, r = await _create(stack)
    assert not r.ok and "Délai maximum de 60" in r.message and "chargeait encore" in r.message
    assert 600 <= sim.t - 1000 < 610


async def test_plus_rien_ne_bouge_delai_exact_dans_le_message(stack, sim):
    stack[6].boot = [10_000]
    _, r = await _create(stack)
    assert not r.ok and "Délai de 30" in r.message and "BASE" not in r.message
    assert 300 <= sim.t - 1000 < 310


async def test_terminal_mort_echec_propre_et_rapide(stack, sim):
    cfg, db, procs, status, cmdq, mgr, ea = stack
    ea.boot = [10_000]
    sim.each = lambda: procs.running.clear() if sim.t > 1020 else None
    _, r = await _create(stack)
    assert not r.ok and "s'est fermé" in r.message
    assert sim.t - 1000 < 70                                                     # bien avant le délai et le plafond
    assert db.list(include_archived=True) == [] and not (cfg.paths.instances / IID).exists()


async def test_relance_trop_lente_n_accuse_pas_le_mot_de_passe(stack, sim):
    stack[6].boot = [10, 10_000]
    _, r = await _create(stack)
    assert not r.ok and "connecté au 1er lancement" in r.message and "délai de 30" in r.message
    assert "mot de passe" not in r.message


# ---------------------------------------------------------------- compte peut-être actif ailleurs
def _alerts(cr):
    got = []

    async def on_exposure(inst, pos, orders):
        got.append((inst.id, pos, orders))
    cr.on_exposure = on_exposure
    return got


async def _create_alert(stack):
    cfg, db, procs, status, cmdq, mgr, ea = stack
    cr = InstanceCreator(cfg, db, mgr, status)
    got = _alerts(cr)
    ea.start()
    try:
        return got, await cr.create("4242", PWD, SRV)
    finally:
        await ea.stop()


async def test_compte_libre_sans_alerte(stack):
    got, r = await _create_alert(stack)
    assert r.ok and got == [] and (r.positions, r.orders) == (0, 0)


async def test_compte_avec_position_simple_alerte_robot_demarre(stack):
    cfg, db, procs, status, cmdq, mgr, ea = stack
    orig = procs.on_launch

    def on_launch(exe, ini):
        orig(exe, ini)
        ea.accounts[IID].update(positions=1, ordres=7)
    procs.on_launch = on_launch
    got, r = await _create_alert(stack)
    assert r.ok and got == [(IID, 1, 7)] and (r.positions, r.orders) == (1, 7)
    assert db.get(IID).desired_state == DEMARRE and mgr.is_running(db.get(IID)) and ea.accounts[IID]["etat"] == "ACTIF"


async def test_alerte_en_echec_ne_fait_pas_echouer_la_creation(stack):
    cfg, db, procs, status, cmdq, mgr, ea = stack
    cr = InstanceCreator(cfg, db, mgr, status)

    async def boom(*a):
        raise RuntimeError("Telegram injoignable")
    cr.on_exposure = boom
    ea.accounts[IID] = {"etat": "ACTIF", "cycle": 0, "solde": 130.0, "positions": 1, "maintenance": False, "phase500": False,
                        "connecte": True}
    ea.start()
    try:
        assert (await cr.create("4242", PWD, SRV)).ok
    finally:
        await ea.stop()


async def test_positions_vues_dans_le_journal_seulement(stack):
    """Position d'un autre robot / symbole : l'EA compte 0, le journal de MT5 la montre. Seule la 1re synchronisation compte
    (ensuite, ce sont peut-être les ordres du robot lancé ici)."""
    cfg, db, procs, status, cmdq, mgr, ea = stack
    logs = cfg.paths.base / "logs"
    logs.mkdir()
    _journal(cfg.paths.base, "CS\t0\t09:00:00.000\tNetwork\t'1': terminal synchronized with X: 5 positions, 5 orders, 9 symbols")
    orig = procs.on_launch

    def on_launch(exe, ini):
        orig(exe, ini)
        for n in (1, 3):
            _journal(Path(exe).parent, f"CS\t0\t10:00:0{n}.000\tNetwork\t'1': terminal synchronized with X: {n} positions, 0 orders, 9 symbols")
    procs.on_launch = on_launch
    got, r = await _create_alert(stack)
    assert r.ok and got == [(IID, 1, 0)]                                         # et pas les 5 du vieux journal de BASE


async def test_compte_en_creation_ignore_par_les_presets(stack):
    cfg, db, procs, status, cmdq, mgr, ea = stack
    from bot.actions import Ctx, action_start
    from storage.db import Instance
    for n, state in ((1, EN_CREATION), (2, DEMARRE)):
        d = cfg.paths.instances / f"{n}_s"
        d.mkdir(parents=True)
        (d / "terminal64.exe").write_bytes(b"")
        db.add_instance(Instance(f"{n}_s", n, "s", "", str(d), 1, "", state))
        procs.running.add(norm_path(d / "terminal64.exe"))
    ctx = Ctx(cfg, db, status, cmdq, mgr, None, None, None)
    assert [i.id for i in ctx.ready()] == ["2_s"]
    assert "en cours" in await action_start(ctx, db.get("1_s")) and db.get("1_s").desired_state == EN_CREATION


# ---------------------------------------------------------------- journal MT5
def test_journal_phases_et_exposition():
    txt = ("CS\t0\t10:00:00.000\tTerminal\tMetaTrader 5 x64 build 6416 started\n"
           "CS\t0\t10:00:04.500\tTerminal\tdernière ligne avant le silence\n"
           "CS\t0\t10:00:58.000\tNetwork\t'1': authorized on X through Access Point\n"
           "CS\t0\t10:00:59.000\tNetwork\t'1': terminal synchronized with X Ltd: 1 positions, 7 orders, 30 symbols, 0 spreads\n")
    assert mt5log.exposure(txt) == (1, 7) and mt5log.exposure("rien") is None
    total, gap, where = mt5log.phases(txt)
    assert (total, gap) == (58, 53) and "avant le silence" in where


# ---------------------------------------------------------------- config.toml
@pytest.mark.parametrize("eol", ["\n", "\r\n"])
def test_migration_120_vers_300_une_seule_fois(tmp_path, eol):
    p = tmp_path / "config.toml"
    src = eol.join(["[timing]", "refused_s = 40", "create_timeout_s    = 120    # attente", "stop_wait_s = 30", ""])
    p.write_bytes(b"\xef\xbb\xbf" + src.encode())
    assert migrate_config(p) == "ok"
    assert load_config(p).timing.create_timeout_s == 300 and load_config(p).timing.refused_s == 40
    raw = p.read_bytes().decode("utf-8-sig")
    assert raw.count(eol) == 4 and "stop_wait_s = 30" in raw and migrate_config(p) == ""
    p.write_bytes(p.read_bytes().replace(b"= 300", b"= 120"))                  # 120 remis exprès : respecté
    assert migrate_config(p) == "" and load_config(p).timing.create_timeout_s == 120


def test_migration_ne_touche_pas_une_valeur_choisie(tmp_path):
    p = tmp_path / "config.toml"
    for v in ("180", "1200", "120.5"):
        p.write_text(f"[timing]\ncreate_timeout_s = {v}\n")
        assert migrate_config(p) == "" and v in p.read_text()
    p.write_text("[timing]\nverify_deploy_s = 120\n")
    assert migrate_config(p) == "" and migrate_config(tmp_path / "absent") == ""


def test_config_livree():
    cfg = load_config(Path(__file__).resolve().parents[1] / "config.toml", Path("/absent"))
    assert cfg.timing.create_timeout_s == 300 and cfg.timing.create_max_s == 600

