"""Bot 4.28.0 : cause des redémarrages (arrêt demandé, arrêt par le système / Ubuntu, arrêt brutal) et message unique."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace

from core import run_state as rs

APT = """Start-Date: 2026-12-18  06:42:05
Commandline: /usr/bin/unattended-upgrade
Upgrade: python3.14:amd64 (3.14.1-1, 3.14.2-1), libpython3.14-stdlib:amd64 (3.14.1-1, 3.14.2-1)
End-Date: 2026-12-18  06:42:40

Start-Date: 2026-12-10  06:30:00
Upgrade: curl:amd64 (8.1, 8.2)
End-Date: 2026-12-10  06:30:10
"""


def test_cycle_d_etats(tmp_path):
    assert rs.demarrage(tmp_path) is None                                   # premier démarrage
    rs.arret(tmp_path, "signal")
    prev = rs.demarrage(tmp_path)
    assert prev["etat"] == "arrete" and prev["cause"] == "signal" and rs.precedent() is prev
    prev = rs.demarrage(tmp_path)                                           # le précédent n'a jamais noté son arrêt
    assert prev["etat"] == "en_cours"
    assert "brutal" in rs.cause(prev)
    assert rs.cause({"etat": "arrete", "cause": "demande"}) == ""


def test_cause_mises_a_jour_ubuntu(tmp_path):
    log = tmp_path / "history.log"
    log.write_text(APT, encoding="utf-8")
    fin = datetime(2026, 12, 18, 6, 44, 40).timestamp()
    assert rs.maj_apt(fin - 900, fin + 120, log) == ["python3.14", "libpython3.14-stdlib"]
    c = rs.cause({"etat": "arrete", "cause": "signal", "fin": fin}, log=log)
    assert "mises à jour automatiques" in c and "python3.14" in c
    autre = rs.cause({"etat": "arrete", "cause": "signal", "fin": fin + 86400}, log=log)
    assert "arrêté par le système" in autre
    assert rs.maj_apt(0, 1, tmp_path / "absent.log") == []


def test_un_seul_message_pour_des_demarrages_rapproches(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    try:
        import telegram  # noqa: F401
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "stubs"))
    from bot import app as botapp
    from bot.ui import EditResult

    class Db(dict):
        def meta_get(self, k): return self.get(k, "")
        def meta_set(self, k, v): self[k] = v

    sent, edits = [], []

    class Sender:
        async def reply_menu(self, chat, text):
            sent.append(text)
            return 100 + len(sent)

        async def edit(self, chat, mid, text, kb):
            edits.append((mid, text))
            return EditResult.OK

    s = SimpleNamespace(ctx=SimpleNamespace(db=Db()), sender=Sender(), chat_id=1)
    monkeypatch.setattr(rs, "_PRECEDENT", {"etat": "arrete", "cause": "signal", "fin": time.time()})
    monkeypatch.setattr(rs, "APT_LOG", tmp_path / "absent.log")
    t = time.time()
    for i in range(3):
        asyncio.run(botapp.annonce_demarrage(s, 0, now=t + 20 * i))
    assert len(sent) == 1 and len(edits) == 2                               # 1 message, puis mis à jour
    assert "3 démarrages" in edits[-1][1] and "arrêté par le système" in edits[-1][1]
    asyncio.run(botapp.annonce_demarrage(s, 0, now=t + 3600))               # bien plus tard : nouveau message
    assert len(sent) == 2 and json.loads(s.ctx.db["start_msg"])["n"] == 1
