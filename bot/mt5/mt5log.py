"""Bot 4.30.0 : lecture du journal d'un terminal MT5 (logs/AAAAMMJJ.log) depuis un lancement donné.

- exposure() : « terminal synchronized with … : 1 positions, 7 orders, … » → (positions, ordres) du compte, tous robots
  et tous symboles confondus (l'EA, lui, ne compte que les siens) ;
- phases()   : combien de temps MT5 a mis à se connecter, et où il est resté le plus longtemps silencieux ;
- Activity   : le terminal travaille-t-il encore (journal, Bases/ ou accounts.dat qui changent) ?

MT5 peut écrire son journal avec retard (tampon) : l'absence d'une ligne ne prouve rien.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

_SYNC = re.compile(r"synchronized with\b.*?:\s*(\d+)\s+positions?,\s*(\d+)\s+orders?", re.I)
_TIME = re.compile(r"\b(\d{2}):(\d{2}):(\d{2})\.(\d{3})\b")


def _sub(folder: Path, *names: str) -> Path | None:
    """Sous-dossier / fichier sans tenir compte de la casse (Wine écrit « logs », « Logs », « Config », « config »…)."""
    cur = Path(folder)
    for n in names:
        try:
            hit = next((p for p in cur.iterdir() if p.name.lower() == n.lower()), None)
        except OSError:
            return None
        if hit is None:
            return None
        cur = hit
    return cur


def _logs(folder: Path) -> list[Path]:
    d = _sub(folder, "logs")
    return sorted(d.glob("*.log")) if d is not None else []


def mark(folder: Path) -> dict[str, int]:
    """Taille de chaque journal avant un lancement (BASE copié apporte ses propres journaux : à ignorer)."""
    out = {}
    for f in _logs(folder):
        try:
            out[f.name] = f.stat().st_size
        except OSError:
            pass
    return out


def since(folder: Path, marks: dict[str, int]) -> str:
    """Texte ajouté aux journaux du terminal depuis mark()."""
    out = []
    for f in _logs(folder):
        try:
            with open(f, "rb") as h:
                head = h.read(2)
                h.seek(marks.get(f.name, 0))
                raw = h.read()
        except OSError:
            continue
        if head in (b"\xff\xfe", b"\xfe\xff") or head[1:2] == b"\x00":
            out.append(raw.decode("utf-16-be" if head == b"\xfe\xff" else "utf-16-le", "ignore").lstrip("\ufeff"))
        else:
            out.append(raw.decode("utf-8", "ignore").lstrip("\ufeff"))
    return "\n".join(out)


def exposure(text: str) -> tuple[int, int] | None:
    """(positions, ordres) à la 1re synchronisation du compte : avant que le robot lancé ici ait pu ouvrir quoi que ce soit.
    None si la ligne n'est pas (encore) écrite."""
    m = _SYNC.search(text)
    return (int(m.group(1)), int(m.group(2))) if m else None


def phases(text: str) -> tuple[int, int, str] | None:
    """(secondes entre la 1re ligne et « authorized », plus long silence avant, texte de la ligne qui le précède)."""
    prev = first = None
    before = ""
    gap, where = 0.0, ""
    for ln in text.splitlines():
        m = _TIME.search(ln)
        if not m:
            continue
        h, mi, s, ms = map(int, m.groups())
        t = h * 3600 + mi * 60 + s + ms / 1000
        if first is None:
            first = t
        elif t < prev:                                   # minuit, ou deux fichiers
            return None
        elif t - prev > gap:
            gap, where = t - prev, before
        prev, before = t, ln[m.end():].strip()
        if "authorized on" in ln.lower():
            return int(t - first), int(gap), " ".join(where.split())[:90]
    return None


class Activity:
    """Depuis combien de temps plus rien ne change dans le dossier du terminal (comparaison d'empreintes : aucune horloge
    de fichier comparée à celle du bot)."""

    def __init__(self, folder: Path, clock=time.monotonic) -> None:
        self.folder, self.clock = Path(folder), clock
        self._sig = self._signature()
        self._changed = clock()

    def _signature(self) -> tuple[int, int, int]:
        newest = size = n = 0
        roots = [_sub(self.folder, "logs"), _sub(self.folder, "MQL5", "Logs"), _sub(self.folder, "Bases"),
                 _sub(self.folder, "Config", "accounts.dat")]
        for root in roots:
            if root is None:
                continue
            files = [root] if root.is_file() else (Path(d) / f for d, _, fs in os.walk(root) for f in fs)
            for f in files:
                try:
                    st = f.stat()
                except OSError:
                    continue
                n += 1
                size += st.st_size
                newest = max(newest, st.st_mtime_ns)
        return newest, size, n

    def quiet_s(self) -> float:
        """Secondes écoulées depuis le dernier changement constaté."""
        sig = self._signature()
        if sig != self._sig:
            self._sig, self._changed = sig, self.clock()
        return self.clock() - self._changed
