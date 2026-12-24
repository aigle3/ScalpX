"""Bot 4.10.0 : terminaux répartis en plusieurs environnements Wine (un wineserver chacun)."""
import os
from pathlib import Path

import pytest

from mt5 import groups


def test_repartition_par_4_quel_que_soit_le_nombre():
    for total, want in ((12, [4, 4, 4]), (13, [4, 4, 4, 1]), (27, [4] * 6 + [3]), (31, [4] * 7 + [3]), (30, [4] * 7 + [2])):
        cnt: dict[int, int] = {}
        for _ in range(total):
            g = groups.choose(cnt, 4)
            cnt[g] = cnt.get(g, 0) + 1
        assert sorted(cnt.values(), reverse=True) == want
    assert groups.choose({1: 4, 2: 2, 3: 4}, 4) == 2               # place libérée : reprise en premier
    assert groups.choose({1: 4}, 4, {1, 2}) == 2                    # environnement déjà créé mais vide


def test_nombre_de_comptes_et_de_processeurs_quelconque():
    """Bot 4.34.3 : jamais plus de groupes que de processeurs ; au-delà de 4 par processeur, charge égale partout."""
    from collections import Counter
    for ncpu, total, want in ((6, 10, [4, 4, 2]), (6, 24, [4] * 6), (6, 25, [5] + [4] * 5), (6, 30, [5] * 6), (4, 30, [8, 8, 7, 7]),
                              (8, 24, [4] * 6), (8, 32, [4] * 8), (6, 100, [17] * 4 + [16] * 2)):
        cnt: dict[int, int] = {}
        for _ in range(total):
            g = groups.choose(cnt, 4, None, ncpu)
            cnt[g] = cnt.get(g, 0) + 1
        assert sorted(cnt.values(), reverse=True) == want and len({groups.core_of(g, ncpu) for g in cnt}) == len(cnt)
    full = {g: 4 for g in range(1, 7)}
    assert groups.choose({**full, 3: 2}, 4, None, 6) == 3                             # compte supprimé : place reprise
    cnt = dict(full)                                                                  # serveur réduit de 6 à 4 processeurs
    for _ in range(8):
        g = groups.choose(cnt, 4, None, 4)
        cnt[g] += 1
    load = Counter()
    for g, c in cnt.items():
        load[groups.core_of(g, 4)] += c
    assert set(load.values()) == {8}


def _prefix(p: Path, user: str) -> Path:
    (p / "drive_c" / "windows").mkdir(parents=True)
    (p / "system.reg").write_text("x")
    (p / "dosdevices").mkdir()
    os.symlink("../drive_c", p / "dosdevices" / "c:")
    os.symlink(str(p / "drive_c"), p / "dosdevices" / "d:")          # lien absolu vers le principal
    files = groups.common_dir(p, user) / "Files"
    files.mkdir(parents=True)
    (files / "statut.json").write_text("{}")
    (p / "drive_c" / "users" / user / "Temp").mkdir(parents=True)
    (p / "drive_c" / "users" / user / "Temp" / "gros.tmp").write_text("x")
    return p


def test_copie_du_prefixe_common_partage(tmp_path):
    main = _prefix(tmp_path / ".wine", "u")
    g1 = groups.ensure_prefix(main, 1, "u")
    assert g1 == tmp_path / ".wine-g1" and groups.prefix_ready(g1)
    link = groups.common_dir(g1, "u")
    assert link.is_symlink() and (link / "Files" / "statut.json").is_file()      # même dossier d'échange bot ↔ EA
    (link / "Files" / "nouveau.json").write_text("1")
    assert (groups.common_dir(main, "u") / "Files" / "nouveau.json").is_file()
    assert os.readlink(g1 / "dosdevices" / "c:") == "../drive_c"
    assert os.readlink(g1 / "dosdevices" / "d:") == str(g1 / "drive_c")         # repointé vers la copie
    assert not (g1 / "drive_c" / "users" / "u" / "Temp").exists()
    assert groups.ensure_prefix(main, 1, "u") == g1                              # déjà prêt : rien recopié
    assert groups.existing_groups(main) == {1}


def test_prefixe_du_terminal_et_commande_wine(tmp_path):
    from mt5.procs import PsutilProcesses
    from mt5.wine import WineOptions
    main = _prefix(tmp_path / ".wine", os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx")
    term = tmp_path / "inst" / "a"
    term.mkdir(parents=True)
    exe = term / "terminal64.exe"
    procs = PsutilProcesses(WineOptions(prefix=main))
    assert procs.command(exe, ["/portable"])[1]["WINEPREFIX"] == str(main)       # pas de groupe : principal
    groups.set_group(term, 2)
    assert procs.command(exe, ["/portable"])[1]["WINEPREFIX"] == str(main)       # groupe pas encore prêt : principal
    groups.ensure_prefix(main, 2)
    assert procs.command(exe, ["/portable"])[1]["WINEPREFIX"] == str(tmp_path / ".wine-g2")
    groups.set_group(term, 0)
    assert groups.group_of(term) == 0


@pytest.mark.asyncio
async def test_assign_un_nouveau_compte(tmp_path):
    from types import SimpleNamespace as NS
    from mt5.wine import WineOptions
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx"
    main = _prefix(tmp_path / ".wine", user)
    folders = []
    for k in range(5):
        f = tmp_path / "inst" / str(k)
        f.mkdir(parents=True)
        folders.append(f)
    insts = [NS(id=str(k), folder=str(f)) for k, f in enumerate(folders)]
    cfg = NS(wine=NS(group_size=2, options=lambda: WineOptions(prefix=main)))
    db = NS(list=lambda: insts)
    got = [await groups.assign(cfg, db, f, str(k)) for k, f in enumerate(folders)]
    assert sorted(got) == [1, 1, 2, 2, 3]
    assert await groups.assign(cfg, db, folders[0], "0") == got[0]               # garde son groupe
    assert "3 environnement(s)" in groups.summary(cfg, db)
    cfg.wine.group_size = 0
    assert await groups.assign(cfg, db, tmp_path, "x") == 0 and groups.summary(cfg, db) == ""


@pytest.mark.asyncio
async def test_repartition_initiale_un_par_un_et_retour_si_echec(tmp_path):
    import time
    from types import SimpleNamespace as NS
    from mt5.wine import WineOptions
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx"
    main = _prefix(tmp_path / ".wine", user)
    insts = []
    for k in range(3):
        f = tmp_path / "inst" / f"{k}_S"
        f.mkdir(parents=True)
        insts.append(NS(id=f"{k}_S", folder=str(f), label=str(k), desired_state="DEMARRE"))
    running = {i.id for i in insts}
    launched = []

    async def stop(inst, force=False, set_desired=None):
        running.discard(inst.id)
        return "propre"

    def launch(inst, ini=None, by_bot=True):
        running.add(inst.id)
        launched.append((inst.id, groups.group_of(Path(inst.folder))))

    mgr = NS(is_running=lambda i: i.id in running, folder_ok=lambda i: True, stop=stop, launch=launch)
    ok = NS(connecte=True, age_s=lambda: 1)
    status = NS(read=lambda iid: None if iid == "2_S" else ok)          # le 3e ne se connecte pas
    cfg = NS(wine=NS(group_size=2, options=lambda: WineOptions(prefix=main)))
    ctx = NS(cfg=cfg, db=NS(list=lambda: insts, meta_get=lambda k, d="": d), mgr=mgr, status=status)
    said = []

    async def say(t):
        said.append(t)
    rep = await groups.rebalance(ctx, say, wait_s=0.1)
    assert launched[:2] == [("0_S", 1), ("1_S", 1)] and launched[-1] == ("2_S", 0)
    assert groups.group_of(Path(insts[2].folder)) == 0 and running == {"0_S", "1_S", "2_S"}
    assert rep[0].startswith("✅") and rep[2].startswith("↩️") and any("1/3" in t for t in said)


def test_annonce_news_une_seule_fois_pour_tous_les_comptes():
    from core import service
    from core.models import Evenement
    service._NEWS_SENT.clear()
    body = "\n━━━━\n🔴 USD · EIA Crude Oil Stocks Change\n🕐 16:30 (heure de France)"
    a = service.event_to_notice(Evenement(id="1_S", type="NOTIF", texte="📰 NEWS DANS 16 min" + body), "1", Path("."))
    b = service.event_to_notice(Evenement(id="2_S", type="NOTIF", texte="📰 NEWS DANS 15 min" + body), "2", Path("."))
    c = service.event_to_notice(Evenement(id="2_S", type="NOTIF", texte="📰 NEWS DANS 15 min\n━━━━\n🔴 USD · NFP"), "2", Path("."))
    assert a is not None and a.label == "Tous les comptes" and b is None and c is not None


@pytest.mark.asyncio
async def test_retour_a_un_seul_environnement(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS
    from mt5.wine import WineOptions
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx"
    main = _prefix(tmp_path / ".wine", user)
    groups.ensure_prefix(main, 1)
    groups.ensure_prefix(main, 2)
    insts = []
    for k in range(3):
        f = tmp_path / "inst" / f"{k}_S"
        f.mkdir(parents=True)
        groups.set_group(f, 1 + k % 2)
        insts.append(NS(id=f"{k}_S", folder=str(f), label=str(k), desired_state="DEMARRE"))
    running = {"0_S", "1_S"}
    launched = []

    async def stop(inst, force=False, set_desired=None):
        running.discard(inst.id)
        return "propre"

    def launch(inst, ini=None, by_bot=True):
        running.add(inst.id)
        launched.append((inst.id, groups.group_of(Path(inst.folder))))

    async def fast_sleep(_):
        return None
    monkeypatch.setattr(groups.asyncio, "sleep", fast_sleep)
    cfg = NS(wine=NS(group_size=0, options=lambda: WineOptions(prefix=main)))
    db = NS(list=lambda include_archived=False: insts)
    ctx = NS(cfg=cfg, db=db, mgr=NS(is_running=lambda i: i.id in running, stop=stop, launch=launch),
             status=NS(read=lambda iid: NS(connecte=True, age_s=lambda: 1)))
    assert len(groups.leftovers(cfg, db)[0]) == 3
    rep = await groups.regroup(ctx, None, wait_s=1)
    assert all(g == 0 for _, g in launched) and running == {"0_S", "1_S", "2_S"}
    assert not (tmp_path / ".wine-g1").exists() and not (tmp_path / ".wine-g2").exists()
    assert groups.leftovers(cfg, db) == ([], []) and any("2 environnement(s)" in r for r in rep)


def test_terminal_attache_a_un_processeur(tmp_path):
    """Bot 4.12.0 : tous les fils d'un terminal sur UN processeur (ici une copie de « sleep » nommée terminal64.exe)."""
    import shutil
    import subprocess
    from mt5.procs import PsutilProcesses, norm_path, pin_terminals
    if (os.cpu_count() or 1) < 2 or not hasattr(os, "sched_setaffinity"):
        pytest.skip("un seul processeur")
    exe = tmp_path / "inst" / "terminal64.exe"
    exe.parent.mkdir()
    import sys
    os.symlink(sys.executable, exe)                         # (« sleep » peut être un binaire multi-outils selon le système)
    p = subprocess.Popen([str(exe), "-c", "import time; time.sleep(20)"])
    try:
        import time
        time.sleep(0.5)
        n = pin_terminals(PsutilProcesses(), {norm_path(exe): 5}, ncpu=2)
        assert n >= 1 and os.sched_getaffinity(p.pid) == {1}
        assert pin_terminals(PsutilProcesses(), {norm_path(exe): 5}, ncpu=2) == 0       # déjà réglé : rien à refaire
    finally:
        p.kill()


def test_repartition_processeurs_equilibree_et_stable():
    """Bot 4.14.5 : 12 terminaux en marche sur 4 cœurs → 3 par cœur ; l'ordre ne dépend que des numéros de compte."""
    from types import SimpleNamespace as NS
    from collections import Counter
    from mt5.procs import pin_plan
    insts = [NS(id=f"{n}_X", login=n) for n in range(10000001, 10000013)]
    plan = pin_plan(insts, ncpu=4)
    assert sorted(Counter(plan.values()).values()) == [3, 3, 3, 3]
    assert pin_plan(list(reversed(insts)), ncpu=4) == plan                         # ordre de la base sans effet
    p11 = pin_plan(insts[:-1], ncpu=4)                                               # 11 terminaux : le cœur 0 en a le moins
    assert Counter(p11.values())[0] == 2 and max(Counter(p11.values()).values()) == 3


# ---------------------------------------------------------------- Bot 4.33.0 : groupes attachés à un processeur, essai
def test_groupe_et_autres_terminaux_sur_les_processeurs():
    from collections import Counter
    from types import SimpleNamespace as NS
    from mt5.procs import pin_plan
    insts = [NS(id=str(n), login=n) for n in range(24)]
    plan = pin_plan(insts, ncpu=6, groups={"3": 1, "7": 1, "8": 1, "20": 1})
    assert {plan[k] for k in ("3", "7", "8", "20")} == {groups.core_of(1, 6)}
    assert set(Counter(plan.values()).values()) == {4}                             # les 20 autres : 4 par processeur restant
    assert pin_plan(insts, ncpu=6, groups=dict.fromkeys(("3",), 0)) == pin_plan(insts, ncpu=6)   # aucun groupe : comme avant


def test_wineserver_du_groupe_sur_le_processeur_du_groupe(tmp_path):
    """Un faux wineserver par préfixe : celui du groupe est attaché, celui du principal garde tous les processeurs."""
    import subprocess
    import sys
    import time
    from mt5.launchdiag import _wineserver
    from mt5.procs import PsutilProcesses, pin_terminals, server_dir
    if not hasattr(os, "sched_setaffinity") or len(os.sched_getaffinity(0)) < 2:
        pytest.skip("un seul processeur")
    main, g1 = tmp_path / ".wine", tmp_path / ".wine-g1"
    ps = []
    code = "import ctypes, time; ctypes.CDLL(None).prctl(15, b'wineserver', 0, 0, 0); time.sleep(30)"
    try:
        for pre, how in ((main, "cwd"), (g1, "env")):
            pre.mkdir()
            d = tmp_path / server_dir(pre)
            d.mkdir()
            env = dict(os.environ, WINEPREFIX=str(pre)) if how == "env" else None
            ps.append(subprocess.Popen([sys.executable, "-c", code], cwd=d if how == "cwd" else tmp_path, env=env))
        time.sleep(1)
        n = os.cpu_count()
        pin_terminals(PsutilProcesses(), {}, ncpu=n, servers={g1: 1})
        assert os.sched_getaffinity(ps[1].pid) == {1} and len(os.sched_getaffinity(ps[0].pid)) > 1
        assert groups.server_pinned(g1, 1) is True and groups.server_pinned(main, 1) is False
        assert groups.server_pinned(tmp_path, 1) is None
        assert _wineserver(os.getuid(), main) == ps[0].pid and _wineserver(os.getuid(), g1) == ps[1].pid
    finally:
        for p in ps:
            p.kill()


def test_terminal_de_groupe_lance_sur_son_processeur(tmp_path):
    """Lancement réel (faux « wine ») : dans un groupe, un seul processeur dès le départ ; sinon tous."""
    import time
    from mt5.procs import PsutilProcesses
    from mt5.wine import WineOptions
    if not hasattr(os, "sched_setaffinity") or len(os.sched_getaffinity(0)) < 2:
        pytest.skip("un seul processeur")
    main = _prefix(tmp_path / ".wine", os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx")
    groups.ensure_prefix(main, 1)
    fake = tmp_path / "wine"
    fake.write_text('#!/bin/sh\ngrep Cpus_allowed_list /proc/self/status > "$(dirname "$1")/cpus"\necho "$WINEPREFIX" > "$(dirname "$1")/pre"\n')
    fake.chmod(0o755)
    procs = PsutilProcesses(WineOptions(cmd=str(fake), prefix=main))
    got = {}
    for name, g in (("a", 0), ("b", 1)):
        f = tmp_path / name
        f.mkdir()
        groups.set_group(f, g)
        procs.launch(f / "terminal64.exe")
        for _ in range(50):
            if (f / "pre").is_file() and (f / "pre").read_text():
                break
            time.sleep(0.1)
        got[name] = ((f / "cpus").read_text().split()[-1], (f / "pre").read_text().strip())
    assert got["b"] == (str(groups.core_of(1)), str(tmp_path / ".wine-g1"))
    assert got["a"][0] != got["b"][0] and got["a"][1] == str(main)


def test_disque_trop_plein_aucune_copie(tmp_path, monkeypatch):
    main = _prefix(tmp_path / ".wine", "u")
    monkeypatch.setattr(groups, "FREE_GB", 1e9)
    with pytest.raises(RuntimeError, match="disque"):
        groups.ensure_prefix(main, 1, "u")
    assert not (tmp_path / ".wine-g1").exists()


def _trial_ctx(tmp_path, broken=()):
    import time
    from types import SimpleNamespace as NS
    from mt5.wine import WineOptions
    main = _prefix(tmp_path / ".wine", os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx")
    insts = []
    for k in range(6):
        f = tmp_path / "inst" / f"{k}_S"
        f.mkdir(parents=True)
        insts.append(NS(id=f"{k}_S", login=k, folder=str(f), label=f"C{k}", desired_state="DEMARRE"))
    running, launched, meta, at = {i.id for i in insts}, [], {}, {}

    async def stop(inst, force=False, set_desired=None):
        running.discard(inst.id)
        return "propre"

    def launch(inst):
        g = groups.group_of(Path(inst.folder))
        running.add(inst.id)
        launched.append((inst.id, g))
        at[inst.id] = time.time() - (30 if g else 200)                 # groupe : 30 s, principal : 200 s

    def read(iid):
        if iid in broken and groups.group_of(tmp_path / "inst" / iid):
            return None
        return NS(connecte=True, age_s=lambda: 1, phase_cloture500=False, positions=1 if iid == "0_S" else 0)
    db = NS(list=lambda include_archived=False: insts, meta_get=lambda k, d="": meta.get(k, d), meta_set=meta.__setitem__)
    cfg = NS(wine=NS(group_size=0, options=lambda: WineOptions(prefix=main)))
    mgr = NS(is_running=lambda i: i.id in running, folder_ok=lambda i: True, stop=stop, launch=launch, launched_at=at)
    return NS(cfg=cfg, db=db, mgr=mgr, status=NS(read=read)), launched, running


@pytest.mark.asyncio
async def test_essai_sur_4_comptes(tmp_path):
    ctx, launched, running = _trial_ctx(tmp_path)

    async def say(t):
        pass
    res = await groups.run_trial(ctx, say, wait_s=0.1)
    assert set(res["comptes"]) == {"1_S", "2_S", "3_S", "4_S"}                     # le compte avec une position est évité
    assert [g for _, g in launched] == [0] * 4 + [1] * 4 and len(running) == 6
    a, b = groups.trial_gain(res)
    assert round(a) == 200 and round(b) == 30
    assert groups.mode(ctx.db) == "essai" and groups.size(ctx.cfg, ctx.db) == 0     # les autres comptes ne bougent pas
    assert res["attache"] is None and "non valable" in groups.decide(ctx) and groups.mode(ctx.db) == ""   # pas de wineserver ici
    ctx.db.meta_set(groups.TRIAL_KEY, __import__("json").dumps(dict(res, attache=True)))
    assert "200 s → 30 s" in groups.decide(ctx)
    assert groups.size(ctx.cfg, ctx.db) == 4 and {i.id for i in groups.pending(ctx)} == {"0_S", "5_S"}


@pytest.mark.asyncio
async def test_essai_compte_qui_ne_se_connecte_pas_remis_comme_avant(tmp_path):
    ctx, launched, running = _trial_ctx(tmp_path, broken=("2_S",))

    async def say(t):
        pass
    res = await groups.run_trial(ctx, say, wait_s=0.1)
    assert res["comptes"]["2_S"]["echec"] and groups.group_of(tmp_path / "inst" / "2_S") == 0
    assert [x for x in launched if x[0] == "2_S"][-1] == ("2_S", 0) and len(running) == 6
    assert "remis comme avant" in groups.decide(ctx) and groups.mode(ctx.db) == ""      # un échec : pas étendu


@pytest.mark.asyncio
async def test_essai_disque_plein_aucun_compte_arrete(tmp_path, monkeypatch):
    ctx, launched, _ = _trial_ctx(tmp_path)
    monkeypatch.setattr(groups, "FREE_GB", 1e9)

    async def say(t):
        pass
    res = await groups.run_trial(ctx, say, wait_s=0.1)
    assert launched == [] and "disque" in res["erreur"]
    assert "disque" in groups.decide(ctx) and groups.mode(ctx.db) == "" and not groups.ready_for_trial(ctx)   # pas réessayé


def test_essai_seulement_serveur_au_calme(tmp_path):
    from types import SimpleNamespace as NS
    ctx, _, running = _trial_ctx(tmp_path)
    ctx.cfg.wine.auto_groups = True
    ctx.watchdog = NS(_queue=[])
    assert groups.ready_for_trial(ctx)
    ctx.watchdog._queue.append("5_S")
    assert not groups.ready_for_trial(ctx)                                          # relances en attente
    ctx.watchdog._queue.clear()
    read = ctx.status.read
    ctx.status.read = lambda iid: None if iid == "5_S" else read(iid)
    assert not groups.ready_for_trial(ctx)                                          # un terminal charge encore
    running.discard("5_S")
    assert groups.ready_for_trial(ctx)                                              # compte en panne, pas en marche : ignoré
    running.add("5_S")
    ctx.status.read = read
    ctx.db.meta_set(groups.TRIAL_KEY, '{"comptes": {}, "fini": true, "erreur": "il faut au moins 2 comptes connectés"}')
    assert groups.ready_for_trial(ctx)                                              # essai vide lancé au bouton (4.33.0) : ne compte pas
    ctx.db.meta_set(groups.TRIAL_KEY, "")
    ctx.cfg.wine.auto_groups = False
    assert not groups.ready_for_trial(ctx)
    ctx.cfg.wine.auto_groups = True
    ctx.db.meta_set(groups.MODE_KEY, "essai")                                       # interrompu par un redémarrage du bot
    ctx.db.meta_set(groups.TRIAL_KEY, '{"comptes": {}, "fini": false, "n": 1}')
    assert not groups.ready_for_trial(ctx) and groups.mode(ctx.db) == ""            # retour au principal d'abord
    assert groups.ready_for_trial(ctx)
    ctx.db.meta_set(groups.TRIAL_KEY, '{"comptes": {}, "fini": false, "n": 3}')
    assert not groups.ready_for_trial(ctx)


# ---------------------------------------------------------------- Bot 4.35.0 : 50 comptes et plus
def _big_ctx(tmp_path, total: int, ncpu: int, monkeypatch, state="DEMARRE"):
    """Serveur simulé : vrais dossiers, vrais environnements copiés, faux terminaux."""
    from types import SimpleNamespace as NS
    from mt5.wine import WineOptions
    main = _prefix(tmp_path / ".wine", os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx")
    monkeypatch.setattr(groups.os, "cpu_count", lambda: ncpu)
    monkeypatch.setattr(groups, "_LOCK", None)
    monkeypatch.setattr(groups, "FAILED", set())
    insts, meta, running, moves, down = [], {}, set(), [], []

    def add(k: int):
        f = tmp_path / "inst" / f"{k}_S"
        f.mkdir(parents=True)
        i = NS(id=f"{k}_S", login=k, folder=str(f), label=f"C{k}", desired_state=state)
        insts.append(i)
        running.add(i.id)
        return i

    async def stop(inst, force=False, set_desired=None):
        running.discard(inst.id)
        down.append(total - len(running))
        return "propre"

    def launch(inst):
        running.add(inst.id)
        moves.append(inst.id)
    db = NS(list=lambda include_archived=False: list(insts), meta_get=lambda k, d="": meta.get(k, d), meta_set=meta.__setitem__)
    st = NS(connecte=True, age_s=lambda: 1, positions=0, phase_cloture500=False)
    ctx = NS(cfg=NS(wine=NS(group_size=0, auto_groups=True, options=lambda: WineOptions(prefix=main))), db=db,
             mgr=NS(is_running=lambda i: i.id in running, stop=stop, launch=launch, launched_at={}, moving=set()),
             status=NS(read=lambda iid: st), watchdog=NS(_queue=[]))
    return ctx, insts, add, moves, down


def _loads(ctx, ncpu: int) -> list[int]:
    from collections import Counter
    c = Counter(groups.core_of(groups.group_of(Path(i.folder)), ncpu) for i in ctx.db.list())
    return sorted((c.get(k, 0) for k in range(ncpu)), reverse=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("total, ncpu, want", [(50, 6, [9, 9, 8, 8, 8, 8]), (60, 12, [5] * 12), (50, 16, [4] * 12 + [2, 0, 0, 0])])
async def test_serveur_neuf_creation_en_lot(tmp_path, monkeypatch, total, ncpu, want):
    """Réinstallation puis lot de 50 : pas d'essai, chaque compte va directement à sa place, 2 créations à la fois."""
    import asyncio
    ctx, insts, add, moves, _ = _big_ctx(tmp_path, total, ncpu, monkeypatch)
    assert groups.adopt_fresh(ctx.cfg, ctx.db) and groups.mode(ctx.db) == "tous"
    assert not groups.adopt_fresh(ctx.cfg, ctx.db)
    sem = asyncio.Semaphore(2)

    async def one(k):
        async with sem:
            i = add(k)
            await groups.assign(ctx.cfg, ctx.db, Path(i.folder), i.id)
    await asyncio.gather(*(one(k) for k in range(total)))
    assert _loads(ctx, ncpu) == want
    assert not groups.ready_for_trial(ctx) and not groups.pending(ctx) and not groups.spread(ctx) and moves == []


def test_serveur_avec_comptes_garde_l_essai(tmp_path, monkeypatch):
    ctx, _, add, _, _ = _big_ctx(tmp_path, 1, 6, monkeypatch)
    add(1)
    assert not groups.adopt_fresh(ctx.cfg, ctx.db) and groups.mode(ctx.db) == ""
    ctx.db.list = lambda include_archived=False: []
    ctx.db.meta_set(groups.TRIAL_KEY, '{"fini": true, "n": 1, "comptes": {"a": {}}}')            # essai déjà fait, sans gain
    assert not groups.adopt_fresh(ctx.cfg, ctx.db)
    ctx.db.meta_set(groups.TRIAL_KEY, "")
    monkeypatch.setattr(groups.os, "cpu_count", lambda: 1)                                       # un seul processeur : inutile
    assert not groups.adopt_fresh(ctx.cfg, ctx.db)


@pytest.mark.asyncio
async def test_plus_de_processeurs_comptes_reequilibres(tmp_path, monkeypatch):
    """50 comptes, serveur passé de 6 à 12 processeurs : les comptes en trop rejoignent les nouveaux, un par un."""
    ctx, insts, add, moves, down = _big_ctx(tmp_path, 50, 6, monkeypatch)
    ctx.db.meta_set(groups.MODE_KEY, "tous")
    for k in range(50):
        i = add(k)
        await groups.assign(ctx.cfg, ctx.db, Path(i.folder), i.id)
    assert groups.spread(ctx) == []
    monkeypatch.setattr(groups.os, "cpu_count", lambda: 12)
    assert _loads(ctx, 12)[6:] == [0] * 6
    rep = await groups.rebalance(ctx, wait_s=0.1)
    assert _loads(ctx, 12) == [5] * 6 + [4] * 5 + [0] and all(r.startswith("✅") for r in rep)
    assert len(moves) == len(set(moves)) == 20 and max(down) == 1                                # un seul arrêté à la fois
    assert groups.spread(ctx) == [] and await groups.rebalance(ctx, wait_s=0.1) == []            # stable : pas de va-et-vient


@pytest.mark.asyncio
async def test_reequilibrage_rate_remis_a_sa_place(tmp_path, monkeypatch):
    ctx, insts, add, moves, _ = _big_ctx(tmp_path, 14, 2, monkeypatch)
    ctx.db.meta_set(groups.MODE_KEY, "tous")
    for k in range(14):
        await groups.assign(ctx.cfg, ctx.db, Path(add(k).folder), f"{k}_S")
    before = {i.id: groups.group_of(Path(i.folder)) for i in insts}
    monkeypatch.setattr(groups.os, "cpu_count", lambda: 4)
    ctx.status.read = lambda iid: None
    todo = groups.spread(ctx)
    rep = await groups.rebalance(ctx, wait_s=0)
    assert len(todo) == 6 and len(rep) == 1 and "remis dans le n°" in rep[0]        # arrêté au premier échec
    assert {i.id: groups.group_of(Path(i.folder)) for i in insts} == before and groups.spread(ctx) == []


def test_ecran_virtuel_assez_de_connexions():
    root = Path(__file__).resolve().parents[2]
    unit = (root / "linux" / "scalpx-xvfb.service").read_text(encoding="utf-8")
    assert "-maxclients 2048" in unit and "LimitNOFILE=8192" in unit
