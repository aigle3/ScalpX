"""Bot 4.38.0 : 🛑 Arrêter tous : tous les comptes passent en « arrêté », même terminal déjà fermé, et rien ne les relance."""
import time

import pytest

from core.summary import snapshot
from mt5.watchdog import Watchdog
from storage.db import ARRETE, DEMARRE, EN_CREATION, MAINTENANCE
from tests.test_bot import _confirm, _until, ctx_stack, seed, svc  # noqa: F401
from tests.test_mt5 import Alerts


def _wd(ctx):
    return Watchdog(ctx.cfg, ctx.db, ctx.mgr, ctx.status, Alerts())


async def _stop_all(router, dash):
    await router.on_callback("d:tall:stop")
    return await _confirm(router, dash)


@pytest.mark.asyncio
async def test_arreter_tous_vise_aussi_les_terminaux_fermes(svc):
    ctx, sender, dash, router, notifier, ea, conf = svc
    st = ctx_stack(svc)
    vert = seed(st, 81)
    orange = seed(st, 82, running=False, state=ARRETE)                      # 🟧 capital insuffisant
    gare = seed(st, 83, running=False, state=ARRETE)                        # 🅿️ seuil d'arrêt
    rouge = seed(st, 84, running=False)                                     # 🔴 doit tourner, terminal absent
    neuf = seed(st, 85, running=False, state=EN_CREATION)
    ctx.db.meta_set("park:" + orange.id, "low")
    ctx.db.meta_set("park:" + gare.id, "1")
    txt = await _stop_all(router, dash)
    assert "4 terminal" in txt and "Dont 3 au terminal déjà fermé" in txt
    tous = (vert, orange, gare, rouge)
    assert await _until(lambda: all(ctx.db.held(i.id) for i in tous) and not ctx.mgr.is_running(vert), 400)
    assert ctx.db.get(neuf.id).desired_state == EN_CREATION and not ctx.db.held(neuf.id)
    icons = {v.inst.id: v.health.code for v in ctx.views()}
    assert all(icons[i.id] == "ARRETE" for i in tous)
    n = len(st[2].launches)
    wd = _wd(ctx)                                                           # bot redémarré, puis 30 min, 1 jour
    assert await wd.startup_launch() == []
    for dt in (0, 1900, 86400):
        await wd.park_tick(time.time() + dt)
    await wd.tick()
    await router.on_callback("d:wdrchk")
    await wd.park_tick(time.time() + 90000)
    assert len(st[2].launches) == n
    assert await _until(lambda: any("terminé" in str(m) for m in sender.msgs.values()), 400)
    await router.on_callback("d:tall:stop")                                 # 2e appui : rien à faire
    assert "déjà arrêtés" in dash.render()[0]


@pytest.mark.asyncio
async def test_taches_en_cours_ne_defont_pas_l_arret(svc):
    """Garage, déploiement, redémarrage ou lancement groupé commencés avant 🛑."""
    from bot import actions as act
    ctx, sender, dash, router, notifier, ea, conf = svc
    st = ctx_stack(svc)
    a = seed(st, 81)
    wd = _wd(ctx)
    orig = ctx.mgr.stop

    async def stop(inst, force=False, set_desired=ARRETE):
        act.hold(ctx, [inst])                                               # 🛑 touché pendant la fermeture
        return await orig(inst, force=True, set_desired=set_desired)
    ctx.mgr.stop = stop
    assert not await wd._park(a, "low", time.time()) and not wd.parked(a.id)
    ctx.mgr.stop = orig
    n = len(st[2].launches)
    for s in (DEMARRE, MAINTENANCE):
        ctx.db.set_desired(a.id, s)
        assert ctx.db.get(a.id).desired_state == ARRETE
    assert "Arrêt demandé" in await act.action_start(ctx, a)
    assert "Arrêt demandé" in await act.action_restart(ctx, a)
    assert not ctx.mgr.start(a) and ctx.mgr.launch(a) == 0 and len(st[2].launches) == n
    assert "lancé" in await act.user_start(ctx, a)                          # lancement demandé : tout redevient normal
    assert ctx.mgr.is_running(a) and ctx.db.get(a.id).desired_state == DEMARRE and not ctx.db.held(a.id)


@pytest.mark.asyncio
async def test_arret_pendant_le_week_end_respecte_a_la_fin(svc):
    from bot import actions as act
    from core import weekend as wk
    ctx, sender, dash, router, notifier, ea, conf = svc
    st = ctx_stack(svc)
    a, b = seed(st, 81), seed(st, 82)
    ctx.cfg.timing.wait_online_limit_s = 1
    await router.weekend_enter()
    assert not ctx.db.held(a.id) and wk.ids(ctx.db) == {a.id, b.id}
    act.hold(ctx, [a])
    assert {v.inst.id: v.health.code for v in ctx.views()} == {a.id: "ARRETE", b.id: "WEEKEND"}
    await router.weekend_exit()
    assert not ctx.mgr.is_running(a) and ctx.mgr.is_running(b)


@pytest.mark.asyncio
async def test_mise_a_jour_ea_sans_relancer(svc):
    from bot import actions as act
    ctx, sender, dash, router, notifier, ea, conf = svc
    st = ctx_stack(svc)
    insts = [seed(st, k, running=False) for k in (81, 82)]
    act.hold(ctx, insts)
    ctx.deploy._base_ex5().write_bytes(b"nouvel EA")
    n = len(st[2].launches)
    for wait_flat in (False, True):                                         # groupé, puis un par un
        for i in insts:
            ctx.deploy._ex5(i).write_bytes(b"ancien")
        ctx.cfg.timing.deploy_wait_flat = wait_flat
        out = await ctx.deploy.run([i.id for i in insts])
        assert [o.status for o in out] == ["ok", "ok"] and "non relancé" in out[0].message
        assert all(ctx.deploy._ex5(i).read_bytes() == b"nouvel EA" for i in insts)
    assert len(st[2].launches) == n and all(ctx.db.get(i.id).desired_state == ARRETE for i in insts)


@pytest.mark.asyncio
async def test_arret_reporte_par_une_cloture_puis_termine(svc, monkeypatch):
    from types import SimpleNamespace as NS
    from bot import actions as act
    ctx, sender, dash, router, notifier, ea, conf = svc
    a = seed(ctx_stack(svc), 81)
    act.hold(ctx, [a])
    wd, phase = _wd(ctx), {"v": True}
    monkeypatch.setattr(ctx.status, "read", lambda iid: NS(phase_cloture500=phase["v"]))
    await wd._finish_stops(time.time())
    assert ctx.mgr.is_running(a)
    phase["v"] = False
    await wd._finish_stops(time.time())
    assert not ctx.mgr.is_running(a)
