"""Bot 4.31.0 : ⏱ mesure du démarrage des terminaux MT5 (pourquoi un terminal met-il longtemps à revenir ?).

À chaque lancement, un fil d'arrière-plan relève une fois par seconde, jusqu'à la connexion du compte, ce que le système
sait déjà (/proc, aucun droit administrateur, aucune commande) :
- terminal   : temps de calcul, temps passé à attendre un processeur libre (attaché à un seul processeur ou non) ;
- wineserver : unique pour tous les terminaux du bot, il ne travaille que sur UN processeur ;
- serveur    : temps processeur pris par l'hébergeur (« steal »), attentes disque et mémoire (PSI), échanges avec le swap ;
- réseau     : connexions ouvertes sans réponse, recherches DNS en cours ;
- ntsync     : réellement utilisé par Wine, ou seulement présent sur le serveur.

MESURE SEULEMENT : le lancement et la répartition des terminaux ne sont pas modifiés. verdict() ne cite que ce qui a été
mesuré ; sans signe net, il le dit.
"""
from __future__ import annotations

import html
import json
import logging
import os
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from core.fsio import atomic_write, read_json
from . import mt5log

log = logging.getLogger(__name__)
KEEP = 60                              # derniers lancements gardés
MAX_S = 600.0                          # mesure abandonnée au-delà
GONE_S = 30.0                          # terminal absent depuis ce délai : mesure terminée
SHARE = 0.25                           # une attente compte comme piste à partir de cette part du démarrage
PROC = Path("/proc")


@dataclass
class Launch:
    """Mesures d'un lancement (secondes, sauf mention). None = non mesurable sur ce serveur."""
    iid: str
    ts: int
    total_s: float = 0.0               # lancement → compte connecté
    ea_s: float | None = None          # lancement → premier signe de l'EA
    ok: bool = False
    stopped: bool = False              # terminal arrêté ou relancé avant la connexion
    together: int = 1                  # lancements en cours en même temps (maximum)
    running: int = 0                   # terminaux du bot en marche
    ncpu: int = 1
    cpu_pct: float = 0.0               # processeur du serveur, moyenne
    steal_pct: float = 0.0             # pris par l'hébergeur, moyenne
    term_cpu_s: float = 0.0            # calcul du terminal
    wait_cpu_s: float | None = None    # terminal prêt à travailler mais sans processeur libre (fil le plus gêné)
    wait_pin_s: float = 0.0            # … dont pendant qu'il était attaché à un seul processeur
    pinned_s: float = 0.0              # temps passé attaché à un seul processeur
    ws_cpu_s: float | None = None      # travail de wineserver
    ws_full_s: float = 0.0             # secondes où wineserver occupait ≥ 90 % d'un processeur
    io_s: float | None = None          # attentes disque sur le serveur (PSI)
    mem_s: float | None = None         # attentes mémoire (PSI)
    swap_mb: float = 0.0               # relu depuis le swap
    syn_s: float = 0.0                 # connexion ouverte sans réponse du serveur distant
    dns_s: float = 0.0                 # recherche DNS en cours
    ntsync_dev: bool = False           # /dev/ntsync présent
    ntsync_used: bool | None = None    # utilisé par Wine
    auth_s: int | None = None          # journal MT5 : 1re ligne → « authorized »
    gap_s: int | None = None           # … plus long silence
    gap_after: str = ""                # … ligne qui le précède
    group: int = 0                     # Bot 4.33.0 : groupe Wine (0 = environnement principal)
    waits: str = ""                    # ce que le fil principal attend dans le noyau (3 plus fréquents)


# ---------------------------------------------------------------- lecture de /proc
def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _psi(kind: str, proc: Path = PROC) -> float | None:
    """Total « some » en secondes, None si le noyau ne le donne pas."""
    for ln in _read(proc / "pressure" / kind).splitlines():
        if ln.startswith("some"):
            return int(ln.rsplit("total=", 1)[1]) / 1e6
    return None


def _cpu_total(proc: Path = PROC) -> tuple[int, int, int]:
    """(total, inactif, steal) en tics depuis le démarrage du serveur."""
    v = [int(x) for x in _read(proc / "stat").split("\n", 1)[0].split()[1:9]]
    v += [0] * (8 - len(v))
    return sum(v), v[3] + v[4], v[7]


def _proc_cpu(pid: int, proc: Path = PROC) -> float | None:
    """Temps processeur (s) consommé par un processus."""
    txt = _read(proc / str(pid) / "stat")
    if not txt:
        return None
    f = txt.rsplit(")", 1)[1].split()                  # le nom peut contenir des espaces
    return (int(f[11]) + int(f[12])) / os.sysconf("SC_CLK_TCK")


def _run_delays(pid: int, proc: Path = PROC) -> dict[str, float] | None:
    """Par fil d'exécution : temps (s) passé prêt à travailler sans obtenir de processeur (schedstat)."""
    out: dict[str, float] = {}
    try:
        for t in (proc / str(pid) / "task").iterdir():
            f = _read(t / "schedstat").split()
            if len(f) >= 2:
                out[t.name] = int(f[1]) / 1e9
    except OSError:
        pass
    return out or None


def _main_wait(pid: int, proc: Path = PROC) -> str:
    """Où dort le fil principal : fonction du noyau (« pipe » = réponse de wineserver, « ntsync » = autre fil ou événement…),
    « calcule » s'il ne dort pas, « ? » si le noyau ne le dit pas."""
    txt = _read(proc / str(pid) / "stat")
    if txt and txt.rsplit(")", 1)[1].split()[0] == "R":
        return "calcule"
    w = _read(proc / str(pid) / "wchan").strip()
    return w if w and w != "0" else "?"


def _swapin_pages(proc: Path = PROC) -> int:
    for ln in _read(proc / "vmstat").splitlines():
        if ln.startswith("pswpin "):
            return int(ln.split()[1])
    return 0


def _own_sockets(proc: Path = PROC) -> set[str]:
    """Sockets du bot lui-même (Telegram, GitHub) : à ne pas prendre pour celles de MT5."""
    out = set()
    try:
        for fd in (proc / "self" / "fd").iterdir():
            try:
                link = os.readlink(fd)
            except OSError:
                continue
            if link.startswith("socket:["):
                out.add(link[8:-1])
    except OSError:
        pass
    return out


def _net_waits(uid: int, proc: Path = PROC) -> tuple[bool, bool]:
    """(connexion TCP sans réponse, recherche DNS en cours) pour les programmes de l'utilisateur, bot exclu."""
    mine = _own_sockets(proc)

    def rows(name: str):
        for ln in _read(proc / "net" / name).splitlines()[1:]:
            f = ln.split()
            if len(f) > 9 and f[7] == str(uid) and f[9] not in mine:
                yield f
    syn = any(f[3] == "02" for n in ("tcp", "tcp6") for f in rows(n))
    dns = any(f[2].endswith(":0035") for n in ("udp", "udp6", "tcp", "tcp6") for f in rows(n))
    return syn, dns


def _uses_ntsync(pids: list[int], proc: Path = PROC) -> bool | None:
    """Un de ces processus tient-il un objet ntsync ? None si aucun n'est lisible."""
    seen = False
    for pid in pids:
        try:
            for fd in (proc / str(pid) / "fd").iterdir():
                try:
                    link = os.readlink(fd)
                except OSError:
                    continue
                seen = True
                if "ntsync" in link:
                    return True
        except OSError:
            continue
    return False if seen else None


def _wineserver(uid: int, prefix: Path | None = None) -> int | None:
    """wineserver du préfixe demandé ; sans préfixe : le premier trouvé."""
    from .procs import own_procs, wineserver_of
    for p in own_procs("name"):
        if (p.info.get("name") or "").lower() == "wineserver" and (prefix is None or wineserver_of(p, prefix)):
            return p.pid
    return None


# ---------------------------------------------------------------- relevé d'un lancement
class Sampler:
    """Un relevé par appel à tick() ; les compteurs du noyau sont cumulés dans Launch."""

    def __init__(self, rec: Launch, find_pid, clock=time.monotonic, prefix: Path | None = None) -> None:
        self.rec, self.find_pid, self.clock, self.prefix = rec, find_pid, clock, prefix
        self.uid = os.getuid()
        self.pid: int | None = None
        self.ws: int | None = None
        self.ticks = 0
        self.t0 = self.t = clock()
        self.cpu0 = self.cpu = _cpu_total()
        self.io0, self.mem0, self.swap0 = _psi("io"), _psi("memory"), _swapin_pages()
        self.term = self.wcpu = None
        self.delays: dict[str, float] | None = None
        self.gone_since: float | None = None
        self.waits: Counter[str] = Counter()
        rec.ncpu = os.cpu_count() or 1
        rec.ntsync_dev = Path("/dev/ntsync").exists()

    def tick(self) -> None:
        r, now = self.rec, self.clock()
        dt = now - self.t
        self.t, self.ticks = now, self.ticks + 1
        if dt <= 0:
            return
        # terminal
        cpu = _proc_cpu(self.pid) if self.pid else None
        if cpu is None:                                        # pas encore trouvé, ou processus remplacé
            self.pid = self.find_pid()
            self.term = _proc_cpu(self.pid) if self.pid else None
            self.delays = _run_delays(self.pid) if self.pid else None
            r.term_cpu_s += self.term or 0.0
        else:
            r.term_cpu_s += max(0.0, cpu - (self.term or 0.0))
            self.term = cpu
            new = _run_delays(self.pid)
            wait = 0.0
            if new:
                old = self.delays or {}
                wait = min(dt, max(v - old.get(k, 0.0) for k, v in new.items()))
                r.wait_cpu_s = (r.wait_cpu_s or 0.0) + wait
            self.delays = new
            try:
                if len(os.sched_getaffinity(self.pid)) == 1 and r.ncpu > 1:
                    r.pinned_s += dt
                    r.wait_pin_s += wait
            except OSError:
                pass
        if self.pid:
            self.waits[_main_wait(self.pid)] += 1
        self.gone_since = None if self.pid else (self.gone_since or now)
        # wineserver
        w = _proc_cpu(self.ws) if self.ws else None
        if w is None:
            self.ws = _wineserver(self.uid, self.prefix)
            self.wcpu = _proc_cpu(self.ws) if self.ws else None
        else:
            d = max(0.0, w - (self.wcpu or 0.0))
            self.wcpu = w
            r.ws_cpu_s = (r.ws_cpu_s or 0.0) + d
            if d >= 0.9 * dt:
                r.ws_full_s += dt
        # réseau
        syn, dns = _net_waits(self.uid)
        r.syn_s += dt if syn else 0.0
        r.dns_s += dt if dns else 0.0
        self.cpu = _cpu_total()
        if not r.ntsync_used and self.ticks % 5 == 0:
            u = _uses_ntsync([p for p in (self.pid, self.ws) if p])
            r.ntsync_used = u if u is not None else r.ntsync_used

    def gone(self) -> bool:
        return self.gone_since is not None and self.clock() - self.gone_since >= GONE_S

    def finish(self) -> None:
        r = self.rec
        r.total_s = self.clock() - self.t0
        tot = max(1, self.cpu[0] - self.cpu0[0])
        r.cpu_pct = 100.0 * (tot - (self.cpu[1] - self.cpu0[1])) / tot
        r.steal_pct = 100.0 * (self.cpu[2] - self.cpu0[2]) / tot
        io, mem = _psi("io"), _psi("memory")
        r.io_s = io - self.io0 if io is not None and self.io0 is not None else None
        r.mem_s = mem - self.mem0 if mem is not None and self.mem0 is not None else None
        r.swap_mb = (_swapin_pages() - self.swap0) * os.sysconf("SC_PAGE_SIZE") / 2**20
        n = sum(self.waits.values())
        r.waits = ", ".join(f"{k} {round(100 * v / n)} %" for k, v in self.waits.most_common(3))
        for f in fields(r):                                     # une décimale suffit
            v = getattr(r, f.name)
            if isinstance(v, float):
                setattr(r, f.name, round(v, 1))


class LaunchMeter:
    """Mesure chaque lancement dans son propre fil ; garde les KEEP derniers dans data/demarrages.json."""

    def __init__(self, path: Path, common: Path, period_s: float = 1.0, wine_prefix: Path | None = None) -> None:
        self.wine_prefix = wine_prefix                          # préfixe principal (None : wineserver quelconque)
        self.path, self.common, self.period_s = Path(path), Path(common), period_s
        self._lock = threading.Lock()
        self._active: dict[int, Launch] = {}
        self._n = 0
        data = read_json(self.path) or {}
        known = {f.name for f in fields(Launch)}
        self.rows: list[Launch] = []
        for d in data.get("lancements", []):
            try:
                self.rows.append(Launch(**{k: v for k, v in d.items() if k in known}))
            except (TypeError, AttributeError):
                continue

    def active(self) -> int:
        with self._lock:
            return len(self._active)

    def since(self, ts: float) -> list[Launch]:
        with self._lock:
            return [r for r in self.rows if r.ts >= int(ts)]

    def start(self, iid: str, folder: Path, find_pid, running: int = 0) -> threading.Thread:
        """À appeler juste avant le lancement. Ne lève jamais d'exception depuis le fil de mesure."""
        rec = Launch(iid, int(time.time()), running=running)
        marks = mt5log.mark(folder)
        self.cancel(iid)                                        # relancé : la mesure du lancement précédent est finie
        with self._lock:
            self._n += 1
            key = self._n
            self._active[key] = rec
            for r in self._active.values():
                r.together = max(r.together, len(self._active))
        t = threading.Thread(target=self._run, args=(key, rec, Path(folder), marks, find_pid), name=f"demarrage-{iid}", daemon=True)
        t.start()
        return t

    def cancel(self, iid: str) -> None:
        """Terminal arrêté : ses mesures en cours se terminent (sinon elles suivraient le lancement suivant)."""
        with self._lock:
            for r in self._active.values():
                if r.iid == iid and not r.ok:
                    r.stopped = True

    def _run(self, key: int, rec: Launch, folder: Path, marks: dict[str, int], find_pid) -> None:
        try:
            self._measure(rec, folder, marks, find_pid)
        except Exception:
            log.exception("mesure du démarrage %s", rec.iid)
        finally:
            with self._lock:
                self._active.pop(key, None)

    def _measure(self, rec: Launch, folder: Path, marks: dict[str, int], find_pid) -> None:
        from core.status import StatusReader
        status = StatusReader(self.common)                      # lecteur propre au fil (pas de cache partagé)
        prefix = None
        if self.wine_prefix is not None:
            from .groups import active_group, group_prefix
            rec.group = active_group(folder, self.wine_prefix)
            prefix = group_prefix(self.wine_prefix, rec.group) if rec.group else self.wine_prefix
        s = Sampler(rec, find_pid, prefix=prefix)
        while True:
            time.sleep(self.period_s)
            if rec.stopped:
                break
            s.tick()
            st = status.read(rec.iid)
            if st is not None and st.ts >= rec.ts - 2:
                if rec.ea_s is None:
                    rec.ea_s = s.clock() - s.t0
                if st.connecte:
                    rec.ok = True
                    break
            if s.gone() or s.clock() - s.t0 >= MAX_S:
                break
        s.finish()
        self._journal(rec, folder, marks)
        with self._lock:
            self.rows = (self.rows + [rec])[-KEEP:]
            data = {"lancements": [asdict(r) for r in self.rows]}
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(self.path, json.dumps(data, ensure_ascii=False))
            except OSError as exc:
                log.warning("mesure des démarrages non enregistrée : %s", exc)
        log.info("démarrage %s : %s", rec.iid, detail(rec))

    def _journal(self, rec: Launch, folder: Path, marks: dict[str, int]) -> None:
        """Phases lues dans le journal MT5 ; il peut être écrit avec retard : deux nouveaux essais."""
        if not rec.ok:
            return
        for wait in (0, 5, 15):
            time.sleep(wait * min(1.0, self.period_s))
            ph = mt5log.phases(mt5log.since(folder, marks))
            if ph:
                rec.auth_s, rec.gap_s, rec.gap_after = ph
                return


# ---------------------------------------------------------------- lecture des mesures
def _med(vals: list[float]) -> float:
    v = sorted(vals)
    n = len(v)
    return (v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2) if n else 0.0


@dataclass
class Clue:
    share: float                       # part du démarrage concernée (0 à 1)
    text: str
    hint: str = field(default="")


def clues(rows: list[Launch]) -> list[Clue]:
    """Attentes mesurées qui couvrent au moins SHARE du démarrage (médiane des lancements), la plus longue d'abord."""
    rows = [r for r in rows if r.ok and r.total_s > 0]
    if not rows:
        return []

    def share(get) -> float:
        vals = [min(1.0, get(r) / r.total_s) for r in rows if get(r) is not None]
        return _med(vals)
    out = []

    def add(s: float, text: str, hint: str = "", floor: float = SHARE) -> None:
        if s >= floor:
            out.append(Clue(s, text, hint))
    wait, pin = share(lambda r: r.wait_cpu_s), share(lambda r: r.wait_pin_s)
    add(wait, "le terminal attend un processeur libre", "surtout pendant qu'il est attaché à un seul processeur" if pin >= wait / 2 else "")
    add(share(lambda r: r.ws_full_s), "wineserver est à fond (il ne travaille que sur un processeur)")
    add(share(lambda r: r.term_cpu_s), "MT5 calcule lui-même")
    add(share(lambda r: r.io_s), "des programmes attendent le disque")
    add(share(lambda r: r.mem_s), "des programmes attendent de la mémoire", floor=0.1)
    add(share(lambda r: r.syn_s), "un serveur distant ne répond pas à la connexion")
    add(share(lambda r: r.dns_s), "la recherche d'adresse (DNS) traîne")
    steal = _med([r.steal_pct for r in rows]) / 100
    add(steal, "l'hébergeur reprend du temps processeur au VPS", floor=0.1)
    return sorted(out, key=lambda c: -c.share)


def verdict(rows: list[Launch]) -> list[str]:
    """Lignes en clair : ce qui a été mesuré, jamais une supposition."""
    ok = [r for r in rows if r.ok]
    if not ok:
        return ["Aucun démarrage complet mesuré."]
    found = clues(ok)
    out = [f"• <b>{round(100 * c.share)} % du temps</b> : {c.text}" + (f" ({c.hint})" if c.hint else "") for c in found]
    if not out:
        out.append("• Aucune attente nette côté processeur, wineserver, disque, mémoire ou connexion : MT5 attend autre chose.")
    gaps = [r for r in ok if r.gap_s is not None]
    if gaps:
        worst = max(gaps, key=lambda r: r.gap_s)
        out.append(f"• Plus long silence du journal MT5 : {worst.gap_s} s, après « {html.escape(worst.gap_after)} »")
    used = [r.ntsync_used for r in ok if r.ntsync_used is not None]
    if any(used):
        out.append("• ntsync : utilisé par Wine")
    elif not any(r.ntsync_dev for r in ok):
        out.append("• ntsync : absent de ce serveur")
    elif used:
        out.append("• ntsync : présent mais <b>pas utilisé</b> par Wine")
    return out


def detail(r: Launch) -> str:
    """Toutes les mesures d'un lancement, sur une ligne (journal du bot et rapport)."""
    n = lambda v: "?" if v is None else f"{v:.0f}"                                              # noqa: E731
    return (f"{'connecté en' if r.ok else 'arrêté avant la connexion, après' if r.stopped else 'NON connecté après'} {n(r.total_s)} s (EA {n(r.ea_s)} s) ; {r.together} ensemble, "
            f"{r.running} en marche{f', groupe {r.group}' if r.group else ''} ; CPU {n(r.cpu_pct)} %, steal {n(r.steal_pct)} % ; calcul {n(r.term_cpu_s)} s, attente processeur "
            f"{n(r.wait_cpu_s)} s (dont attaché {n(r.wait_pin_s)} s sur {n(r.pinned_s)} s) ; wineserver {n(r.ws_cpu_s)} s, à fond "
            f"{n(r.ws_full_s)} s ; disque {n(r.io_s)} s, mémoire {n(r.mem_s)} s, swap {n(r.swap_mb)} Mo ; connexion {n(r.syn_s)} s, "
            f"DNS {n(r.dns_s)} s ; journal MT5 {n(r.auth_s)} s, silence {n(r.gap_s)} s ; fil principal : {r.waits or '?'}")


def report(rows: list[Launch], label=lambda iid: iid) -> str:
    """Message Telegram : durée, cause mesurée, un compte par ligne, puis le détail du plus lent."""
    esc = html.escape
    if not rows:
        return ("⏱ <b>Démarrage des terminaux</b>\n\nRien de mesuré pour l'instant : redémarre un compte ou tous les terminaux, "
                "puis reviens ici.")
    ok = [r for r in rows if r.ok]
    lines = ["⏱ <b>Démarrage des terminaux</b>"]
    if ok:
        t = [r.total_s for r in ok]
        lines.append(f"{len(ok)} mesuré(s) : <b>{_med(t):.0f} s</b> en médiane, de {min(t):.0f} à {max(t):.0f} s")
    lines += ["", "<b>Où passe le temps</b>", *verdict(rows), "", "<b>Par compte</b>"]
    lines += [f"{esc(label(r.iid))} : " + (f"{r.total_s:.0f} s" if r.ok else f"⏹ arrêté avant la connexion, après {r.total_s:.0f} s" if r.stopped
                                                else f"❌ pas connecté après {r.total_s:.0f} s") for r in rows[-30:]]
    slow = max(rows, key=lambda r: r.total_s)
    lines += ["", f"<b>Détail du plus lent</b> ({esc(label(slow.iid))})", esc(detail(slow))]
    return "\n".join(lines)
