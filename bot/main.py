"""Point d'entrée du bot central ScalpX.

  python main.py                → à la main (console)
  service systemd scalpx-bot    → production (linux/scalpx-bot.service, relancé par systemd)
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.commands import CommandQueue            # noqa: E402
from core.config import Config, load_config, migrate_config        # noqa: E402
from core.status import StatusReader               # noqa: E402
from mt5.creator import InstanceCreator            # noqa: E402
from mt5.deploy import DeployManager               # noqa: E402
from mt5.manager import InstanceManager            # noqa: E402
from mt5.procs import PsutilProcesses              # noqa: E402
from mt5.watchdog import Watchdog                  # noqa: E402
from storage.db import Database                    # noqa: E402


class SecretFilter(logging.Filter):
    """Masque le token Telegram, le jeton GitHub, l'URL de surveillance et tout « Password=… » dans les logs,
    y compris dans les traces d'erreur (une erreur réseau de Telegram contient l'URL, donc le token)."""

    def __init__(self, token: str, *others: str) -> None:
        super().__init__()
        self.token = token
        self.secrets = [(s, "<secret>") for s in others if s and len(s) >= 8]
        self.pw = re.compile(r"(?i)(password\s*[=:]\s*)\S+")

    def clean(self, text: str) -> str:
        if self.token:
            text = text.replace(self.token, "<token>")
        for s, rep in self.secrets:
            text = text.replace(s, rep)
        return self.pw.sub(r"\1***", text)

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = self.clean(record.getMessage()), ()
        if record.exc_info:                                         # trace formatée ici, nettoyée, puis gardée telle quelle
            record.exc_text = self.clean(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.clean(record.exc_text)
        return True


SECRETS: SecretFilter | None = None        # le filtre actif, aussi pour crash.log (écrit sans passer par logging)


def setup_logging(cfg: Config, console: bool) -> None:
    logdir = cfg.paths.data / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(getattr(logging, cfg.runtime.log_level.upper(), logging.INFO))
    handlers: list[logging.Handler] = [logging.handlers.RotatingFileHandler(logdir / "bot.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")]
    if console:
        handlers.append(logging.StreamHandler())
    global SECRETS
    SECRETS = SecretFilter(cfg.token, cfg.backup_token, cfg.healthcheck_url)
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(SECRETS)
        root.addHandler(h)

    # erreurs jamais vues jusqu'ici : sous pythonw il n'y a pas de console, une exception dans un fil était perdue
    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        logging.getLogger("main").error("erreur dans le fil %s", getattr(args.thread, "name", "?"),
                                        exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    threading.excepthook = _thread_hook
    for noisy in ("httpx", "httpcore", "telegram", "apscheduler"):
        logging.getLogger(noisy).setLevel(logging.WARNING)       # httpx journalise l'URL (qui contient le token)


def acquire_lock(port: int, takeover: bool = True, wait_s: float = 40.0) -> socket.socket | None:
    """Verrou d'instance unique : un port local réservé.
    Si un ancien bot le tient, on lui demande de s'arrêter (takeover) puis on attend qu'il libère le port :
    relancer le bot remplace donc toujours l'ancien, même lancé en arrière-plan."""
    deadline = time.monotonic() + (wait_s if takeover else 0)
    asked = False
    while True:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # Linux : reprise après TIME_WAIT (pas deux écoutes)
        try:
            s.bind(("127.0.0.1", port))
            s.listen(1)
            return s
        except OSError:
            s.close()
        if not takeover or time.monotonic() > deadline:
            return None
        if not asked:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=3) as c:
                    c.sendall(b"QUIT\n")
                asked = True
                print("Un ancien bot tourne : demande d'arrêt envoyée, attente…")
            except OSError:
                pass
        time.sleep(0.5)


class QuitListener:
    """Écoute le port du verrou : un nouveau bot qui démarre envoie QUIT → arrêt propre de celui-ci."""

    def __init__(self, lock: socket.socket) -> None:
        self.lock = lock
        self.requested = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.lock.accept()
            except OSError:
                return
            data = b""
            try:
                conn.settimeout(3)
                data = conn.recv(16)
                if data:
                    conn.recv(16)                # attendre que le nouveau bot ferme en premier : le port reste réutilisable
            except OSError:
                pass
            finally:
                conn.close()
            if data.startswith(b"QUIT"):
                logging.getLogger("main").warning("Arrêt demandé par un nouveau bot qui démarre.")
                self.requested.set()
                _safety_exit(25, "arrêt demandé par un nouveau bot")     # filet : arrêt forcé si l'arrêt propre bloque


def make_ctx(cfg: Config) -> "Ctx":
    from bot.actions import Ctx
    from core import fullbackup                                       # Bot 3.21.0 : ☁️ restauration posée → appliquée base fermée
    restored = fullbackup.apply_pending(cfg.paths.data)
    db = Database(cfg.paths.data / "scalpx.db")
    fixed = db.reparer_dates_ajout()                                  # Bot 4.30.1 : avant l'archivage des comptes absents
    if fixed:
        logging.getLogger("main").info("date d'ajout d'origine retrouvée pour %d compte(s)", fixed)
    if restored:
        if not restored.startswith("ÉCHEC"):
            gone = fullbackup.archive_missing(db, cfg.paths.instances)
            if gone:
                restored += f" ; {len(gone)} compte(s) sans terminal sur ce serveur archivés (📄 / ➕ pour les recréer)"
        db.meta_set("restore_note", restored)
        if not restored.startswith("ÉCHEC"):
            db.meta_set("bkp_owner", "1")                             # Bot 4.4.0 : il peut écrire la sauvegarde
    common = cfg.paths.common()
    common.mkdir(parents=True, exist_ok=True)
    status = StatusReader(common)
    cmdq = CommandQueue(common)
    mgr = InstanceManager(cfg, db, PsutilProcesses(wine=cfg.wine.options()), status, cmdq)   # terminaux lancés par Wine
    from mt5.launchdiag import LaunchMeter
    mgr.meter = LaunchMeter(cfg.paths.data / "demarrages.json", cfg.paths.common(),
                            wine_prefix=cfg.wine.options().prefix_path())   # Bot 4.31.0 : ⏱ démarrages mesurés
    creator = InstanceCreator(cfg, db, mgr, status)
    deploy = DeployManager(cfg, db, mgr, status, cmdq)
    watchdog = Watchdog(cfg, db, mgr, status, _noop_alert)          # remplacé par le routeur au démarrage
    return Ctx(cfg, db, status, cmdq, mgr, creator, deploy, watchdog)


async def _noop_alert(iid: str, kind: str, text: str, prio: int) -> None:
    return None


def check_install(cfg: Config) -> int:
    """python main.py --check : contrôle BASE, dossiers, secrets, serveurs. Code retour 0 si tout est prêt."""
    from mt5 import base as basemod
    ok = True

    def line(good: bool, text: str) -> None:
        nonlocal ok
        ok = ok and good
        print(("[OK]   " if good else "[ERREUR] ") + text)

    probs = basemod.check_base(cfg)
    line(not probs, "BASE saine (" + str(cfg.paths.base) + ")" if not probs else "BASE : " + " ; ".join(probs))
    ver = basemod.read_version(cfg.paths.base)
    line(bool(ver), f"version.txt de BASE = {ver or 'ABSENT'}")
    line(cfg.paths.common().exists(), f"dossier Common\\Files : {cfg.paths.common()}")
    line(bool(cfg.token), "TELEGRAM_TOKEN présent dans .env")
    line(bool(cfg.allowed_chats), f"ALLOWED_CHAT_IDS : {cfg.allowed_chats}")
    print(f"[INFO] serveurs pré-enregistrés : {cfg.mt5.servers or 'aucun (saisis au premier compte, puis mémorisés)'}")
    try:
        cfg.paths.instances.mkdir(parents=True, exist_ok=True)
        cfg.paths.archives.mkdir(parents=True, exist_ok=True)
        line(True, f"dossiers instances/archives accessibles en écriture ({basemod.free_disk_gb(cfg.paths.instances):.1f} Go libres)")
    except OSError as exc:
        line(False, f"création des dossiers impossible : {exc}")
    print("\nPrêt." if ok else "\nCorrige les erreurs ci-dessus.")
    return 0 if ok else 1


def _safety_exit(delay: float, why: str) -> None:
    """Filet : arrêt forcé si l'arrêt propre n'a pas abouti au bout de `delay` s. Minuterie en fil DÉMON : quand l'arrêt propre
    réussit, le processus se termine aussitôt (avant 2.20.0, la minuterie le gardait en vie jusqu'au bout → 90 s perdues)."""
    def fire() -> None:
        logging.getLogger("main").warning("%s : arrêt propre trop long (%d s), arrêt forcé", why, delay)
        os._exit(0)
    t = threading.Timer(delay, fire)
    t.daemon = True
    t.start()


_FATAL_F = None


def _enable_fatal_log(path: Path) -> None:
    """Bot 3.14.2 : erreurs fatales de Python (hors exceptions) → pile de tous les fils dans `path` (fichier gardé ouvert)."""
    global _FATAL_F
    import faulthandler
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _FATAL_F = open(path, "a", encoding="utf-8")
        _FATAL_F.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} démarrage pid {os.getpid()} ===\n")
        _FATAL_F.flush()
        faulthandler.enable(file=_FATAL_F, all_threads=True)
    except OSError:
        pass


def main() -> int:
    t_start = time.monotonic()
    console = "--console" in sys.argv or sys.stdout is not None and sys.stdout.isatty()
    cfg_path = ROOT / "config.toml"
    for a in sys.argv[1:]:
        if a.startswith("--config="):
            cfg_path = Path(a.split("=", 1)[1])
    moved = migrate_config(cfg_path)                           # Bot 4.30.0 : create_timeout_s 120 (ancien défaut) → 300
    cfg = load_config(cfg_path)
    if moved == "memoire":
        cfg.timing.create_timeout_s = 300
    cfg.paths.data = (cfg.paths.data if cfg.paths.data.is_absolute() else ROOT / cfg.paths.data)
    if "--check" in sys.argv:                                  # vérification de l'installation (sans démarrer le bot)
        return check_install(cfg)
    setup_logging(cfg, console)
    log = logging.getLogger("main")
    log.info("démarrage du processus (pid %d)", os.getpid())
    if moved:
        log.info("config.toml : create_timeout_s 120 → 300 (%s)", "enregistré" if moved == "ok" else "fichier non modifiable : en mémoire")
    from core import run_state                                  # Bot 4.28.0 : cause de l'arrêt précédent (dite dans Telegram)
    prev = run_state.demarrage(cfg.paths.data)
    if prev:
        log.info("arrêt précédent : %s", "brutal (état « en cours »)" if prev.get("etat") == "en_cours"
                 else prev.get("cause", "?"))
    # Bot 3.14.2 : plantage « muet » (le processus disparaît sans erreur dans les journaux, relancé par la surveillance) :
    # une erreur fatale (violation d'accès, abandon, mémoire épuisée…) écrit désormais la pile de chaque fil dans
    # data\logs\fatal.log, pour toute la vie du processus.
    _enable_fatal_log(cfg.paths.data / "logs" / "fatal.log")
    # Bot 3.7.1 : démarrage resté bloqué sans aucune trace (VPS à 99 %) : si le bot n'est pas prêt au bout de 60 s,
    # la pile de chaque fil est écrite dans data\logs\startup_trace.log (toutes les 60 s) pour voir où il attend.
    import faulthandler
    trace_f = None
    try:
        trace_f = open(cfg.paths.data / "logs" / "startup_trace.log", "a", encoding="utf-8")
        trace_f.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} démarrage pid {os.getpid()} ===\n")
        trace_f.flush()
        faulthandler.dump_traceback_later(60, repeat=True, file=trace_f)
    except OSError:
        trace_f = None
    if not cfg.token or not cfg.allowed_chats:
        log.critical("TELEGRAM_TOKEN ou ALLOWED_CHAT_IDS manquant dans .env")
        return 2
    log.info("démarrage : verrou d'instance unique…")
    lock = acquire_lock(cfg.runtime.lock_port)
    if lock is None:
        log.critical("Un autre bot tourne déjà (verrou %s). Arrêt.", cfg.runtime.lock_port)
        return 3
    # Bot 3.14.2 : le verrou répond tout de suite (avant le chargement des modules, jusqu'à 1 min sur un VPS chargé) :
    # la surveillance ne prend plus un bot en train de démarrer pour un bot absent (relances en boucle)
    quit_l = QuitListener(lock)
    log.info("démarrage : verrou obtenu en %.1f s, chargement des modules…", time.monotonic() - t_start)
    from bot.app import JOB_KW, build_application
    log.info("démarrage : modules chargés en %.1f s, préparation (base, terminaux)…", time.monotonic() - t_start)
    app = build_application(cfg, lambda: make_ctx(cfg))
    stopping = STOPPING

    async def j_quit(context) -> None:
        from core.update import STOP
        if (quit_l.requested.is_set() or STOP.is_set()) and not stopping.is_set():
            stopping.set()                              # UNE seule demande d'arrêt (deux = boucle stoppée en plein arrêt)
            context.job.schedule_removal()
            log.info("arrêt demandé (mise à jour ou nouveau bot) : arrêt propre")
            # filet : une tâche longue (compilation) ne doit pas retenir l'ancien bot indéfiniment
            _safety_exit(90, "arrêt pour mise à jour / redémarrage")
            context.application.stop_running()

    app.job_queue.run_repeating(j_quit, interval=1, first=1, job_kwargs=JOB_KW)
    log.info("ScalpX central démarré (%d chat autorisé) en %.1f s", len(cfg.allowed_chats), time.monotonic() - t_start)

    async def j_ready(context) -> None:                    # premier tour de boucle : Telegram joint, plus de trace
        faulthandler.cancel_dump_traceback_later()
        log.info("démarrage : connecté à Telegram en %.1f s", time.monotonic() - t_start)
    app.job_queue.run_once(j_ready, 0)
    try:
        app.run_polling(allowed_updates=["message", "callback_query"], drop_pending_updates=False,
                        bootstrap_retries=-1)      # Telegram injoignable au démarrage : on réessaie au lieu de s'arrêter
    except RuntimeError as exc:
        if not stopping.is_set():
            raise
        log.info("arrêt terminé (%s)", exc)            # arrêt demandé : fin de boucle anticipée sans conséquence
    lock.close()
    why = "demande" if stopping.is_set() else "signal"          # signal : systemd, VPS, mises à jour d'Ubuntu…
    run_state.arret(cfg.paths.data, why)
    log.info("processus terminé proprement (%s)", "arrêt demandé" if why == "demande" else "arrêt venu du système")
    return 0


STOPPING = threading.Event()          # arrêt demandé (mise à jour, redémarrage, nouveau bot) : la fin de boucle n'est pas un plantage


def run() -> int:
    """main() avec trace écrite dans data/logs/crash.log (en plus du journal systemd)."""
    try:
        return main()
    except SystemExit:
        raise
    except RuntimeError as exc:
        if STOPPING.is_set():                         # PTB peut lever « Event loop stopped… » pendant un arrêt demandé
            logging.getLogger("main").info("arrêt terminé (%s)", exc)
            return 0
        return _crash()
    except BaseException:
        return _crash()


def _crash() -> int:
    """Trace de l'exception en cours dans crash.log et bot.log."""
    import traceback
    txt = traceback.format_exc()
    if SECRETS is not None:
        txt = SECRETS.clean(txt)
    try:
        d = ROOT / "data" / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "crash.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n" + txt + "\n")
    except OSError:
        pass
    logging.getLogger("main").critical("arrêt sur erreur :\n%s", txt)
    print(txt, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(run())
