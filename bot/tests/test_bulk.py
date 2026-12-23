"""Bot 3.20.0 : 📄 création de plusieurs comptes depuis un fichier texte."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS

from bot import bulk


def test_lecture_du_fichier():
    rows, errors = bulk.parse("# mes comptes\n\n11110005:mdp:avec:deux:RoboForex-Pro\r\n11110006:abc:RoboForex-ECN\n"
                              "abc:x:Srv\n11110007:x\n11110005:autre:RoboForex-Pro\n11110008::RoboForex-Pro\n")
    assert [(r.login, r.password, r.server) for r in rows] == [("11110005", "mdp:avec:deux", "RoboForex-Pro"),
                                                            ("11110006", "abc", "RoboForex-ECN")]
    assert len(errors) == 4 and not any("mdp" in e or "autre" in e for e in errors)      # jamais de mot de passe
    assert "ligne 5" in errors[0] and "double" in errors[2]


def test_comptes_existants_ignores_et_resume_sans_mot_de_passe():
    rows, errors = bulk.parse("1001:secret1:Srv-A\n1002:secret2:Srv-A\n")
    b = bulk.new_batch(rows, errors, lambda iid: iid.startswith("1001"))
    assert [r.login for r in b.rows] == ["1002"] and b.skipped and "secret" not in bulk.summary(b)


def test_creation_en_parallele_limitee_puis_mots_de_passe_oublies():
    rows, _ = bulk.parse("\n".join(f"{1000 + i}:pw{i}:Srv-A" for i in range(5)))
    b = bulk.new_batch(rows, [], lambda iid: False)
    live, peak, seen, texts = [0], [0], [], []

    async def create(login, pw, server, progress):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        seen.append(pw)
        await progress("🚀 connexion…")
        await asyncio.sleep(0.02)
        live[0] -= 1
        ok = login != "1003"
        return NS(ok=ok, iid=f"{login}_{server}", message="L'EA s'est chargé mais le compte n'est pas connecté")

    async def after_ok(iid):
        return "💾 preset ⭐ Martin appliqué"

    async def edit(t):
        texts.append(t)

    asyncio.run(bulk.run(b, 2, create, after_ok, edit, tick_s=0.001))
    assert peak[0] == 2 and sorted(seen) == [f"pw{i}" for i in range(5)]
    assert [r.login for r in b.rows if r.password] == ["1003"]                   # Bot 4.30.0 : l'échec seul reste réessayable
    assert "4 connecté(s), 1 échec(s)" in texts[-1] and "preset" in texts[-1] and not any("pw" in t for t in texts)


def test_echecs_gardes_en_memoire_puis_nouvel_essai():
    """Bot 4.30.0 : seuls les échecs gardent leur mot de passe (mémoire), repris dans un nouveau lot, puis oubliés."""
    rows, _ = bulk.parse("1001:pwA:Srv\n1002:pwB:Srv\n1003:pwC:Srv\n")
    b = bulk.new_batch(rows, [], lambda iid: False)
    texts = []

    async def create(login, pw, server, progress):
        if login == "1003":
            return NS(ok=True, iid="x", message="", positions=1, orders=7, timing="60 s avant connexion")
        return NS(ok=login == "1001", iid=login, message="Délai de 300 s dépassé", timing="")

    async def after_ok(iid):
        return ""

    async def edit(t):
        texts.append(t)

    asyncio.run(bulk.run(b, 2, create, after_ok, edit, tick_s=0.001))
    assert [r.password for r in b.rows] == ["", "pwB", ""] and "pwB" not in repr(b) + texts[-1]
    assert "2 connecté(s), 1 échec(s)" in texts[-1] and "avait déjà 1 position(s), 7 ordre(s)" in texts[-1] and "60 s avant connexion" in texts[-1]
    n = bulk.retry_batch(b)
    assert [(r.login, r.password) for r in n.rows] == [("1002", "pwB")] and n.token != b.token
    assert b.failed() == [] and all(not r.password for r in b.rows)


def test_suivi_jamais_plus_long_qu_un_message_telegram():
    rows, _ = bulk.parse("\n".join(f"{10000000 + i}:p:RoboForex-Pro" for i in range(60)))
    b = bulk.new_batch(rows, [], lambda iid: False)
    for r in b.rows:
        r.ok, r.state = False, "❌ " + "x" * 190
    assert len(bulk.progress_text(b, True)) < 4096
