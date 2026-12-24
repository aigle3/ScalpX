"""Bot 4.10.0 : terminaux répartis en plusieurs environnements Wine (« guichets »).

Un préfixe Wine = un seul processus wineserver, qui ne travaille que sur UN processeur : avec 12 terminaux il saturait
(≈ 68 % d'un cœur) et les terminaux faisaient la queue. Chaque groupe a désormais son propre préfixe (et son wineserver) :
    groupe 1 → ~/.wine-g1, groupe 2 → ~/.wine-g2, …   (le préfixe principal ~/.wine garde BASE, MetaEditor et le testeur)

- au plus `group_size` terminaux par groupe (réglage [wine] group_size, 4 par défaut ; 0 = un seul préfixe comme avant) ;
- un nouveau compte va dans le groupe qui en a le moins ; tous pleins → nouveau groupe, jusqu'à un par processeur, puis
  les groupes grandissent également ;
- un compte n'est déplacé que pour quitter le préfixe principal, ou si un processeur porte nettement plus de comptes que les autres ;
- le groupe d'un compte est noté dans son dossier (wine_groupe.txt) ;
- un préfixe de groupe est une COPIE du préfixe principal (mêmes clés de chiffrement Windows : MT5 y retrouve les mots
  de passe qu'il a mémorisés) ; son dossier Common (fichiers d'échange bot ↔ EA) est un lien vers celui du préfixe
  principal : le bot lit et écrit au même endroit pour tous les terminaux.

Bot 4.33.0 : retirés en 4.11.0 (aucun gain), les groupes reviennent avec UNE différence : les terminaux d'un groupe ET son
wineserver sont attachés au MÊME processeur (l'affinité n'existait pas en 4.10.0). Mesuré sur un VPS à 6 cœurs, compte démo :
connexion en 23-52 s sur le même processeur, 55-73 s tout libre, 76-90 s terminal attaché et wineserver libre.
Bot 4.35.0 : serveur neuf → répartition d'office dès le premier compte ; processeurs ajoutés au serveur → comptes rééquilibrés.
État gardé dans la base (clé wine_groups) : « » = un seul environnement, « essai » = 4 comptes, « tous » = tous les comptes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger(__name__)
GROUP_FILE = "wine_groupe.txt"
_LOCK: asyncio.Lock | None = None
TRIES = 3                                # essais au plus (un redémarrage du bot pendant l'essai l'interrompt)
GAIN = 0.7                               # étendu à tous si la durée tombe à 70 % ou moins
GROUP = 4                                # terminaux par environnement (et par processeur)
MODE_KEY, TRIAL_KEY = "wine_groups", "wine_essai"
FAILED: set[str] = set()                 # pas connectés dans un groupe, remis dans le principal : pas réessayés avant le prochain démarrage du bot
FREE_GB = 3.0                            # place à laisser sur le disque après la copie d'un environnement


def mode(db) -> str:
    get = getattr(db, "meta_get", None)
    return get(MODE_KEY) if get else ""


def size(cfg, db) -> int:
    """Terminaux par groupe pour TOUS les comptes (0 = pas de groupes ; l'essai ne concerne que ses 4 comptes)."""
    return int(getattr(cfg.wine, "group_size", 0) or 0) or (GROUP if mode(db) == "tous" else 0)


def core_of(n: int, ncpu: int | None = None) -> int:
    """Processeur du groupe n : celui de ses terminaux et de son wineserver."""
    return int(n) % (ncpu or os.cpu_count() or 1)


def active_group(folder: Path, main: Path) -> int:
    """Groupe réellement utilisé par ce terminal (0 = principal, ou environnement du groupe pas prêt)."""
    n = group_of(folder)
    return n if n > 0 and prefix_ready(group_prefix(main, n)) else 0


def _lock() -> asyncio.Lock:
    global _LOCK
    if _LOCK is None:
        _LOCK = asyncio.Lock()
    return _LOCK


def group_prefix(main: Path, n: int) -> Path:
    main = Path(main)
    return main.with_name(f"{main.name}-g{int(n)}")


def group_of(folder: Path) -> int:
    """Groupe noté dans le dossier du terminal (0 = préfixe principal)."""
    try:
        return max(0, int((Path(folder) / GROUP_FILE).read_text(encoding="utf-8").strip() or 0))
    except (OSError, ValueError):
        return 0


def set_group(folder: Path, n: int) -> None:
    p = Path(folder) / GROUP_FILE
    if n <= 0:
        p.unlink(missing_ok=True)
        return
    tmp = p.with_suffix(".tmp")
    tmp.write_text(str(int(n)), encoding="utf-8")
    tmp.replace(p)


def prefix_ready(pre: Path) -> bool:
    return (Path(pre) / "system.reg").is_file() and (Path(pre) / "drive_c").is_dir()


def prefix_for(folder: Path, main: Path) -> Path:
    """Préfixe Wine d'un terminal : celui de son groupe s'il est prêt, sinon le principal."""
    n = group_of(folder)
    if n > 0:
        pre = group_prefix(main, n)
        if prefix_ready(pre):
            return pre
    return Path(main)


def common_dir(prefix: Path, user: str | None = None) -> Path:
    user = user or os.environ.get("USER") or os.environ.get("LOGNAME") or "scalpx"
    return Path(prefix) / "drive_c" / "users" / user / "AppData" / "Roaming" / "MetaQuotes" / "Terminal" / "Common"


def ensure_prefix(main: Path, n: int, user: str | None = None) -> Path:
    """Préfixe du groupe n (copié du principal s'il n'existe pas). Bloquant : à appeler hors de la boucle du bot."""
    main = Path(main)
    dst = group_prefix(main, n)
    if prefix_ready(dst):
        _link_common(main, dst, user)
        return dst
    if not prefix_ready(main):
        raise RuntimeError(f"préfixe principal introuvable : {main}")
    tmp = dst.with_name(dst.name + ".copie")
    shutil.rmtree(tmp, ignore_errors=True)
    src_common = common_dir(main, user).resolve()
    need, free = _tree_size(main) / 2**30, shutil.disk_usage(main.parent).free / 2**30
    if free < need + FREE_GB:
        raise RuntimeError(f"disque trop plein pour un environnement Wine de plus ({need:.1f} Go à copier, {free:.1f} Go libres)")

    def ignore(d: str, names: list[str]) -> list[str]:
        out = []
        for nm in names:
            full = Path(d) / nm
            if full == src_common or (nm == "Temp" and "users" in Path(d).parts):
                out.append(nm)                             # Common : remplacé par un lien ; Temp : inutile
        return out

    t0 = time.monotonic()
    shutil.copytree(main, tmp, symlinks=True, ignore=ignore)
    # liens absolus vers le préfixe principal (dosdevices…) : repointés vers la copie
    for p in tmp.rglob("*"):
        try:
            if p.is_symlink():
                target = os.readlink(p)
                if target.startswith(str(main) + "/") or target == str(main):
                    p.unlink()
                    p.symlink_to(str(tmp) + target[len(str(main)):])
        except OSError:
            continue
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    tmp.rename(dst)
    # les liens repointés vers « .copie » → vers le nom final
    for p in dst.rglob("*"):
        try:
            if p.is_symlink() and os.readlink(p).startswith(str(tmp)):
                t = os.readlink(p)
                p.unlink()
                p.symlink_to(str(dst) + t[len(str(tmp)):])
        except OSError:
            continue
    _link_common(main, dst, user)
    log.warning("environnement Wine n°%d créé (%s) en %.0f s", n, dst, time.monotonic() - t0)
    return dst


def _tree_size(root: Path) -> int:
    total = 0
    for d, _, names in os.walk(root):
        for nm in names:
            try:
                total += os.lstat(os.path.join(d, nm)).st_blocks * 512
            except OSError:
                continue
    return total


def _link_common(main: Path, dst: Path, user: str | None = None) -> None:
    """Common du groupe = lien vers Common du principal (échanges bot ↔ EA au même endroit)."""
    src = common_dir(main, user)
    src.mkdir(parents=True, exist_ok=True)
    link = common_dir(dst, user)
    if link.is_symlink() and Path(os.readlink(link)) == src:
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.is_file():
        link.unlink()
    elif link.is_dir():
        shutil.rmtree(link, ignore_errors=True)
    link.symlink_to(src, target_is_directory=True)


def counts(folders: list[Path]) -> dict[int, int]:
    """Nombre de terminaux par groupe (≥ 1) parmi ces dossiers."""
    out: dict[int, int] = {}
    for f in folders:
        n = group_of(f)
        if n > 0:
            out[n] = out.get(n, 0) + 1
    return out


def choose(cnt: dict[int, int], size: int, existing: set[int] | None = None, max_groups: int = 0) -> int:
    """Groupe pour un nouveau terminal : le moins rempli parmi ceux qui ont de la place, sinon le premier numéro libre.
    Ex. taille 4 : 27 comptes → 7 groupes (6 × 4 + 3) ; 31 → 8 (7 × 4 + 3).
    Bot 4.34.3 : max_groups (nombre de processeurs) : au-delà, un groupe de plus partagerait un processeur déjà pris et le
    chargerait seul ; les groupes grandissent donc également. Ex. 6 processeurs : 24 → 6 × 4, 30 → 6 × 5, 48 → 6 × 8."""
    groups = set(cnt) | set(existing or ())
    room = [g for g in groups if cnt.get(g, 0) < size]
    if room:
        return min(room, key=lambda g: (cnt.get(g, 0), g))
    if max_groups and len(groups) >= max_groups:
        load = [0] * max_groups                            # comptes par processeur (serveur réduit : deux groupes sur le même)
        for g, c in cnt.items():
            load[core_of(g, max_groups)] += c
        return min(groups, key=lambda g: (load[core_of(g, max_groups)], cnt.get(g, 0), g))
    n = 1
    while n in groups:
        n += 1
    return n


def existing_groups(main: Path) -> set[int]:
    main = Path(main)
    out = set()
    for p in main.parent.glob(f"{main.name}-g*"):
        tail = p.name[len(main.name) + 2:]
        if tail.isdigit() and prefix_ready(p):
            out.add(int(tail))
    return out


async def assign(cfg, db, folder: Path, exclude_id: str = "", say=None, limit: int = 0, move: bool = False) -> int:
    """Place un terminal (pas encore lancé) dans un groupe ; crée l'environnement si besoin. 0 = groupes désactivés.
    Un terminal qui a déjà un groupe le garde, sauf move (rééquilibrage). limit : taille imposée (essai), sinon celle du réglage."""
    per = limit or size(cfg, db)
    if per <= 0:
        return 0
    cur = group_of(folder)
    main = cfg.wine.options().prefix_path()
    if not prefix_ready(main):                             # pas de Wine ici (tests, Windows…) : rien à répartir
        return 0
    async with _lock():
        if cur > 0 and not move:
            await asyncio.to_thread(ensure_prefix, main, cur)
            return cur
        folders = [Path(i.folder) for i in db.list() if Path(i.folder) != Path(folder) and i.id != exclude_id]
        n = choose(counts(folders), per, existing_groups(main), os.cpu_count() or 1)
        if say and not prefix_ready(group_prefix(main, n)):
            await say(f"🍷 Préparation de l'environnement Wine n°{n} (1 à 3 min, une seule fois)…")
        await asyncio.to_thread(ensure_prefix, main, n)
        set_group(folder, n)
        return n


def summary(cfg, db) -> str:
    """« 3 environnements : 4 · 4 · 4 » (+ comptes encore dans le principal)."""
    per = size(cfg, db)
    if per <= 0:
        return ""
    folders = [Path(i.folder) for i in db.list()]
    cnt = counts(folders)
    rest = len(folders) - sum(cnt.values())
    if not cnt:
        return f"🍷 Wine : un seul environnement ({len(folders)} terminal(aux)) · répartition par {per} à venir"
    parts = " · ".join(str(cnt[g]) for g in sorted(cnt))
    return (f"🍷 Wine : {len(cnt)} environnement(s) ({parts})"
            + (f" · {rest} encore dans le principal" if rest else ""))


def adopt_fresh(cfg, db) -> bool:
    """Bot 4.35.0 : serveur neuf (aucun compte, jamais essayé) → répartition d'office, sans essai : gain mesuré le 24/12
    (démarrage 200 s → 31 s à 24 comptes), et chaque compte est créé directement à sa place, même par lot de 50."""
    if (not getattr(cfg.wine, "auto_groups", False) or size(cfg, db) > 0 or mode(db) or trial(db)
            or (os.cpu_count() or 1) < 2 or db.list()):   # historique restauré (comptes archivés) : ne compte pas
        return False
    db.meta_set(MODE_KEY, "tous")
    log.info("serveur neuf : terminaux répartis par processeur dès le premier compte")
    return True


def spread(ctx, ncpu: int | None = None) -> list:
    """Bot 4.35.0 : comptes à déplacer quand un processeur en porte nettement plus que les autres (serveur passé à plus de
    processeurs, plusieurs comptes supprimés du même groupe). Écart d'un seul compte : toléré, rien n'est redémarré."""
    from core import weekend as wk
    from storage.db import DEMARRE
    per = size(ctx.cfg, ctx.db)
    if per <= 0 or wk.active(ctx.db) or FAILED:            # un déplacement raté : on n'insiste pas (prochain démarrage du bot)
        return []
    ncpu = ncpu or os.cpu_count() or 1
    by: dict[int, list] = {}
    insts = [i for i in ctx.db.list() if group_of(Path(i.folder)) > 0]
    for i in insts:
        by.setdefault(core_of(group_of(Path(i.folder)), ncpu), []).append(i)
    fair = max(per, -(-len(insts) // ncpu))
    out: list = []
    if max(map(len, by.values()), default=0) <= fair + 1:
        return out
    for here in by.values():
        movable = [i for i in here if i.desired_state == DEMARRE and ctx.mgr.is_running(i)]
        movable.sort(key=lambda i: getattr(ctx.status.read(i.id), "positions", 0) or 0)     # sans position d'abord
        out += movable[:max(0, len(here) - fair)]
    return out


def pending(ctx) -> list:
    """Comptes à placer dans un groupe (ceux qui n'ont pas pu s'y connecter ne sont pas réessayés en boucle)."""
    return [i for i in ctx.db.list() if group_of(Path(i.folder)) == 0 and ctx.mgr.folder_ok(i)
            and i.desired_state != "EN_CREATION" and i.id not in FAILED]


@contextmanager
def _moving(mgr, iid: str):
    """Compte en cours de déplacement : la surveillance ne le relance pas entre son arrêt et son lancement."""
    s = getattr(mgr, "moving", set())
    s.add(iid)
    try:
        yield
    finally:
        s.discard(iid)


async def rebalance(ctx, say=None, wait_s: float = 900.0) -> list[str]:
    """Répartition initiale : chaque compte encore dans le préfixe principal passe dans un groupe, UN PAR UN (arrêt propre,
    relance dans son environnement, attente de l'EA connecté). Échec → remis dans le principal et relancé.
    Renvoie les lignes du compte rendu."""
    from storage.db import DEMARRE, MAINTENANCE
    cfg, db, mgr, status = ctx.cfg, ctx.db, ctx.mgr, ctx.status
    if size(cfg, db) <= 0:
        return []
    todo = pending(ctx)
    n_new = len(todo)
    todo += spread(ctx)
    report: list[str] = []
    for k, inst in enumerate(todo, 1):
        back = group_of(Path(inst.folder))                 # 0 = environnement principal ; > 0 : rééquilibrage
        running = mgr.is_running(inst)
        want_run = running or inst.desired_state in (DEMARRE, MAINTENANCE)
        if say:
            await say(f"🍷 Répartition des terminaux : {k}/{len(todo)} · {inst.label}…")
        try:
            n = await assign(cfg, db, Path(inst.folder), inst.id, say, move=k > n_new)   # environnement prêt AVANT l'arrêt du terminal
        except Exception as exc:
            log.exception("répartition %s", inst.id)
            FAILED.add(inst.id)
            report.append(f"❌ {inst.label} : {exc}")
            continue
        if not running:
            if want_run and not mgr.is_running(inst):
                mgr.launch(inst)
            report.append(f"✅ {inst.label} → n°{n}" + ("" if want_run else " (arrêté)"))
            continue
        with _moving(mgr, inst.id):
            r = await mgr.stop(inst, force=False, set_desired=None)
            if r == "attente_cloture":
                report.append(f"⏳ {inst.label} : clôture au seuil d'arrêt en cours, passera dans le n°{n} à sa prochaine relance")
                continue
            if not mgr.is_running(inst):
                mgr.launch(inst)
        if await _connected(status, inst.id, wait_s):
            report.append(f"✅ {inst.label} → n°{n}")
            continue
        # échec : retour à sa place d'avant
        log.warning("répartition : %s ne se connecte pas dans l'environnement %d : retour au n°%d", inst.id, n, back)
        FAILED.add(inst.id)
        set_group(Path(inst.folder), back)
        await mgr.stop(inst, force=True, set_desired=None)
        if not mgr.is_running(inst):
            mgr.launch(inst)
        report.append(f"↩️ {inst.label} : pas connecté dans le n°{n}, remis " + (f"dans le n°{back}" if back else "dans le principal"))
        if back:                                           # rééquilibrage : confort seulement, arrêté au premier échec
            break
    return report


async def _connected(status, iid: str, wait_s: float) -> bool:
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        st = status.read(iid)
        if st is not None and st.connecte and st.age_s() < 60:
            return True
        await asyncio.sleep(3)
    return False


def leftovers(cfg, db) -> tuple[list, list[Path]]:
    """Bot 4.11.0 (groupes désactivés) : comptes encore dans un environnement de groupe, environnements de groupe présents."""
    main = cfg.wine.options().prefix_path()
    insts = [i for i in db.list(include_archived=True) if group_of(Path(i.folder)) > 0]
    pres = [group_prefix(main, n) for n in sorted(existing_groups(main))]
    pres += [p for p in Path(main).parent.glob(f"{Path(main).name}-g*.copie")]
    return insts, pres


async def regroup(ctx, say=None, wait_s: float = 600.0) -> list[str]:
    """Bot 4.11.0 : retour à UN seul environnement Wine (groupes désactivés) : chaque compte d'un groupe est relancé dans
    le préfixe principal, un par un ; puis les environnements de groupe vides sont supprimés (place disque rendue)."""
    from storage.db import ARCHIVE, DEMARRE, MAINTENANCE
    cfg, db, mgr, status = ctx.cfg, ctx.db, ctx.mgr, ctx.status
    insts, _ = leftovers(cfg, db)
    report: list[str] = []
    for k, inst in enumerate(insts, 1):
        if inst.desired_state == ARCHIVE or not Path(inst.folder).is_dir():
            set_group(Path(inst.folder), 0) if Path(inst.folder).is_dir() else None
            continue
        if say:
            await say(f"🍷 Retour à un seul environnement Wine : {k}/{len(insts)} · {inst.label}…")
        running = mgr.is_running(inst)
        want_run = running or inst.desired_state in (DEMARRE, MAINTENANCE)
        if running:
            r = await mgr.stop(inst, force=False, set_desired=None)
            if r == "attente_cloture":                       # réessayé au prochain passage (5 min) ; son environnement reste
                report.append(f"⏳ {inst.label} : clôture au seuil d'arrêt en cours, déplacé au prochain passage")
                continue
        set_group(Path(inst.folder), 0)
        if want_run:
            if not mgr.is_running(inst):
                mgr.launch(inst)
            ok = await _connected(status, inst.id, wait_s)
            report.append(("✅ " if ok else "⚠️ ") + f"{inst.label}" + ("" if ok else " : pas encore reconnecté"))
        else:
            report.append(f"✅ {inst.label} (arrêté)")
    # environnements de groupe : supprimés quand plus aucun compte ne s'en sert
    await asyncio.sleep(20)                                  # leurs wineservers s'arrêtent seuls une fois vides
    main = cfg.wine.options().prefix_path()
    used = {group_of(Path(i.folder)) for i in db.list(include_archived=True)}
    freed = 0
    for n in sorted(existing_groups(main)):
        if n in used:
            continue
        pre = group_prefix(main, n)
        await asyncio.to_thread(shutil.rmtree, pre, True)
        freed += 1
    for p in Path(main).parent.glob(f"{Path(main).name}-g*.copie"):
        await asyncio.to_thread(shutil.rmtree, p, True)
    if freed:
        report.append(f"🗑 {freed} environnement(s) Wine supprimé(s) (place disque rendue)")
    return report


# ---------------------------------------------------------------- essai sur 4 comptes (Bot 4.33.0)
def trial(db) -> dict:
    """Dernier essai : {"comptes": {id: {"avant": s, "groupe": s}}, "fini": bool, "erreur": str}."""
    try:
        return json.loads(db.meta_get(TRIAL_KEY) or "{}")
    except ValueError:
        return {}


def trial_accounts(ctx, n: int = GROUP) -> list:
    """Comptes de l'essai : connectés, hors clôture au seuil ; ceux qui ont le moins de positions d'abord, puis par numéro."""
    from storage.db import DEMARRE
    out = []
    for i in ctx.db.list():
        st = ctx.status.read(i.id)
        if (i.desired_state == DEMARRE and group_of(Path(i.folder)) == 0 and st is not None and st.connecte
                and not st.phase_cloture500 and ctx.mgr.is_running(i)):
            out.append((st.positions, i.login, i))
    return [i for *_, i in sorted(out, key=lambda x: x[:2])[:n]]


async def _timed_restart(ctx, inst, wait_s: float) -> float | None:
    """Redémarre un compte ; secondes entre le lancement et le compte connecté (None : pas connecté ou pas redémarré)."""
    with _moving(ctx.mgr, inst.id):
        if await ctx.mgr.stop(inst, force=False, set_desired=None) == "attente_cloture":
            return None
        if not ctx.mgr.is_running(inst):
            ctx.mgr.launch(inst)
    t0 = ctx.mgr.launched_at.get(inst.id, time.time())
    return round(time.time() - t0, 1) if await _connected(ctx.status, inst.id, wait_s) else None


async def run_trial(ctx, say, wait_s: float = 900.0) -> dict:
    """Même compte, mesuré avant puis à son passage dans le groupe : 2 redémarrages par compte.
    Un par un : un seul terminal démarre à la fois, avant comme après. Un compte qui ne se connecte pas revient au principal."""
    db = ctx.db
    insts = trial_accounts(ctx)
    res: dict = {"comptes": {i.id: {} for i in insts}, "fini": False, "erreur": "", "n": trial(db).get("n", 0) + 1}

    def save() -> None:
        db.meta_set(TRIAL_KEY, json.dumps(res))
    if len(insts) < 2:
        res.update(fini=True, erreur="il faut au moins 2 comptes connectés")
        save()
        return res
    db.meta_set(MODE_KEY, "essai")
    save()
    try:
        await say("🍷 <b>Essai</b> : préparation de l'environnement Wine (1 à 3 min)…")
        main = ctx.cfg.wine.options().prefix_path()
        g = choose(counts([Path(i.folder) for i in db.list()]), GROUP, set())
        await asyncio.to_thread(ensure_prefix, main, g)      # avant tout arrêt : un disque plein n'arrête aucun compte
        for k, i in enumerate(insts, 1):
            await say(f"🍷 <b>Essai 1/2</b> · temps actuel : {i.label} ({k}/{len(insts)})…")
            res["comptes"][i.id]["avant"] = await _timed_restart(ctx, i, wait_s)
            save()
        for k, i in enumerate(insts, 1):
            await say(f"🍷 <b>Essai 2/2</b> · dans le groupe : {i.label} ({k}/{len(insts)})…")
            set_group(Path(i.folder), g)
            t = res["comptes"][i.id]["groupe"] = await _timed_restart(ctx, i, wait_s)
            if t is None:
                await _back(ctx, i)
                res["comptes"][i.id]["echec"] = True
            save()
        res["attache"] = await asyncio.to_thread(server_pinned, group_prefix(main, g), core_of(g))
    except Exception as exc:
        log.exception("essai des groupes")
        res["erreur"] = str(exc)
    res["fini"] = True
    save()
    log.info("essai des groupes : %s", res)
    return res


def server_pinned(prefix: Path, core: int) -> bool | None:
    """Le wineserver du groupe est-il bien sur le processeur du groupe ? None : introuvable."""
    from .procs import own_procs, wineserver_of
    for p in own_procs("name"):
        if (p.info.get("name") or "").lower() == "wineserver" and wineserver_of(p, prefix):
            try:
                return os.sched_getaffinity(p.pid) == {core}
            except OSError:
                return None
    return None


async def _back(ctx, inst) -> None:
    log.warning("essai : %s ne se connecte pas dans son groupe : retour au principal", inst.id)
    set_group(Path(inst.folder), 0)
    await ctx.mgr.stop(inst, force=True, set_desired=None)
    if not ctx.mgr.is_running(inst):
        ctx.mgr.launch(inst)


def trial_gain(res: dict) -> tuple[float, float] | None:
    """(médiane avant, médiane dans le groupe) des comptes mesurés des deux côtés."""
    from statistics import median
    both = [(c["avant"], c["groupe"]) for c in res.get("comptes", {}).values() if c.get("avant") and c.get("groupe")]
    return (median(a for a, _ in both), median(b for _, b in both)) if len(both) >= 2 else None


_waiting = ""                            # dernière raison d'attente écrite au journal


def ready_for_trial(ctx) -> bool:
    """Essai à lancer maintenant ? Sinon la raison est écrite au journal (une fois par raison)."""
    global _waiting
    why = _why_not(ctx)
    if why != _waiting:
        _waiting = why
        log.info("essai des groupes : %s", f"en attente ({why})" if why else "conditions réunies, il commence")
    return not why


def _why_not(ctx) -> str:
    """Pas encore fait, serveur au calme (aucun terminal en chargement, presque tous connectés). "" = prêt."""
    from core import weekend as wk
    from storage.db import DEMARRE
    cfg, db = ctx.cfg, ctx.db
    if not getattr(cfg.wine, "auto_groups", False) or size(cfg, db) > 0 or wk.active(db):
        return "désactivé, déjà appliqué à tous ou week-end"
    res = trial(db)
    if res and "n" not in res and mode(db) == "":          # Bot 4.34.2 : essai de la 4.33.0 (bouton) resté sans suite : ne compte pas
        res = {}
    if res.get("fini") or res.get("n", 0) >= TRIES:
        if mode(db) == "essai":                            # interrompu trop souvent : tout le monde revient au principal
            db.meta_set(MODE_KEY, "")
        return "déjà fait"
    if mode(db) == "essai":                                # interrompu : retour au principal d'abord (même passage que d'habitude)
        db.meta_set(MODE_KEY, "")
        return "essai interrompu, retour à l'environnement principal d'abord"
    if any(leftovers(cfg, db)):
        return "un ancien environnement de groupe est encore là"
    if not prefix_ready(cfg.wine.options().prefix_path()):
        return "environnement Wine principal introuvable"
    # Bot 4.34.2 : seuls les terminaux en marche comptent (un compte en panne ne bloque plus l'essai pour toujours)
    want = [i for i in db.list() if i.desired_state == DEMARRE and ctx.mgr.is_running(i)]
    sts = [ctx.status.read(i.id) for i in want]
    load = sum(st is None for st in sts)
    if load or (ctx.watchdog is not None and ctx.watchdog._queue):
        return "des terminaux chargent encore"
    online = sum(st.connecte and st.age_s() < 60 for st in sts)
    return "" if online >= GROUP and online >= 0.8 * len(want) else "trop peu de comptes connectés"


def decide(ctx) -> str:
    """Après l'essai : étendre à tous si le gain est réel, sinon revenir. Renvoie le compte rendu pour Telegram."""
    from html import escape
    db, res = ctx.db, trial(ctx.db)
    names = {i.id: i.label for i in db.list(include_archived=True)}
    f = lambda v: f"{v:.0f} s" if v else "?"                                                  # noqa: E731
    lines = ["🍷 <b>Terminaux et processeurs</b> : essai sur " + str(len(res.get("comptes", {}))) + " comptes", ""]
    for iid, c in res.get("comptes", {}).items():
        lines.append(f"{escape(names.get(iid, iid))} : {f(c.get('avant'))} → "
                     + ("pas connecté, remis comme avant" if c.get("echec") else f(c.get("groupe"))))
    gain = trial_gain(res)
    bad = any(c.get("echec") or not c.get("groupe") for c in res.get("comptes", {}).values())
    ok = bool(gain and gain[1] <= GAIN * gain[0] and not bad and res.get("attache") is True and not res.get("erreur"))
    if gain:
        lines.append(f"Démarrage médian : <b>{gain[0]:.0f} s → {gain[1]:.0f} s</b>")
    if res.get("erreur"):
        lines.append("⚠️ " + escape(res["erreur"]))
    if res.get("comptes") and res.get("attache") is not True:
        lines.append("⚠️ Le moteur Wine du groupe n'était pas sur le bon processeur : essai non valable.")
    db.meta_set(MODE_KEY, "tous" if ok else "")
    lines += ["", "✅ Gain confirmé : les autres comptes suivent, un par un. Rien à faire." if ok else
              "↩️ Gain insuffisant ou compte en échec : tout reste comme avant. Rien à faire."]
    return "\n".join(lines)
