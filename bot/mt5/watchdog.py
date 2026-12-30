"""Watchdog : relance les instances DEMARRE dont le processus a disparu (3 tentatives par heure max)."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from typing import Awaitable, Callable

from core.config import Config
from core.health import diagnose
from core.status import StatusReader
from storage.db import ARRETE, DEMARRE, MAINTENANCE, Database
from .manager import InstanceManager

log = logging.getLogger(__name__)
Alert = Callable[[str, str, str, int], Awaitable[None]]      # (iid, kind, texte, priorité)


def journal_tail(folder: str, lines: int = 6, width: int = 160) -> str:
    """Bot 4.14.4 (texte brut en 4.14.6 : les alertes sont échappées) : dernières lignes du jour du journal de l'EA et du terminal (UTF-16 ou UTF-8), pour joindre le diagnostic
    à l'alerte sans commande à taper. Vide si introuvable."""
    from pathlib import Path
    out: list[str] = []
    for title, subs in (("EA", ("MQL5/logs", "MQL5/Logs")), ("Terminal", ("logs", "Logs"))):
        files: set = set()
        for s in subs:
            d = Path(folder) / s
            if d.is_dir():
                files |= {f for f in d.glob("*.log") if f.name[:8].isdigit()}
        if not files:
            continue
        f = max(files, key=lambda x: x.stat().st_mtime)
        try:
            raw = f.read_bytes()[-200_000:]
        except OSError:
            continue
        if raw.count(0) > len(raw) // 4:                 # journal MT5 en UTF-16 LE (BOM) : décodé tel quel (accents gardés)
            raw = raw[len(raw) % 2:]
            txt = raw.decode("utf-16-le", "replace").lstrip("\ufeff")
        else:
            txt = raw.decode("utf-8", "replace")
        tail = [ln.strip()[:width] for ln in txt.splitlines() if ln.strip()][-lines:]
        if tail:
            out.append(f"— {title} —\n" + chr(10).join(tail))
    return "\n".join(out)


class Watchdog:
    STALE_CONFIRM_S = 5.0

    def __init__(self, cfg: Config, db: Database, mgr: InstanceManager, status: StatusReader, alert: Alert) -> None:
        self.cfg, self.db, self.mgr, self.status, self.alert = cfg, db, mgr, status, alert
        self._restarts: dict[str, deque[float]] = defaultdict(deque)
        self._flagged: dict[str, str] = {}               # dernière anomalie notifiée (évite le spam)
        self._muet_since: dict[str, float] = {}
        self._muet_limit: set[str] = set()               # comptes dont la limite de relances a déjà été signalée (cas « muet »)
        self._np_grace: dict[str, float] = {}            # Bot 4.14.0 : relancé pour « sans prix » : pas de nouveau jugement avant
        self._np_flag: dict[str, str] = {}               # « RELANCE » (attend le retour des prix) ou « LIMITE » (signalée)
        self._flat_since: dict[str, float] = {}           # Bot 4.15.0 : compte au seuil d'arrêt sans rien d'ouvert depuis…
        self._probe: dict[str, float] = {}                # compte garé relancé pour vérifier le retrait : heure de relance
        self._queue: list[str] = []                      # Bot 4.34.0 : terminaux à relancer, launch_group à la fois
        self._mem_last = 0.0                             # Bot 4.37.0 : dernier terminal relancé pour rendre de la mémoire
        self._mem_told: dict[str, float] = {}            # message déjà envoyé (un par jour et par sorte)
        self._live_since: dict[tuple, float] = {}        # Bot 4.14.1 : (symbole, serveur) → depuis quand ce flux reçoit des prix

    def _tick_age(self, st, now: float) -> float | None:
        """Secondes depuis le dernier prix reçu par l'EA (EA ≥ 8.1.1), à l'instant `now` ; None si inconnu.
        Bot 4.14.1 : un statut ancien (terminal planté, EA arrêté) ne compte PAS : sa valeur figée ferait croire à des prix."""
        if st is None:
            return None
        age = getattr(st, "tick_age_s", None)
        if not isinstance(age, (int, float)) or isinstance(age, bool) or age < 0:
            return None
        hb = st.age_s(now) if hasattr(st, "age_s") else 0.0
        if hb > self.cfg.timing.heartbeat_stale_s:
            return None
        return float(age) + max(0.0, hb)

    async def _no_price(self, inst, st, others_ok: bool, now: float, live_since: float | None = None) -> bool:
        """Bot 4.14.0 : EA vivant et connecté mais plus aucun prix (24/11 : OnTick plus jamais appelé après une relance,
        aucun trade possible, positions sans TP). Si d'AUTRES comptes reçoivent des prix (marché ouvert, flux OK), le
        terminal est relancé (même limite par heure que les autres relances), puis le retour des prix est confirmé.
        True = terminal relancé à ce passage."""
        limit = self.cfg.timing.sans_prix_restart_s
        age = self._tick_age(st, now)
        if limit <= 0 or age is None or now < self._np_grace.get(inst.id, 0):
            return False
        if age < 60:
            if self._np_flag.pop(inst.id, None):
                await self.alert(inst.id, "RETABLI", f"🟢 {inst.label} : les prix arrivent de nouveau, problème résolu "
                                                     f"(dernier prix il y a {int(age)} s).", 1)
            return False
        if age <= limit or not others_ok or not getattr(st, "connecte", False):
            return False
        # Bot 4.14.1 : réouverture (lundi, fin de la coupure quotidienne) : les comptes ne reçoivent pas leur 1er prix à la même
        # seconde. On ne juge qu'une fois le marché vivant depuis `limit` (sinon relances inutiles des retardataires).
        if live_since is None or now - live_since < limit:
            return False
        if self._np_flag.get(inst.id) == "LIMITE":       # Bot 4.14.1 : limite atteinte : plus de relance tant que les prix ne
            return False                                 # sont pas revenus (pas de nouvelle salve l'heure suivante)
        if self.can_restart(inst.id, now):
            self._restarts[inst.id].append(now)
            n = len(self._restarts[inst.id])
            log.warning("%s : aucun prix depuis %d s : relance (%d/%d cette heure)", inst.label, int(age), n,
                        self.cfg.timing.restarts_per_hour)
            # Bot 4.14.6 : arrêt PROPRE (FERMER_TERMINAL, arrêt forcé seulement après 10 s) : l'EA répond encore ; le diagnostic
            # du 24/11 soupçonne les arrêts forcés à répétition d'un terminal relancé seul dans le Wine partagé
            await self.mgr.restart(inst, force=False)
            self._np_grace[inst.id] = now + limit         # laisse au nouvel EA le temps de recevoir ses premiers prix
            self._np_flag[inst.id] = "RELANCE"
            await self.alert(inst.id, "SANS_PRIX", f"📡 {inst.label} : aucun prix reçu depuis {int(age // 60)} min alors que les "
                                                   f"autres comptes en reçoivent → terminal relancé automatiquement "
                                                   f"({n}/{self.cfg.timing.restarts_per_hour} cette heure). Je confirme ici dès que "
                                                   f"les prix reviennent." + self._diag(inst), 2)
            return True
        if self._np_flag.get(inst.id) != "LIMITE":
            self._np_flag[inst.id] = "LIMITE"
            await self.alert(inst.id, "LIMITE", f"🔴 {inst.label} : toujours aucun prix après {self.cfg.timing.restarts_per_hour} "
                                                f"relances en 1 h : je n'insiste plus. Intervention requise." + self._diag(inst), 2)
        return False

    @staticmethod
    def _diag(inst) -> str:
        try:
            t = journal_tail(inst.folder)
        except Exception:
            return ""
        return ("\n\n🩺 Journal avant relance (à me transmettre tel quel)\n" + t) if t else ""   # texte brut : l'alerte est échappée

    async def _unfreeze(self, inst, muet_for: float, now: float, loading: bool = False) -> None:
        """Terminal vivant mais EA muet depuis `muet_restart_s` : arrêt forcé puis relance (même limite de relances par heure
        que le cas « processus disparu »). Les positions restent chez le broker ; l'EA reprend dès son retour."""
        limit = self.cfg.timing.muet_restart_s
        if limit > 0 and loading:                        # Bot 4.32.0 : l'EA n'a encore rien écrit depuis le lancement
            limit = max(limit, self.cfg.timing.muet_load_s)
        if limit <= 0 or muet_for <= limit:
            return
        if not self._room(time.time()) and not loading:  # Bot 4.34.0 : d'autres chargent : l'arrêter ajouterait un démarrage de plus
            return
        if self.can_restart(inst.id, now):
            self._restarts[inst.id].append(now)
            n = len(self._restarts[inst.id])
            log.warning("%s : EA muet depuis %d s (%s) : arrêt forcé et relance (%d/%d cette heure)", inst.label, int(muet_for),
                        "jamais chargé depuis le lancement" if loading else "statut plus écrit", n, self.cfg.timing.restarts_per_hour)
            await self.mgr.restart(inst, force=True)
            self._muet_since.pop(inst.id, None)          # nouveau départ : l'EA a besoin de temps pour réécrire son statut
            self._flagged.pop(inst.id, None)
            await self.alert(inst.id, "RELANCE", f"🔄 {inst.label} : EA muet depuis {int(muet_for // 60)} min, terminal relancé "
                                                 f"({n}/{self.cfg.timing.restarts_per_hour} cette heure).", 2)
        elif inst.id not in self._muet_limit:
            self._muet_limit.add(inst.id)
            await self.alert(inst.id, "LIMITE", f"🔴 {inst.label} : EA muet, mais {self.cfg.timing.restarts_per_hour} relances en 1 h : "
                                                f"je n'insiste plus. Intervention requise.", 2)

    # ---- Bot 4.37.0 : mémoire. Mesuré le 24/12 (24 terminaux) : + 200 Mo par heure tant que le marché cote, plus rien une fois
    # fermé, jamais rendu. Sans réserve, Linux finirait par tuer un terminal au hasard. Un terminal relancé (≈ 30 s) rend ce qu'il
    # a accumulé ; l'EA reprend sa série et son objectif, les TP restent chez le courtier.
    @staticmethod
    def _ram() -> tuple[float, float]:
        """(Mo disponibles, % du total)"""
        import psutil
        vm = psutil.virtual_memory()
        return vm.available / 2**20, vm.available * 100 / vm.total

    @staticmethod
    def _swap() -> bool:
        """Réserve sur le disque en place (posée par 🔧 Installation système) ?"""
        import psutil
        try:
            return psutil.swap_memory().total > 0
        except Exception:                                # illisible : le plus prudent
            return False

    def _up_since(self, inst) -> float:
        """Heure de lancement du terminal (relue sur le processus si le bot a redémarré depuis ; 0 = inconnue)."""
        at = self.mgr.launched_at.get(inst.id)
        if at:
            return at
        find = getattr(self.mgr.procs, "find", None)
        try:
            return min((p.create_time() for p in find(self.mgr.exe(inst))), default=0.0) if find else 0.0
        except Exception:                                # terminé entre-temps
            return 0.0

    async def _relieve(self, now: float) -> None:
        """Mémoire du serveur presque pleine : relance UN terminal ancien, celui qui a le moins de positions d'abord."""
        t = self.cfg.timing
        if t.mem_free_pct <= 0 or now - self._mem_last < t.mem_every_s:
            return
        free, pct = self._ram()
        # Bot 4.37.1 : sans réserve sur le disque, une pointe de mémoire ferait tuer un terminal par Linux : marge doublée
        floor = t.mem_free_pct * (1 if self._swap() else 2)
        if pct >= floor or self._queue or self.mgr.moving or self._loading(now):
            return
        best = None
        for inst in self.db.list(states=(DEMARRE,)):
            st = self.status.read(inst.id)
            if st is None or not st.connecte or st.age_s(now) > t.heartbeat_stale_s or st.phase_cloture500 or not self.mgr.is_running(inst):
                continue
            since = await asyncio.to_thread(self._up_since, inst)
            if now - since >= t.mem_min_age_s and (best is None or (st.positions, since) < best[0]):
                best = ((st.positions, since), inst)
        kind = "MEMOIRE" if best else "MEMOIRE_BASSE"
        tell = now - self._mem_told.get(kind, 0.0) > 86400
        if tell and (best or pct < floor / 2):
            self._mem_told[kind] = now
            await self.alert("", kind, f"🧠 Mémoire du serveur : {free / 1024:.1f} Go libres ({pct:.0f} %). " + (
                "Je relance les terminaux un par un, au plus un toutes les "
                f"{t.mem_every_s // 60} min, pour en libérer (≈ 30 s chacun, positions et objectifs gardés). Rien à faire." if best else
                "Les terminaux viennent déjà d'être relancés : le serveur est trop petit pour ce nombre de comptes."), 1 if best else 2)
        if best is None:
            return
        self._mem_last = now
        log.warning("mémoire : %.0f Mo libres (%.0f %%) : %s relancé pour en rendre", free, pct, best[1].id)
        await self.mgr.restart(best[1], force=False)

    def can_restart(self, iid: str, now: float | None = None) -> bool:
        """Limite de `restarts_per_hour` relances par heure glissante."""
        now = now if now is not None else time.time()
        q = self._restarts[iid]
        while q and now - q[0] > 3600:
            q.popleft()
        return len(q) < self.cfg.timing.restarts_per_hour

    async def startup_launch(self) -> list[str]:
        """Au démarrage du bot : relance des seules instances DEMARRE (et MAINTENANCE d'un déploiement interrompu : elles
        tradaient avant le redémarrage), mises en file : launch_group à la fois, la suite à chaque passage. Renvoie leur liste."""
        if self.db.meta_get("weekend") == "1":           # Bot 4.21.0 : 🌙 week-end en cours : relance à la fin du week-end
            return []
        await self._renew_wine()
        self._queue = []
        for inst in self.db.list(states=(DEMARRE, MAINTENANCE)):
            if not self.mgr.folder_ok(inst):
                await self.alert(inst.id, "DOSSIER", f"📁 Dossier introuvable pour {inst.label} ({inst.id}) : non recréé automatiquement.", 2)
                continue
            if self.mgr.is_running(inst):
                continue
            self._queue.append(inst.id)
        self._queue = self._by_positions(self._queue)
        queued = list(self._queue)
        await self._drain()
        return queued

    def _by_positions(self, ids: list[str]) -> list[str]:
        """Bot 4.34.1 : comptes avec des positions ou des ordres (dernier statut connu) relancés en premier."""
        def last(iid: str) -> int:
            st = self.status.read(iid)
            return 0 if st is None else -(2 if st.positions else 1 if st.ordres else 0)
        return sorted(ids, key=last)

    async def _renew_wine(self) -> None:
        """Bot 4.34.0 : écran virtuel relancé après Wine → Wine arrêté en entier, terminaux relancés 2 par 2 ensuite."""
        renew, stale = getattr(self.mgr.procs, "renew_wine", None), getattr(self.mgr.procs, "stale_wineservers", None)
        if renew is None or stale is None:
            return
        try:
            # Bot 4.34.1 : un vrai redémarrage de l'écran virtuel ferme tous les terminaux. Plusieurs terminaux en marche = Wine va
            # bien : jamais arrêté. Et le constat doit tenir 5 s.
            if not await asyncio.to_thread(stale):
                return
            await asyncio.sleep(self.STALE_CONFIRM_S)
            if not await asyncio.to_thread(stale):
                return
            alive = sum(self.mgr.is_running(i) for i in self.db.list())
            if alive > 1:
                log.warning("écran virtuel plus récent que Wine, mais %d terminaux en marche : Wine laissé en place", alive)
                return
            n = await asyncio.to_thread(renew)
        except Exception:
            log.exception("remise à neuf de Wine")
            return
        if n:
            log.warning("écran virtuel relancé après Wine : Wine arrêté pour repartir à neuf (%d)", n)
            self._queue = self._by_positions([i.id for i in self.db.list(states=(DEMARRE,))
                                              if self.mgr.folder_ok(i) and not self.mgr.is_running(i)])
            await self.alert("", "WINE", "🍷 L'écran virtuel a redémarré : Wine est remis à neuf, les terminaux reviennent 2 par 2.", 2)

    # ---- Bot 4.34.0 : jamais plus de launch_group terminaux en chargement à cause d'une relance automatique.
    # Mesuré le 24/12 (6 cœurs) : 24 terminaux relancés ensemble après un redémarrage du système → 45 démarrages sur 50
    # n'aboutissaient pas, puis étaient relancés, encore ensemble.
    def _loading(self, now: float) -> int:
        """Terminaux lancés dont l'EA n'a encore rien écrit (au-delà de muet_load_s, un terminal bloqué ne retient plus la file)."""
        lim = self.cfg.timing.muet_load_s or 900
        return sum(1 for i in self.db.list() if now - self.mgr.launched_at.get(i.id, 0.0) < lim
                   and self.mgr.is_running(i) and self.status.read(i.id) is None)

    def _room(self, now: float) -> bool:
        return self._loading(now) < max(1, int(self.cfg.timing.launch_group))

    async def _drain(self) -> None:
        """Lance les premiers de la file tant qu'il reste de la place."""
        while self._queue and self._room(time.time()):
            inst = self.db.get(self._queue.pop(0))
            if inst is None or inst.desired_state not in (DEMARRE, MAINTENANCE) or self.mgr.is_running(inst):
                continue                                 # arrêté, supprimé ou déjà relancé entre-temps
            self.mgr.launch(inst, by_bot=False)          # relance par le watchdog : notifiée (Bot 4.8.5)
            await asyncio.sleep(self.cfg.timing.launch_stagger_s)

    # ---- Bot 4.15.0 : terminal « garé » au seuil d'arrêt (CPU libéré), relancé après le retrait -------------------------------------
    # Bot 4.17.0 : aussi garé quand le capital est insuffisant (solde < seuil de reprise, rien d'ouvert) : 🟧, relancé
    # toutes les park_probe_s pour voir si un dépôt a été fait. meta park = "1" (seuil d'arrêt) ou "low" (capital insuffisant).
    def park_kind(self, iid: str) -> str:
        v = self.db.meta_get("park:" + iid) or ""
        return v if v in ("1", "low") else ""

    def parked(self, iid: str) -> bool:
        return self.park_kind(iid) != ""

    def unpark(self, iid: str) -> None:
        self.db.meta_set("park:" + iid, "")
        self.db.meta_set("parklow:" + iid, "")
        self._probe.pop(iid, None)
        self._flat_since.pop(iid, None)

    def check_parked_now(self) -> int:
        """Bouton « J'ai retiré / déposé » : les terminaux garés sont relancés au prochain passage. Renvoie leur nombre."""
        n = 0
        for inst in self.db.list():
            if self.parked(inst.id) and not self.mgr.is_running(inst):
                self.db.meta_set("parkchk:" + inst.id, "0")
                n += 1
        return n

    async def _park(self, inst, kind: str, now: float) -> bool:
        """Arrêt propre du terminal et marquage « garé ». False si l'arrêt attend une clôture."""
        r = await self.mgr.stop(inst, force=False)
        if r == "attente_cloture" or self.db.held(inst.id):   # Bot 4.38.0 : 🛑 touché pendant la fermeture : arrêté, pas garé
            return False
        self.db.meta_set("park:" + inst.id, kind)
        self.db.meta_set("parkchk:" + inst.id, str(int(now)))
        self._flat_since.pop(inst.id, None)
        self._probe.pop(inst.id, None)
        return True

    async def park_tick(self, now: float | None = None) -> None:
        """seuil d'arrêt atteint, positions et ordres fermés, solde ≥ seuil, stable depuis park_delay_s → arrêt propre du terminal (🅿️).
        Capital insuffisant (solde < seuil de reprise, rien d'ouvert, stable) → arrêt propre aussi (🟧, Bot 4.17.0).
        Garé : relancé toutes les park_probe_s (ou sur bouton) ; l'EA reprend seul si le solde est entre le seuil de reprise
        (inclus) et le seuil d'arrêt → le compte reste lancé (confirmé). Toujours au seuil d'arrêt / toujours sous le minimum → regaré sans message."""
        t = self.cfg.timing
        now = now if now is not None else time.time()
        on500 = bool(getattr(t, "park_at_500", False))
        onlow = bool(getattr(t, "park_low_capital", False))
        if not (on500 or onlow):
            return
        insts = self.db.list()
        # Bot 4.15.2 : une seule vérification automatique à la fois (un démarrage de terminal coûte cher en CPU) ;
        # le bouton (parkchk = 0) les lance toutes sans attendre
        busy = any(i.id in self._probe and self.mgr.is_running(i) for i in insts)
        for inst in insts:
            kind = self.park_kind(inst.id)
            parked = kind != ""
            running = self.mgr.is_running(inst)
            if parked and not running:
                if inst.desired_state != ARRETE:
                    continue                             # maintenance, création… : on ne touche à rien
                if (kind == "1" and not on500) or (kind == "low" and not onlow):
                    continue
                raw = self.db.meta_get("parkchk:" + inst.id, "0") or "0"
                try:
                    last = float(raw)
                except ValueError:
                    last = 0.0
                asked = raw == "0"
                every = getattr(t, "park_low_probe_s", t.park_probe_s) if kind == "low" else t.park_probe_s
                if now - last >= every and (asked or not busy):
                    busy = True
                    self.db.meta_set("parkchk:" + inst.id, str(int(now)))
                    self._probe[inst.id] = now
                    self._flat_since.pop(inst.id, None)
                    self.mgr.start(inst)                 # vérification du retrait / du dépôt
                continue
            if inst.desired_state != DEMARRE or not running:
                self._flat_since.pop(inst.id, None)
                continue
            st = self.status.read(inst.id)
            if st is None or st.age_s(now) > t.heartbeat_stale_s:
                continue
            probe = self._probe.get(inst.id)
            if probe is not None and st.ts < probe:      # statut de l'ancien terminal : attendre le nouvel EA
                continue
            flat = st.positions == 0 and st.ordres == 0 and not st.phase_cloture500
            rep = float(getattr(st, "seuil_reprise", 0) or 0)
            # ---- seuil d'arrêt atteint → 🅿️
            if on500 and st.etat == "ARRET_500" and flat and st.seuil500_actif and st.seuil_arret > 0 and st.solde + 0.005 >= st.seuil_arret:
                since = self._flat_since.setdefault(inst.id, now)
                if now - since < (30 if probe is not None else t.park_delay_s):
                    continue
                first = probe is None and kind != "1"
                if not await self._park(inst, "1", now):
                    continue
                self.db.meta_set("parklow:" + inst.id, "")
                if first:
                    await self.alert(inst.id, "PARK", f"🅿️ {inst.label} : {st.seuil_arret:.0f} atteints, tout est fermé "
                                                      f"(solde {st.solde:.2f} {st.devise}) → terminal arrêté pour libérer le CPU. "
                                                      f"Après ton retrait, il est relancé tout seul (vérification toutes les "
                                                      f"{max(1, t.park_probe_s // 60)} min, ou tout de suite avec « ✅ J'ai retiré » "
                                                      f"dans 💸 Retraits).", 1)
                continue
            # ---- capital insuffisant → 🟧 (compte vide/neuf à 0 exclu : en attente du premier dépôt / de la création)
            if onlow and flat and rep > 0 and 0.005 < st.solde and st.solde + 0.005 < rep:
                since = self._flat_since.setdefault(inst.id, now)
                if now - since < (60 if probe is not None else t.park_delay_s):
                    continue
                first = self.db.meta_get("parklow:" + inst.id) != "1"
                if not await self._park(inst, "low", now):
                    continue
                if first:
                    self.db.meta_set("parklow:" + inst.id, "1")
                    await self.alert(inst.id, "PARKLOW", f"🟧 {inst.label} : capital insuffisant (solde {st.solde:.2f} {st.devise} "
                                                         f"< minimum {rep:.0f}), rien d'ouvert → terminal arrêté pour libérer le "
                                                         f"CPU. Il est relancé toutes les {max(1, getattr(t, 'park_low_probe_s', t.park_probe_s) // 60)} min pour "
                                                         f"vérifier : dès que le solde atteint {rep:.0f}, il repart tout seul.", 1)
                continue
            self._flat_since.pop(inst.id, None)
            if not parked:
                continue
            if st.etat in ("ACTIF", "PAUSE") and (rep <= 0 or st.solde + 0.005 >= rep):   # retrait / dépôt constaté
                self.unpark(inst.id)
                msg = (f"▶️ {inst.label} : dépôt constaté (solde {st.solde:.2f} {st.devise}) → terminal relancé, le trading reprend."
                       if kind == "low" else
                       f"▶️ {inst.label} : retrait constaté (solde {st.solde:.2f} {st.devise}) → terminal relancé, le trading reprend.")
                await self.alert(inst.id, "UNPARK", msg, 1)

    async def _finish_stops(self, now: float) -> None:
        """Bot 4.38.0 : arrêt demandé (🛑) reporté par une clôture au seuil d'arrêt, ou terminal resté ouvert : fermé dès que
        possible."""
        for inst in self.db.list(states=(ARRETE,)):
            if not self.db.held(inst.id) or not self.mgr.is_running(inst):
                continue
            st = self.status.read(inst.id)
            if (st is not None and st.phase_cloture500) or now - float(self.db.meta_get(f"closing_{inst.id}") or 0) < 60:
                continue                                 # clôture en cours, ou fermeture déjà lancée
            await self.mgr.stop(inst, force=False)

    async def tick(self) -> None:
        """Un passage : processus disparus, dossiers manquants, terminaux muets, anomalies."""
        now = time.time()
        try:
            await self._finish_stops(now)
        except Exception:
            log.exception("arrêts demandés")
        if self.db.meta_get("weekend") == "1":           # Bot 4.21.0 : 🌙 week-end : rien n'est relancé ni surveillé
            return
        await self._renew_wine()
        await self._drain()                              # Bot 4.34.0 : suite des relances en attente
        try:
            await self.park_tick(now)                    # Bot 4.15.0
        except Exception:
            log.exception("terminaux garés au seuil d'arrêt")
        try:
            await self._relieve(now)                     # Bot 4.37.0
        except Exception:
            log.exception("mémoire du serveur")
        insts = self.db.list(states=(DEMARRE,))
        sts = {i.id: self.status.read(i.id) for i in insts}
        ages = {k: self._tick_age(s, now) for k, s in sts.items()}              # flux de prix des comptes (référence)
        sym = {k: (getattr(s, "symbole", "") or "", getattr(s, "serveur", "") or "") for k, s in sts.items() if s is not None}
        live = {sym[k] for k, a in ages.items() if a is not None and a < 60 and k in sym}
        for g in live:
            self._live_since.setdefault(g, now)
        for g in [g for g in self._live_since if g not in live]:
            del self._live_since[g]                      # week-end / coupure : ce flux ne reçoit plus rien, personne n'est jugé
        for inst in insts:
            if not self.mgr.folder_ok(inst):
                if self._flagged.get(inst.id) != "DOSSIER":
                    self._flagged[inst.id] = "DOSSIER"
                    await self.alert(inst.id, "DOSSIER", f"📁 Dossier introuvable pour {inst.label} : alerte, pas de recréation automatique.", 2)
                continue
            running = self.mgr.is_running(inst)
            if not running:
                if self.db.held(inst.id):                # Bot 4.38.0 : arrêté par l'utilisateur pendant ce passage
                    continue
                if inst.id in self.mgr.moving or inst.id in self._queue or not self._room(time.time()):
                    continue                             # Bot 4.34.0 : son tour viendra (pas compté comme une relance)
                if self.can_restart(inst.id, now):
                    self._restarts[inst.id].append(now)
                    n = len(self._restarts[inst.id])
                    log.warning("%s : terminal absent : relance (%d/%d cette heure)", inst.label, n, self.cfg.timing.restarts_per_hour)
                    self.mgr.launch(inst, by_bot=False)                  # relance par le watchdog : notifiée (Bot 4.8.5)
                    await self.alert(inst.id, "RELANCE", f"🔴 Terminal de {inst.label} absent : relancé ({n}/{self.cfg.timing.restarts_per_hour} cette heure).", 2)
                elif self._flagged.get(inst.id) != "LIMITE":
                    self._flagged[inst.id] = "LIMITE"
                    log.warning("%s : terminal absent, limite de relances atteinte (%d par heure)", inst.label,
                                self.cfg.timing.restarts_per_hour)
                    await self.alert(inst.id, "LIMITE", f"🔴 {inst.label} : {self.cfg.timing.restarts_per_hour} relances en 1 h, je n'insiste plus. Intervention requise.", 2)
                continue
            if self._flagged.get(inst.id) in ("LIMITE", "DOSSIER"):
                self._flagged.pop(inst.id, None)
            st = self.status.read(inst.id)
            h = diagnose(inst, st, True, self.cfg, now)
            if h.code == "MUET":
                # Bot 4.32.0 : un terminal relancé entre deux passages (bouton 🔄) repart de zéro ; tant que l'EA n'a rien écrit
                # depuis le lancement, le terminal CHARGE (mesuré : jusqu'à 390 s), il n'est ni signalé ni tué comme muet
                since = max(self._muet_since.get(inst.id, now), self.mgr.launched_at.get(inst.id, 0.0))
                self._muet_since[inst.id] = since
                muet_for = now - since
                loading = st is None
                if muet_for > (self.cfg.timing.muet_load_s * 2 / 3 if loading else 120) and self._flagged.get(inst.id) != "MUET":
                    self._flagged[inst.id] = "MUET"
                    await self.alert(inst.id, "MUET", f"🔴 Terminal muet : {inst.label} ({', '.join(h.reasons)}).", 2)
                await self._unfreeze(inst, muet_for, now, loading)
                continue
            self._muet_since.pop(inst.id, None)
            self._muet_limit.discard(inst.id)
            # Bot 4.14.1 : référence = comptes du MÊME symbole chez le MÊME serveur (mêmes horaires de cotation)
            others_ok = any(a is not None and a < 60 for k, a in ages.items()
                            if k != inst.id and k in sym and sym[k] == sym.get(inst.id))
            if await self._no_price(inst, st, others_ok, now, self._live_since.get(sym.get(inst.id))):
                continue
            if h.code == "DOUBLON" and self._flagged.get(inst.id) != "DOUBLON":
                self._flagged[inst.id] = "DOUBLON"
                await self.alert(inst.id, "DOUBLON", f"👯 EA en double sur {inst.label} : {', '.join(h.reasons)}.", 2)
            elif h.code in ("DECONNECTE", "ALGO_OFF", "DEVISE") and self._flagged.get(inst.id) != h.code:
                self._flagged[inst.id] = h.code
                await self.alert(inst.id, h.code, f"🟠 {inst.label} : {', '.join(h.reasons)}.", 1)
            elif h.code == "OK" and self._flagged.get(inst.id) in ("MUET", "DOUBLON", "DECONNECTE", "ALGO_OFF", "DEVISE"):
                prev = self._flagged.pop(inst.id)
                await self.alert(inst.id, "RETABLI", f"🟢 {inst.label} : de nouveau normal ({prev}).", 1)
