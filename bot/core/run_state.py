"""Bot 4.28.0 : pourquoi le bot a-t-il redémarré ? (fichier data/run_state.json, écrit hors de la base)

Au démarrage, main.py lit l'état laissé par le processus précédent (`precedent()`), puis écrit le sien (« en cours »).
À l'arrêt propre, il note la cause : « demande » (mise à jour, bouton Redémarrer, nouveau bot) ou « signal » (arrêt
venu de l'extérieur : systemd, redémarrage du VPS, mises à jour automatiques d'Ubuntu). Un état resté « en cours » =
arrêt brutal (plantage, mémoire saturée, arrêt forcé). `cause()` en fait une phrase pour Telegram ; pour un arrêt par
signal, le journal apt (/var/log/apt/history.log) dit si Ubuntu venait d'installer des mises à jour (needrestart relance
alors les services qui utilisent les bibliothèques mises à jour, parfois plusieurs fois de suite).
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

FICHIER = "run_state.json"
APT_LOG = Path("/var/log/apt/history.log")
_PRECEDENT: dict | None = None


def _path(data: Path) -> Path:
    return Path(data) / FICHIER


def lire(data: Path) -> dict | None:
    try:
        d = json.loads(_path(data).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _ecrire(data: Path, d: dict) -> None:
    try:
        p = _path(data)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def demarrage(data: Path, now: float | None = None) -> dict | None:
    """Lit l'état du processus précédent (gardé pour `precedent()`), puis note « en cours » pour celui-ci."""
    global _PRECEDENT
    _PRECEDENT = lire(data)
    _ecrire(data, {"pid": os.getpid(), "debut": now if now is not None else time.time(), "etat": "en_cours"})
    return _PRECEDENT


def arret(data: Path, cause: str, now: float | None = None) -> None:
    """Arrêt propre : cause = « demande » ou « signal »."""
    d = lire(data) or {}
    d.update(etat="arrete", cause=cause, fin=now if now is not None else time.time())
    _ecrire(data, d)


def precedent() -> dict | None:
    return _PRECEDENT


def maj_apt(t0: float, t1: float, log: Path = APT_LOG) -> list[str]:
    """Paquets mis à jour par apt entre t0 et t1 (heure locale du serveur). Liste vide si rien ou journal illisible."""
    try:
        txt = log.read_text(encoding="utf-8", errors="replace")[-200_000:]
    except OSError:
        return []
    out: list[str] = []
    for bloc in txt.split("\n\n"):
        m = re.search(r"Start-Date:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})", bloc)
        if not m:
            continue
        try:
            t = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        if not (t0 <= t <= t1):
            continue
        for ligne in re.findall(r"^(?:Upgrade|Install):\s*(.+)$", bloc, flags=re.M):
            for nom in re.findall(r"([a-z0-9][a-z0-9+.\-]*)(?::[a-z0-9]+)?\s*\(", ligne):
                if nom not in out:
                    out.append(nom)
    return out


def cause(prev: dict | None, now: float | None = None, log: Path = APT_LOG) -> str:
    """Phrase sur l'arrêt précédent, "" si rien à signaler (premier démarrage, arrêt demandé)."""
    if not prev:
        return ""
    if prev.get("etat") == "en_cours":
        return "⚠️ arrêt brutal du bot précédent (plantage, mémoire saturée ou arrêt forcé du VPS)"
    if prev.get("cause") == "signal":
        fin = float(prev.get("fin") or now or time.time())
        pk = maj_apt(fin - 900, fin + 120, log)
        if pk:
            noms = ", ".join(pk[:4]) + (f" et {len(pk) - 4} autre(s)" if len(pk) > 4 else "")
            return (f"relancé par Ubuntu après ses mises à jour automatiques ({noms}) ; si l'écran virtuel a été relancé "
                    "aussi, les terminaux fermés reviennent 2 par 2")
        return "arrêté par le système (redémarrage du service ou du VPS)"
    return ""
