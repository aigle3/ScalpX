"""Bot 4.21.0 : mode week-end. Du samedi 02:00 au dimanche 20:00 (fuseau du rapport), tous les terminaux lancés sont
fermés pour libérer le VPS (marché fermé) ; le tableau de bord garde le dernier état de chaque compte, comme s'ils
tournaient encore (🌙). À la fin, les terminaux fermés par le week-end sont relancés 2 par 2.

État en base (meta) : weekend = "1" pendant le mode ; weekend_ids = comptes fermés par le week-end (JSON) ;
weekend_skip = horodatage jusqu'auquel le week-end en cours ne se réenclenche pas (sortie manuelle)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")


def _tz(name: str):
    try:
        return ZoneInfo(name or "Europe/Paris")
    except Exception:                                   # noqa: BLE001 : fuseau inconnu → Paris
        return ZoneInfo("Europe/Paris")


def _minutes(dt: datetime) -> int:
    """Minutes depuis lundi 00:00 (heure locale)."""
    return dt.weekday() * 1440 + dt.hour * 60 + dt.minute


def window(cfg) -> tuple[int, int]:
    w = cfg.weekend
    return (w.start_day % 7) * 1440 + w.start_hour * 60 + w.start_min, (w.end_day % 7) * 1440 + w.end_hour * 60 + w.end_min


def in_window(cfg, now: float | None = None) -> bool:
    """Vrai entre le début (samedi 02:00) et la fin (dimanche 20:00), heure locale."""
    m = _minutes(datetime.fromtimestamp(now if now is not None else time.time(), _tz(cfg.reports.timezone)))
    a, b = window(cfg)
    return a <= m < b if a <= b else (m >= a or m < b)


def is_weekend_day(cfg, now: float | None = None) -> bool:
    """Samedi ou dimanche (jour entier, heure locale), indépendamment des heures du mode week-end."""
    return datetime.fromtimestamp(now if now is not None else time.time(), _tz(cfg.reports.timezone)).weekday() >= 5


def end_ts(cfg, now: float | None = None) -> float:
    """Horodatage de la prochaine fin du week-end (dimanche 20:00)."""
    tz = _tz(cfg.reports.timezone)
    dt = datetime.fromtimestamp(now if now is not None else time.time(), tz)
    m = _minutes(dt)
    b = window(cfg)[1]
    delta = (b - m) % (7 * 1440) or 7 * 1440
    end = (dt.replace(second=0, microsecond=0) + timedelta(minutes=delta))
    return end.timestamp()


def end_label(cfg) -> str:
    w = cfg.weekend
    return f"{DAYS[w.end_day % 7]} {w.end_hour:02d}:{w.end_min:02d}"


def start_label(cfg) -> str:
    w = cfg.weekend
    return f"{DAYS[w.start_day % 7]} {w.start_hour:02d}:{w.start_min:02d}"


def active(db) -> bool:
    return db.meta_get("weekend") == "1"


def ids(db) -> set[str]:
    try:
        v = json.loads(db.meta_get("weekend_ids") or "[]")
        return {str(x) for x in v} if isinstance(v, list) else set()
    except ValueError:
        return set()


def set_ids(db, values) -> None:
    db.meta_set("weekend_ids", json.dumps(sorted(set(values))))


def banner(cfg) -> str:
    return f"💤 Terminaux fermés (marché fermé), relance automatique <b>{end_label(cfg)}</b>"
