"""Configuration : config.toml (pydantic) + .env (token et chat_id autorisés)."""
from __future__ import annotations

import os
import re
import shutil
import tomllib
from pathlib import Path

from pydantic import BaseModel, Field


_MT5_ROOT = Path.home() / "mt5"


def default_common_files() -> Path:
    """Common\\Files de MT5 dans le préfixe Wine (fichiers d'échange bot ↔ EA)."""
    from mt5.wine import WineOptions, common_files
    return common_files(WineOptions())


class Paths(BaseModel):
    base: Path = _MT5_ROOT / "BASE"
    instances: Path = _MT5_ROOT / "instances"
    archives: Path = _MT5_ROOT / "archives"
    common_files: Path | None = None       # None → Common\Files dans le préfixe Wine
    data: Path = Path("data")              # base SQLite, logs, graphiques, verrou

    def common(self) -> Path:
        return self.common_files or default_common_files()


class MT5(BaseModel):
    terminal_exe: str = "terminal64.exe"
    pin_cpu: bool = True                   # Bot 4.12.0 : chaque terminal attaché à UN processeur (Wine : bien moins de CPU système)
    ea_name: str = "ScalpX_v5"             # EA dans MQL5\Experts (sans extension)
    ea_file: str = "ScalpX_v5.ex5"
    set_name: str = "scalpx_v5.set"        # dans MQL5\Presets
    symbol: str = "XAUUSD"
    period: str = "M5"
    profile: str = "Default"               # profil de graphiques MT5 que le bot VIDE dans chaque terminal avant le lancement (évite EURUSD, GBPUSD…)
    max_bars: int = 5000                   # Bot 3.10.0 : barres max par graphique (moins de calcul et de RAM ; 0 = réglage MT5 inchangé)
    default_server: str = ""
    servers: list[str] = Field(default_factory=list)


class Timing(BaseModel):
    heartbeat_stale_s: int = 30            # au-delà : heartbeat considéré ancien (🟠)
    create_timeout_s: int = 300           # Bot 3.6.2 : 5 min (VPS chargé : le terminal met plus de 2 min à charger l'EA)
    create_max_s: int = 600                # Bot 4.30.0 : délai prolongé jusque-là tant que MT5 progresse encore (plafond absolu)
    create_progress_s: int = 300           # … « progresse » = journal, Bases/ ou accounts.dat changés depuis moins de … s (Bot 4.32.0 : 300,
                                           # avant 90 : MT5 reste silencieux jusqu'à 239 s avant de se connecter)
    create_dead_s: int = 30                # création : terminal fermé depuis ce délai → échec tout de suite
    refused_s: int = 40                    # création : compte vu « non connecté » pendant ce délai → identifiants refusés
    stop_wait_s: int = 30                  # attente après FERMER_TERMINAL avant kill
    kill_after_s: int = 10                 # Bot 3.12.0 : arrêt forcé au bout de ce délai si le terminal n'est pas fermé (remplace stop_wait_s ; 0 = stop_wait_s)
    launch_group: int = 2                  # Bot 3.12.0 : terminaux lancés ensemble (lancer / redémarrer tous, mises à jour), puis attente du vert
    launch_stagger_s: int = 5              # écart entre deux lancements au démarrage
    ack_timeout_s: int = 20
    close500_wait_max_s: int = 300
    maintenance_wait_s: int = 600          # attente 0 position avant « en attente »
    deploy_wait_flat: bool = False         # mise à jour de l'EA : attendre la fin de la série (0 position) ? Non par défaut :
                                           # le terminal est relancé tout de suite, positions et ordres restent chez le broker
    deploy_retry_min: int = 15
    restarts_per_hour: int = 3
    muet_restart_s: int = 300              # terminal lancé mais EA muet (aucun heartbeat) depuis ce délai : relance forcée (0 = jamais)
    muet_load_s: int = 900                 # Bot 4.32.0 : même relance, mais pour un terminal dont l'EA n'a encore jamais répondu depuis son
                                           # lancement (chargement mesuré : 200 s en médiane, 390 s au plus avec 23 terminaux)
    park_at_500: bool = True               # Bot 4.15.0 : compte au seuil d'arrêt (ARRET_500, rien d'ouvert, solde ≥ seuil) → terminal arrêté
    park_low_capital: bool = True          # Bot 4.17.0 : capital insuffisant (solde < seuil de reprise, rien d'ouvert) → terminal arrêté (🟧)
    park_delay_s: int = 120                # … après ce délai de stabilité (notifications parties)
    park_low_probe_s: int = 1800           # Bot 4.18.1 : garé 🟧 (capital insuffisant) : relancé pour vérifier toutes les 30 min
    park_probe_s: int = 1200               # terminal « garé » relancé pour vérifier le retrait toutes les … s (bouton : tout de suite)
                                           # Bot 4.15.2 : une seule vérification à la fois ; 4.15.3 : 20 min
    sans_prix_restart_s: int = 300         # Bot 4.14.0 : EA vivant mais AUCUN prix reçu depuis ce délai alors que d'autres comptes
                                           # en reçoivent → relance forcée du terminal, puis confirmation au retour des prix (0 = jamais)
    mem_free_pct: int = 10                 # Bot 4.37.0 : mémoire libre du serveur sous ce % → un terminal ancien relancé à la fois (0 = jamais) ;
                                           # Bot 4.37.1 : 10 au lieu de 20, doublé tant que le serveur n'a pas de réserve sur le disque (swap)
    mem_every_s: int = 600                 # … un au plus toutes les 10 min
    mem_min_age_s: int = 21600             # … lancé depuis 6 h au moins (un terminal récent n'a presque rien à rendre)
    watchdog_interval_s: int = 15
    events_interval_s: int = 3
    status_interval_s: int = 5
    presets_check_s: int = 600             # Bot 3.10.0 : contrôle « robots conformes au preset ⭐ » (10 min, avant 5)
    verify_deploy_s: int = 120
    wait_online_limit_s: int = 0           # Bot 3.11.0 : attente d'un terminal relancé (mise à jour de l'EA, lancer / redémarrer tous) :
                                           # 0 = sans limite, le temps qu'il faut (abandon seulement si le terminal se ferme)


class Alerts(BaseModel):
    min_disk_gb: float = 2.0
    expected_currency: str = "EUR"
    silent_mode: bool = False              # silencieux : seules les alertes critiques sonnent
    batch_window_s: int = 4                # regroupement des notifications
    group_hold_s: int = 10                 # attente des messages identiques des autres comptes (une seule alerte pour tous)


class Dashboard(BaseModel):
    interval_s: int = 12                   # (ancien réglage, remplacé par refresh_s)
    refresh_s: int = 10                    # mise à jour du tableau de bord quand il est le dernier message
    repost_s: int = 300                    # recouvert par d'autres messages depuis 5 min : republié en bas (silencieux)
    page_size: int = 8


class Reports(BaseModel):
    daily_hour: int = 22
    timezone: str = "Europe/Paris"         # fuseau du rapport quotidien
    history_days: int = 30
    withdraw_reminder_hour: int = 10       # rappel quotidien des comptes au seuil d'arrêt qui attendent un retrait (-1 = jamais)


class Weekend(BaseModel):
    """Bot 4.21.0 : mode week-end (heure du fuseau reports.timezone ; jours 0 = lundi … 6 = dimanche)."""
    enabled: bool = True
    start_day: int = 5                     # samedi
    start_hour: int = 2
    start_min: int = 0
    end_day: int = 6                       # dimanche
    end_hour: int = 20
    end_min: int = 0


class Runtime(BaseModel):
    lock_port: int = 47653                 # verrou d'instance unique (127.0.0.1)
    log_level: str = "INFO"


class Update(BaseModel):
    github: str = ""                       # dépôt « propriétaire/nom » (public, sans jeton)
    branch: str = "main"
    settle_min: int = 2                    # un nouveau commit n'est proposé qu'après N minutes sans autre publication
    validated_only: bool = True            # ne télécharger que la branche « stable » (avancée par GitHub quand les tests passent)
    source: str = str(Path.home() / "scalpx" / "release")   # copie locale du paquet (GitHub)
    check_s: int = 60                      # vérification toutes les N secondes
    enabled: bool = True


class Backup(BaseModel):
    dir: str = ""                          # vide → data/backups
    hour: int = 3                          # sauvegarde quotidienne de l'historique (scalpx.db)
    keep: int = 14                         # nombre de sauvegardes conservées
    github: str = ""                       # dépôt de sauvegarde imposé ('' → choisi à l'activation : <login>/scalpx-sauvegarde)
    github_check_s: int = 300              # presets comparés à la dernière sauvegarde toutes les N secondes


class Backtest(BaseModel):
    folder: Path | None = None             # None → <dossier parent des instances>\backtest
    leverage: int = 500                    # effet de levier si le compte de référence ne le donne pas (EA < 7.2.0)
    gmt_winter: int = -99                  # décalage GMT du serveur en hiver (h) ; -99 = lu dans le calendrier exporté par l'EA
    us_dst: bool = True                    # le serveur du broker suit l'heure d'été américaine
    stall_min: int = 30                    # aucun progrès (journal MT5 ni avancement) pendant N min : test arrêté
    setup_stall_min: int = 5               # configuration du compte : abandon plus rapide
    poll_s: float = 4.0                    # lecture de l'avancement du testeur (le message Telegram est édité au plus toutes les 5 s)
    low_priority: bool = True              # testeur en priorité basse : les terminaux réels passent toujours avant
    free_cores: int = 1                    # Bot 3.6.2 : cœurs laissés au bot et aux comptes (le testeur ne les utilise pas)


class Wine(BaseModel):
    """MT5, MetaEditor et le testeur passent par Wine."""
    cmd: str = "wine"                      # commande Wine
    prefix: Path | None = None             # préfixe Wine (None → $WINEPREFIX, sinon ~/.wine)
    display: str = ":99"                   # écran virtuel Xvfb (service scalpx-xvfb)
    debug: str = "-all"                    # WINEDEBUG
    webview: bool = False                  # Bot 3.21.0 : pages web intégrées de MT5 (WebView2) ; coupées = ≈ 300 Mo de RAM gagnés par terminal
    auto_groups: bool = True               # Bot 4.34.0 : groupes de 4 sur un même processeur, essayés sur 4 comptes puis étendus si le gain est réel
    group_size: int = 0                    # Bot 4.10.0 : terminaux max par environnement Wine (un wineserver chacun) ; 0 = un seul.
                                           # Bot 4.11.0 : 0 par défaut (mesuré sans gain sur le VPS : terminaux regroupés)

    def options(self):
        from mt5.wine import WineOptions
        return WineOptions(cmd=self.cmd, prefix=self.prefix, display=self.display, debug=self.debug, webview=self.webview)


class Config(BaseModel):
    paths: Paths = Paths()
    mt5: MT5 = MT5()
    timing: Timing = Timing()
    alerts: Alerts = Alerts()
    dashboard: Dashboard = Dashboard()
    reports: Reports = Reports()
    weekend: Weekend = Weekend()
    runtime: Runtime = Runtime()
    update: Update = Update()
    backup: Backup = Backup()
    backtest: Backtest = Backtest()
    wine: Wine = Wine()

    # secrets (depuis .env, jamais depuis config.toml)
    token: str = ""
    backup_token: str = ""                 # BACKUP_TOKEN (.env) : jeton GitHub de l'utilisateur pour SA sauvegarde privée
    backup_repo: str = ""                  # BACKUP_REPO (.env) : <login>/scalpx-sauvegarde, choisi à l'activation (Bot 4.2.0)
    backup_key: str = ""                   # BACKUP_KEY (.env) : clé de chiffrement dérivée du mot de passe ('' = non chiffrée)
    healthcheck_url: str = ""              # HEALTHCHECK_URL (.env) : surveillance externe, ex. https://hc-ping.com/<uuid>
    allowed_chats: list[int] = Field(default_factory=list)


def parse_env(text: str) -> dict[str, str]:
    """Parse minimal d'un fichier .env (KEY=VALUE, # commentaires, guillemets facultatifs)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


TIMEOUT_MARK = "Bot 4.30.0"
_OLD_TIMEOUT = re.compile(rb"(?m)^([ \t]*create_timeout_s[ \t]*=[ \t]*)120(?=[ \t]*(?:#|\r?$))([^\r\n]*)")


def migrate_config(config_path: Path) -> str:
    """Bot 4.30.0 : config.toml n'est jamais recopié par les mises à jour ; l'ancien défaut livré `create_timeout_s = 120`
    (trop court : l'EA met jusqu'à 2 min à charger) passe à 300, une seule fois. Toute autre valeur, et un 120 remis ensuite à
    la main (la ligne porte alors la marque), sont respectés. Renvoie '' (rien à faire), 'ok' ou 'memoire' (non inscriptible)."""
    p = Path(config_path)
    try:
        raw = p.read_bytes()
    except OSError:
        return ""
    m = _OLD_TIMEOUT.search(raw)
    if m is None or TIMEOUT_MARK.encode() in m.group(2):
        return ""
    note = f"    # 300 depuis {TIMEOUT_MARK} (avant : 120, trop court)".encode()
    new = raw[:m.start()] + m.group(1) + b"300" + note + raw[m.end():]
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_bytes(new)
        shutil.copymode(p, tmp)
        os.replace(tmp, p)
    except OSError:
        return "memoire"
    return "ok"


def load_config(config_path: Path, env_path: Path | None = None) -> Config:
    """Charge config.toml puis .env (token, chat_id autorisés)."""
    raw = tomllib.loads(Path(config_path).read_text(encoding="utf-8-sig"))
    cfg = Config.model_validate(raw)
    env: dict[str, str] = {}
    env_path = env_path or Path(config_path).with_name(".env")
    if env_path.exists():
        env = parse_env(env_path.read_text(encoding="utf-8-sig"))
    cfg.token = env.get("TELEGRAM_TOKEN", os.environ.get("TELEGRAM_TOKEN", "")).strip()
    cfg.healthcheck_url = env.get("HEALTHCHECK_URL", os.environ.get("HEALTHCHECK_URL", "")).strip()
    cfg.backup_token = env.get("BACKUP_TOKEN", os.environ.get("BACKUP_TOKEN", "")).strip()
    cfg.backup_repo = env.get("BACKUP_REPO", os.environ.get("BACKUP_REPO", "")).strip()
    cfg.backup_key = env.get("BACKUP_KEY", os.environ.get("BACKUP_KEY", "")).strip()
    chats = env.get("ALLOWED_CHAT_IDS", env.get("CHAT_ID", os.environ.get("ALLOWED_CHAT_IDS", "")))
    cfg.allowed_chats = [int(x) for x in chats.replace(";", ",").split(",") if x.strip().lstrip("-").isdigit()]
    if cfg.paths.common_files is None:                         # Common\Files dans le préfixe Wine configuré
        from mt5.wine import common_files
        cfg.paths.common_files = common_files(cfg.wine.options())
    if not cfg.mt5.servers and cfg.mt5.default_server:
        cfg.mt5.servers = [cfg.mt5.default_server]
    return cfg
