"""Création d'une instance depuis Telegram (y compris la toute première).

Bot 4.30.0 : si le compte a déjà des positions ou des ordres à sa première connexion (peut-être encore actif sur un autre
serveur), une alerte est envoyée ; la création continue et le robot démarre normalement.

Le mot de passe n'existe qu'en mémoire pendant la création, puis dans le .ini temporaire, supprimé
dans TOUS les cas (succès ou échec). Il n'est jamais journalisé : tous les textes passent par mask().
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from core.config import Config
from core.ids import make_id, valid_login, valid_server
from core.models import Statut
from core.status import StatusReader
from storage.db import ARRETE, DEMARRE, EN_CREATION, Database, Instance
from . import base as basemod
from . import mt5log
from .ini import IniError, build_ini, mask, remove_ini, write_ini
from .manager import InstanceManager

log = logging.getLogger(__name__)
_mono, _sleep = time.monotonic, asyncio.sleep          # remplacés par une horloge simulée dans les tests
Progress = Callable[[str], Awaitable[None]]


@dataclass
class CreateResult:
    ok: bool
    message: str
    iid: str = ""
    status: Statut | None = None
    warnings: list[str] = field(default_factory=list)
    refused: bool = False                       # identifiants refusés : terminal arrêté, dossier gardé pour un nouvel essai
    positions: int = 0                          # Bot 4.30.0 : positions / ordres déjà présents à la première connexion
    orders: int = 0
    timing: str = ""                            # durée de connexion de MT5 (diagnostic), '' si inconnue


@dataclass
class Wait:
    """Fin d'une attente : st = statut valide (None = échec), last = dernier statut vu, why = refuse | mort | delai | plafond."""
    st: Statut | None
    last: Statut | None = None
    why: str = ""
    seconds: int = 0


async def _noop(_: str) -> None:
    return None


class InstanceCreator:
    def __init__(self, cfg: Config, db: Database, mgr: InstanceManager, status: StatusReader) -> None:
        self.cfg, self.db, self.mgr, self.status = cfg, db, mgr, status
        self._lock = asyncio.Lock()                      # une seule création à la fois
        self._marks: dict[str, dict[str, int]] = {}      # taille des journaux MT5 avant le lancement en cours
        self.on_exposure: Callable[[Instance, int, int], Awaitable[None]] | None = None   # alerte (Telegram), posée par le Router

    # ---- contrôles préalables (sans rien modifier)
    def precheck(self, login: str, server: str) -> str | None:
        """Message d'erreur si la création est impossible, sinon None."""
        if not valid_login(login):
            return "Numéro de compte invalide (chiffres uniquement)."
        if not valid_server(server):
            return "Nom de serveur invalide (lettres, chiffres, espace, - . _ ; 2 à 64 caractères)."
        iid = make_id(login, server)
        if self.db.exists_active(iid):
            return f"Ce compte existe déjà ({iid})."
        problems = basemod.check_base(self.cfg)
        if problems:
            return "BASE non conforme : " + " ; ".join(problems)
        from . import prepare                                 # Bot 4.5.0 : MT5 de BASE a fini sa compilation de départ ?
        if not prepare.is_ready(self.cfg.paths.base, self.cfg.mt5.terminal_exe):
            return ("MT5 se prépare (compilation de départ du dossier BASE, 2 à 10 min) : réessaie quand le bot annonce "
                    "« ✅ MT5 prêt ». Sans ça, chaque compte refait cette compilation à 100 % de CPU.")
        from . import brokers                                  # Bot 4.7.0 : liste de serveurs du courtier connue ?
        brokers.migrate(self.cfg.paths.base)
        if not brokers.has(self.cfg.paths.base, server):
            return brokers.missing_message(server)
        need = max(self.cfg.alerts.min_disk_gb, basemod.folder_size_gb(self.cfg.paths.base) * 1.5)
        free = basemod.free_disk_gb(self.cfg.paths.instances)
        if free < need:
            return f"Espace disque insuffisant ({free:.1f} Go libres, {need:.1f} Go requis)."
        dest = self.cfg.paths.instances / iid
        if dest.exists():
            return f"Un dossier existe déjà pour {iid} sans être enregistré : vérifie-le manuellement."
        return None

    async def _wait_heartbeat(self, inst: Instance, timeout: float, since: float, progress: Progress = _noop,
                              refusal: bool = True) -> Wait:
        """Attend un heartbeat récent dont login ET serveur correspondent, connecté = vrai.
        Bot 4.30.0 : passé `timeout`, un terminal qui progresse encore (journal, Bases/, accounts.dat) n'est pas tué ; plafond
        absolu create_max_s. Un terminal réellement fermé est constaté en create_dead_s, sans attendre le délai.
        refusal=False (relance de contrôle, compte déjà connecté une fois) : « non connecté » ne vaut pas mot de passe refusé."""
        t, iid = self.cfg.timing, inst.id
        t0 = _mono()
        cap = max(float(t.create_max_s), float(timeout))
        activity = await asyncio.to_thread(mt5log.Activity, Path(inst.folder), _mono)
        last: Statut | None = None
        refused_since = down_since = 0.0
        quiet, polled, extended = 0.0, t0, False
        while True:
            now = _mono()
            el = now - t0
            st = self.status.read(iid)
            loaded = False
            if st is not None and st.ts >= since - 5:
                last = st
                match = (st.id == iid) or (st.login == inst.login and st.serveur == inst.server)
                if match and st.connecte:
                    return Wait(st, last, "", int(el))
                loaded = match
                # l'EA tourne mais le compte reste « non connecté » : identifiants refusés, inutile d'attendre la fin
                if match and refusal:
                    refused_since = refused_since or now
                    if now - refused_since >= t.refused_s:
                        log.info("création %s : compte non connecté depuis %d s : identifiants refusés", iid, t.refused_s)
                        return Wait(None, last, "refuse", int(el))
                else:
                    refused_since = 0.0
            if now - polled >= 5:
                polled = now
                if await asyncio.to_thread(self.mgr.is_running, inst):
                    down_since = 0.0
                else:
                    down_since = down_since or now
                    if now - down_since >= t.create_dead_s:
                        return Wait(None, last, "mort", int(el))
                quiet = await asyncio.to_thread(activity.quiet_s)
            if el >= cap:
                return Wait(None, last, "plafond", int(el))
            if el >= timeout:
                if loaded or quiet >= t.create_progress_s:       # EA chargé mais non connecté, ou plus rien ne bouge
                    return Wait(None, last, "delai", int(el))
                if not extended:
                    extended = True
                    log.info("création %s : pas de signe de l'EA en %d s, mais MT5 progresse encore : attente prolongée "
                             "(%d s au plus)", iid, int(el), int(cap))
                    await progress(f"⏳ MT5 charge encore après {int(el)} s : j'attends (au plus {int(cap)} s)…")
            await _sleep(1.0)

    async def _attempt(self, inst: Instance, password: str, progress: Progress) -> Wait:
        """Écrit le .ini, lance avec /config, attend un heartbeat valide ; le .ini est TOUJOURS supprimé."""
        folder = Path(inst.folder)
        from . import groups
        if groups.size(self.cfg, self.db) > 0 and folder.is_dir():   # Bot 4.10.0 : son environnement Wine
            try:
                await groups.assign(self.cfg, self.db, folder, inst.id, progress)
            except Exception as exc:                      # jamais bloquant : le terminal reste dans le préfixe principal
                log.error("environnement Wine pour %s : %s", inst.id, exc)
        try:
            content = build_ini(inst.login, password, inst.server, self.cfg.mt5.ea_name, self.cfg.mt5.set_name,
                                self.cfg.mt5.symbol, self.cfg.mt5.period, self.cfg.mt5.profile,
                                self.cfg.mt5.max_bars)
            ini = write_ini(folder, content)
            del content
            await progress("🚀 Lancement du terminal et connexion au broker…")
            t0 = time.time()
            self._marks[inst.id] = await asyncio.to_thread(mt5log.mark, folder)
            self.mgr.launch(inst, ini)
            return await self._wait_heartbeat(inst, self.cfg.timing.create_timeout_s, t0, progress)
        finally:
            remove_ini(folder)

    @staticmethod
    def _why(w: Wait) -> str:
        last = w.last
        if w.why == "mort":
            return f"Le terminal MT5 s'est fermé pendant le chargement (constaté au bout de {w.seconds} s)."
        if last is not None and not last.connecte:
            return "L'EA s'est chargé mais le compte n'est pas connecté : mot de passe ou serveur incorrect ?"
        if last is not None:
            return "Heartbeat reçu pour un autre compte."
        if w.why == "plafond":
            return f"Délai maximum de {w.seconds} s dépassé : MT5 chargeait encore, aucun heartbeat de l'EA."
        return f"Délai de {w.seconds} s dépassé : aucun heartbeat de l'EA et MT5 n'avançait plus."

    @staticmethod
    def _why_control(w: Wait) -> str:
        """Échec de la relance de contrôle : le compte s'était connecté au 1er lancement, on ne dit que ce qui est constaté."""
        head = "Compte connecté au 1er lancement, mais relance de contrôle en échec : "
        if w.why == "mort":
            return head + f"le terminal MT5 s'est fermé (constaté au bout de {w.seconds} s)."
        if w.last is not None and not w.last.connecte:
            return head + (f"EA chargé mais toujours non connecté après {w.seconds} s (serveur injoignable, ou mot de passe "
                           "non mémorisé par MT5).")
        return head + (f"délai maximum de {w.seconds} s dépassé, MT5 chargeait encore." if w.why == "plafond"
                       else f"délai de {w.seconds} s dépassé sans signe de l'EA.")

    # ---- Bot 4.30.0 : compte peut-être déjà actif sur un autre serveur
    async def _journal(self, inst: Instance) -> str:
        return await asyncio.to_thread(mt5log.since, Path(inst.folder), self._marks.get(inst.id, {}))

    async def _alert_exposure(self, inst: Instance, pos: int, orders: int) -> None:
        """Simple alerte : ne bloque ni ne fait jamais échouer la création."""
        log.warning("création %s : %d position(s) et %d ordre(s) déjà présents sur le compte", inst.id, pos, orders)
        if self.on_exposure is not None:
            try:
                await self.on_exposure(inst, pos, orders)
            except Exception:
                log.exception("alerte de compte déjà actif %s", inst.id)

    async def _finalize(self, inst: Instance, st: Statut, progress: Progress, check: bool = False) -> CreateResult:
        """Contrôle : redémarrage avec le .ini de relance SANS identifiants (mémorisation du compte, EA rouvert, un seul graphique).
        check (création) : signale d'abord les positions / ordres déjà présents. Le journal de MT5 fait foi (tous symboles et robots
        confondus, relevé à la connexion) ; à défaut, le premier statut de l'EA."""
        warnings: list[str] = []
        timing = ""
        found = (0, 0)
        if check:
            seen = mt5log.exposure(await self._journal(inst))
            # marge utilisée sans position de l'EA : position d'un autre robot ou symbole
            found = seen or (st.positions or int(st.marge > 0.005), st.ordres)
            if any(found):
                await self._alert_exposure(inst, *found)
        await progress("🔁 Contrôle : redémarrage avec reconnexion automatique…")
        r = await self.mgr.stop(inst, force=False, set_desired=None)
        if r == "attente_cloture":
            await self.mgr.stop(inst, force=True, set_desired=None)
        if check:                                                 # terminal fermé : son journal est maintenant complet
            text = await self._journal(inst)
            seen = mt5log.exposure(text)
            if seen and any(seen) and not any(found):
                found = seen
                await self._alert_exposure(inst, *found)
            ph = mt5log.phases(text)
            if ph:
                timing = f"{ph[0]} s avant connexion, dont {ph[1]} s sans activité après « {ph[2]} »"
                log.info("création %s : MT5 : %s", inst.id, timing)
        t1 = time.time()
        self._marks[inst.id] = await asyncio.to_thread(mt5log.mark, Path(inst.folder))
        self.mgr.launch(inst)
        w = await self._wait_heartbeat(inst, self.cfg.timing.create_timeout_s, t1, progress, refusal=False)
        st2 = w.st
        if st2 is None:
            return CreateResult(False, self._why_control(w), inst.id, st)
        if st2.nb_graphiques_ea > 1:
            warnings.append(f"👯 {st2.nb_graphiques_ea} graphiques portent l'EA (doublon) !")
        if self.cfg.alerts.expected_currency and st2.devise and st2.devise != self.cfg.alerts.expected_currency:
            warnings.append(f"💱 Devise {st2.devise} ≠ {self.cfg.alerts.expected_currency} : les seuils sont dans la devise du compte.")
        self.db.set_version(inst.id, st2.version, "connexion")
        self.db.set_currency(inst.id, st2.devise)
        self.db.set_desired(inst.id, DEMARRE)
        return CreateResult(True, "Compte connecté.", inst.id, st2, warnings, positions=found[0], orders=found[1], timing=timing)

    async def create(self, login: str, password: str, server: str, alias: str = "",
                     progress: Progress = _noop, keep_on_refusal: bool = False, exclusive: bool = True) -> CreateResult:
        """Déroulé complet. Aucune instance fantôme ne reste en cas d'échec.
        keep_on_refusal : identifiants refusés → terminal arrêté, dossier gardé (EN_CREATION) pour retry() ou abandon().
        exclusive=False (Bot 3.20.0, création en lot) : plusieurs créations en même temps (le lot limite lui-même)."""
        async def go() -> CreateResult:
            try:
                return await self._create(login.strip(), password, server, alias.strip(), progress, keep_on_refusal)
            except Exception as exc:                      # le message ne doit JAMAIS contenir le mot de passe
                log.error("création : erreur inattendue : %s", mask(repr(exc), password))
                return CreateResult(False, "Erreur inattendue : " + mask(str(exc), password))
        if not exclusive:
            return await go()
        async with self._lock:
            return await go()

    async def _create(self, login: str, password: str, server: str, alias: str, progress: Progress,
                      keep_on_refusal: bool = False) -> CreateResult:
        err = self.precheck(login, server)
        if err:
            return CreateResult(False, err)
        from . import groups
        groups.adopt_fresh(self.cfg, self.db)             # Bot 4.35.0 : serveur neuf : réparti par processeur dès le 1er compte
        iid = make_id(login, server)
        dest = self.cfg.paths.instances / iid
        inst = Instance(iid, int(login), server, alias[:32], str(dest), int(time.time()), "", EN_CREATION)
        self.db.add_instance(inst)                        # EN_CREATION : ignoré par le watchdog
        try:
            await progress("📁 Copie de BASE…")
            self.cfg.paths.instances.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(basemod.copy_base, self.cfg.paths.base, dest)
            from . import brokers
            brokers.apply(self.cfg.paths.base, server, dest)     # Bot 4.7.0 : serveurs du courtier de CE compte
            w = await self._attempt(inst, password, progress)
        except IniError as exc:
            return await self._fail(inst, "Données invalides : " + mask(str(exc), password))
        except Exception as exc:
            return await self._fail(inst, "Échec de création : " + mask(str(exc), password))
        finally:
            remove_ini(dest)                              # le .ini disparaît dans TOUS les cas
        if w.st is None:
            if keep_on_refusal and w.last is not None and not w.last.connecte:
                return await self._keep_refused(inst, w)
            return await self._fail(inst, self._why(w))
        res = await self._finalize(inst, w.st, progress, check=True)
        if not res.ok:
            return await self._fail(inst, res.message)
        return res

    async def _keep_refused(self, inst: Instance, w: Wait) -> CreateResult:
        """Identifiants refusés : terminal arrêté, .ini effacé, dossier et instance (EN_CREATION, ignorée par le watchdog)
        gardés pour un nouvel essai sans recopier BASE."""
        await self.mgr.stop(inst, force=True, set_desired=None)
        remove_ini(Path(inst.folder))
        self.status.remove(inst.id)
        self._mark_refused(inst.id, True)
        log.warning("création %s : identifiants refusés, nouvel essai possible", inst.id)
        return CreateResult(False, self._why(w), inst.id, w.last, refused=True)

    # ---- créations refusées en attente d'un nouvel essai (survivent à un redémarrage du bot → nettoyées au démarrage)
    def _refused_list(self) -> list[str]:
        try:
            v = json.loads(self.db.meta_get("creations_refusees", "[]") or "[]")
        except ValueError:
            v = []
        return [x for x in v if isinstance(x, str)]

    def _mark_refused(self, iid: str, on: bool) -> None:
        cur = self._refused_list()
        new = [x for x in cur if x != iid] + ([iid] if on else [])
        if new != cur:
            self.db.meta_set("creations_refusees", json.dumps(new))

    async def cleanup_refused(self) -> int:
        """Démarrage : les créations refusées laissées en suspens (bot redémarré entre-temps) sont abandonnées."""
        n = 0
        for iid in self._refused_list():
            inst = self.db.get(iid)
            if inst is not None and inst.desired_state == EN_CREATION:
                await self.abandon(iid, "création abandonnée (bot redémarré)")
                n += 1
            else:
                self._mark_refused(iid, False)
        return n

    async def retry(self, iid: str, password: str, progress: Progress = _noop) -> CreateResult:
        """Nouveau mot de passe pour une création refusée : même dossier, pas de nouvelle copie de BASE.
        Refusé encore : dossier gardé (refused=True) ; autre échec : nettoyage complet."""
        async with self._lock:
            inst = self.db.get(iid)
            if inst is None or inst.desired_state != EN_CREATION or not Path(inst.folder).is_dir():
                return CreateResult(False, "Création introuvable (abandonnée ?) : recommence avec ➕ Nouveau compte.", iid)
            try:
                w = await self._attempt(inst, password, progress)
            except IniError as exc:
                return await self._fail(inst, "Données invalides : " + mask(str(exc), password))
            except Exception as exc:
                log.error("nouvel essai : erreur inattendue : %s", mask(repr(exc), password))
                return await self._fail(inst, "Échec de création : " + mask(str(exc), password))
            finally:
                remove_ini(Path(inst.folder))
            if w.st is None:
                if w.last is not None and not w.last.connecte:
                    return await self._keep_refused(inst, w)
                return await self._fail(inst, self._why(w))
            self._mark_refused(iid, False)
            res = await self._finalize(inst, w.st, progress, check=True)
            if not res.ok:
                return await self._fail(inst, res.message)
            return res

    async def abandon(self, iid: str, why: str = "création abandonnée") -> None:
        """Création refusée qu'on n'essaie plus : nettoyage complet (comme un échec)."""
        async with self._lock:
            inst = self.db.get(iid)
            if inst is not None and inst.desired_state == EN_CREATION:
                await self._fail(inst, why)

    async def reconnect(self, iid: str, password: str, progress: Progress = _noop) -> CreateResult:
        """« Reconnecter » : relance l'assistant sur le dossier existant ; s'il est inutilisable,
        archive l'ancien dossier et recopie BASE. Le registre et l'historique sont conservés."""
        async with self._lock:
            inst = self.db.get(iid)
            if inst is None:
                return CreateResult(False, "Compte inconnu.")
            prev, held = inst.desired_state, self.db.held(iid)
            self.db.release(iid)                          # Bot 4.38.0 : reconnexion demandée = lancement voulu
            self.db.set_desired(iid, EN_CREATION)         # le watchdog ignore pendant l'opération
            res = None
            try:
                res = await self._reconnect(inst, prev, password, progress)
                return res
            except Exception as exc:
                log.error("reconnexion : erreur inattendue : %s", mask(repr(exc), password))
                self.db.set_desired(iid, ARRETE)
                return CreateResult(False, "Erreur inattendue : " + mask(str(exc), password), iid)
            finally:
                remove_ini(Path(inst.folder))
                if held and (res is None or not res.ok):  # échec : l'arrêt demandé avant tient toujours
                    self.db.hold(iid)

    async def _reconnect(self, inst: Instance, prev: str, password: str, progress: Progress) -> CreateResult:
        r = await self.mgr.stop(inst, force=False, set_desired=None)
        if r == "attente_cloture":
            await self.mgr.stop(inst, force=True, set_desired=None)
        if Path(inst.folder).is_dir():
            try:
                w = await self._attempt(inst, password, progress)
            except IniError as exc:
                self.db.set_desired(inst.id, prev)
                return CreateResult(False, "Données invalides : " + mask(str(exc), password), inst.id)
            if w.st is not None:
                res = await self._finalize(inst, w.st, progress)
                if not res.ok:
                    await self.mgr.stop(inst, force=True, set_desired=ARRETE)
                return res
            if w.last is not None and not w.last.connecte:             # dossier sain, identifiants refusés
                await self.mgr.stop(inst, force=True, set_desired=None)
                self.db.set_desired(inst.id, prev if prev != EN_CREATION else ARRETE)
                return CreateResult(False, self._why(w), inst.id)
            await progress("🧰 Dossier inutilisable : archivage et nouvelle copie depuis BASE…")
            await self.mgr.stop(inst, force=True, set_desired=None)
            self.mgr.archive_folder(inst, "AVANT_RECONNEXION")
        problems = basemod.check_base(self.cfg)
        if problems:
            self.db.set_desired(inst.id, ARRETE)
            return CreateResult(False, "BASE non conforme : " + " ; ".join(problems), inst.id)
        await progress("📁 Copie de BASE…")
        await asyncio.to_thread(basemod.copy_base, self.cfg.paths.base, Path(inst.folder))
        from . import brokers
        brokers.migrate(self.cfg.paths.base)
        brokers.apply(self.cfg.paths.base, inst.server, Path(inst.folder))   # Bot 4.7.0
        w = await self._attempt(inst, password, progress)
        if w.st is None:
            await self.mgr.stop(inst, force=True, set_desired=ARRETE)
            return CreateResult(False, self._why(w), inst.id)
        res = await self._finalize(inst, w.st, progress)
        if not res.ok:
            await self.mgr.stop(inst, force=True, set_desired=ARRETE)
        return res

    async def _fail(self, inst: Instance, why: str) -> CreateResult:
        """Échec : arrêt du terminal, archivage du dossier, suppression du registre (aucun fantôme)."""
        try:
            await self.mgr.stop(inst, force=True, set_desired=None)
        except Exception:
            pass
        remove_ini(Path(inst.folder))
        try:
            self.mgr.archive_folder(inst, "ECHEC")
        except Exception as exc:
            log.error("archivage impossible : %s", exc)
        self.db.delete_instance(inst.id)
        self.status.remove(inst.id)
        self._mark_refused(inst.id, False)
        log.warning("création échouée pour %s : %s", inst.id, why)
        return CreateResult(False, why, inst.id)
