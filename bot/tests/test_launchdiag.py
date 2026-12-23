"""Bot 4.31.0 : ⏱ mesure du démarrage des terminaux (vrais processus, sans Wine)."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

import pytest

from mt5 import launchdiag as ld
from mt5.launchdiag import Launch, LaunchMeter


def _statut(common, iid, connecte=True):
    common.mkdir(parents=True, exist_ok=True)
    (common / f"statut_{iid}.json").write_text(json.dumps({"id": iid, "ts": int(time.time()), "connecte": connecte}))


def _busy(n=1):
    return [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(n)]


def test_attente_du_processeur_mesuree_quand_le_coeur_est_partage(tmp_path):
    """Un « terminal » occupé, attaché au même processeur que deux autres programmes : l'attente est vue et citée."""
    if (os.cpu_count() or 1) < 2 or not hasattr(os, "sched_setaffinity") or not os.path.exists("/proc/self/schedstat"):
        pytest.skip("mesure impossible ici")
    ps = _busy(3)
    try:
        cpu = min(os.sched_getaffinity(0))
        for p in ps:
            os.sched_setaffinity(p.pid, {cpu})
        m = LaunchMeter(tmp_path / "data" / "d.json", tmp_path / "common", period_s=0.2)
        t = m.start("1_X", tmp_path, lambda: ps[0].pid, running=3)
        time.sleep(2.0)
        _statut(tmp_path / "common", "1_X")
        t.join(15)
    finally:
        for p in ps:
            p.kill()
    r, = m.since(0)
    assert r.ok and r.running == 3 and m.active() == 0
    assert r.wait_cpu_s > 0.4 * r.total_s and r.wait_pin_s > 0.4 * r.total_s and r.pinned_s > 0
    txt = ld.report([r])
    assert "attend un processeur libre" in txt and "attaché à un seul processeur" in txt
    again = LaunchMeter(tmp_path / "data" / "d.json", tmp_path / "common")                 # gardé après un redémarrage du bot
    assert again.since(0) == [r]


def test_connexion_sans_reponse_vue_mais_pas_celles_du_bot():
    code = ("import socket,sys,time\ns=socket.socket()\ns.setblocking(False)\n"
            "s.connect_ex(('127.0.0.1',int(sys.argv[1])))\nprint('ok',flush=True)\ntime.sleep(20)")
    srv = socket.socket()                                    # file d'attente pleine : les connexions suivantes restent sans réponse
    srv.bind(("127.0.0.1", 0))
    srv.listen(0)
    port = srv.getsockname()[1]
    fill = [socket.socket() for _ in range(3)]
    for s in fill:
        s.setblocking(False)
        s.connect_ex(("127.0.0.1", port))
    time.sleep(0.2)
    child = None
    try:
        assert ld._net_waits(os.getuid())[0] is False        # seules celles du bot attendent : ignorées
        child = subprocess.Popen([sys.executable, "-c", code, str(port)], stdout=subprocess.PIPE)
        child.stdout.readline()
        assert ld._net_waits(os.getuid())[0] is True
    finally:
        if child:
            child.kill()
        for s in [srv, *fill]:
            s.close()


def test_terminal_absent_mesure_arretee_sans_erreur(tmp_path, monkeypatch):
    monkeypatch.setattr(ld, "GONE_S", 0.2)
    m = LaunchMeter(tmp_path / "d.json", tmp_path / "common", period_s=0.05)
    m.start("1_X", tmp_path, lambda: None).join(10)
    r, = m.since(0)
    assert not r.ok and m.active() == 0
    assert "pas connecté" in ld.report([r]) and "Aucun démarrage complet" in ld.report([r])


def test_verdict_ne_cite_que_ce_qui_est_mesure():
    calme = Launch("1_X", 1, total_s=80, ok=True, wait_cpu_s=2, ws_cpu_s=5, io_s=1, mem_s=0, ntsync_dev=True, ntsync_used=False,
                   gap_s=52, gap_after="<LiveUpdate>")
    txt = "\n".join(ld.verdict([calme]))
    assert "Aucune attente nette" in txt and "52 s, après « &lt;LiveUpdate&gt; »" in txt and "pas utilisé" in txt
    ws = Launch("2_X", 1, total_s=80, ok=True, ws_cpu_s=70, ws_full_s=60, syn_s=30, wait_cpu_s=1)
    found = ld.clues([ws])
    assert [round(c.share, 2) for c in found] == [0.75, 0.38] and "wineserver" in found[0].text
    assert "Rien de mesuré" in ld.report([])


def test_fichier_de_mesures_abime_ou_plus_recent(tmp_path):
    p = tmp_path / "d.json"
    p.write_text("{pas du json")
    assert LaunchMeter(p, tmp_path).since(0) == []
    p.write_text(json.dumps({"lancements": [{"iid": "1_X", "ts": 5, "champ_futur": 1}, "n'importe quoi", {"ts": 1}]}))
    assert [r.iid for r in LaunchMeter(p, tmp_path).since(0)] == ["1_X"]


def test_mesure_arretee_quand_le_terminal_est_arrete_ou_relance(tmp_path):
    """Bot 4.32.0 : avant, la mesure continuait 600 s et suivait le lancement suivant."""
    m = LaunchMeter(tmp_path / "d.json", tmp_path / "common", period_s=0.05)
    p, = _busy()
    try:
        t1 = m.start("1_X", tmp_path, lambda: p.pid)
        time.sleep(0.4)
        t2 = m.start("1_X", tmp_path, lambda: p.pid)                          # relancé : la 1re mesure se termine
        t1.join(5)
        assert not t1.is_alive() and t2.is_alive()
        time.sleep(0.2)
        m.cancel("1_X")
        t2.join(5)
    finally:
        p.kill()
    a, b = m.since(0)
    assert a.stopped and b.stopped and not a.ok and a.waits
    assert "arrêté avant la connexion" in ld.report([a])
