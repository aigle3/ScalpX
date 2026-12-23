"""Bot 3.20.0 : 📄 création de plusieurs comptes depuis un fichier texte envoyé dans Telegram.

Une ligne par compte : `numéro:mot de passe:serveur` (lignes vides et « # » ignorées ; le mot de passe peut contenir
des « : » : numéro = 1er champ, serveur = dernier). Le fichier est effacé de la conversation dès réception ; les mots
de passe restent en mémoire le temps de la création puis sont oubliés (seul MT5 les mémorise, comme avec ➕). Bot 4.30.0 :
ceux des échecs restent en mémoire (jamais écrits) RETRY_S de plus, pour « 🔄 Réessayer les échecs » sans renvoyer le fichier.
Créations 2 par 2 ; chaque compte : copie de BASE, lancement, connexion — refusé
(mauvais mot de passe / serveur) au bout de ~40 s, abandonné sans signe de l'EA au bout de create_timeout_s (create_max_s si MT5 progresse encore) : aucune
création n'attend indéfiniment. Preset par défaut (⭐ actif) appliqué à chaque compte créé.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field

from core.ids import make_id, valid_login, valid_server

log = logging.getLogger(__name__)

MAX_LINES = 100
TTL_S = 600                                   # récapitulatif non confirmé : mots de passe oubliés après 10 min
RETRY_S = 1800                                # échecs : mots de passe gardés 30 min en mémoire
PARALLEL = 2                                  # créations 2 par 2


@dataclass
class Row:
    login: str
    password: str = field(repr=False)
    server: str
    line: int
    state: str = "⏸ en attente"
    ok: bool | None = None
    timing: str = ""


def parse(text: str) -> tuple[list[Row], list[str]]:
    """Texte → (comptes valides, erreurs lisibles SANS mot de passe). Doublons du fichier ignorés."""
    rows: list[Row] = []
    errors: list[str] = []
    seen: set[str] = set()
    for n, raw in enumerate((text or "").replace("\r", "").split("\n"), 1):
        line = raw.strip().lstrip("﻿")
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) < 3:
            errors.append(f"ligne {n} : format attendu numéro:mot de passe:serveur")
            continue
        login, server, pw = parts[0].strip(), parts[-1].strip(), ":".join(parts[1:-1])
        if not valid_login(login):
            errors.append(f"ligne {n} : numéro de compte invalide")
            continue
        if not valid_server(server):
            errors.append(f"ligne {n} ({login}) : nom de serveur invalide")
            continue
        if not pw:
            errors.append(f"ligne {n} ({login}) : mot de passe vide")
            continue
        key = make_id(login, server)
        if key in seen:
            errors.append(f"ligne {n} ({login}) : en double dans le fichier")
            continue
        seen.add(key)
        rows.append(Row(login, pw, server, n))
        if len(rows) >= MAX_LINES:
            errors.append(f"au-delà de {MAX_LINES} comptes : lignes suivantes ignorées")
            break
    return rows, errors


@dataclass
class Batch:
    token: str
    rows: list[Row]
    errors: list[str]
    skipped: list[str]
    created_at: float = field(default_factory=time.monotonic)

    def forget(self) -> None:
        for r in self.rows:
            r.password = ""

    def failed(self) -> list[Row]:
        """Échecs qu'on peut encore réessayer (mot de passe toujours en mémoire)."""
        return [r for r in self.rows if r.ok is False and r.password]


def retry_batch(b: Batch) -> Batch:
    """Nouveau lot avec les seuls échecs ; l'ancien oublie tout."""
    rows = [Row(r.login, r.password, r.server, r.line) for r in b.failed()]
    b.forget()
    return Batch(secrets.token_hex(4), rows, [], [])


def new_batch(rows: list[Row], errors: list[str], exists) -> Batch:
    """Comptes déjà présents sur ce serveur : retirés (signalés)."""
    keep, skipped = [], []
    for r in rows:
        if exists(make_id(r.login, r.server)):
            skipped.append(f"{r.login} @ {r.server} : existe déjà")
        else:
            keep.append(r)
    return Batch(secrets.token_hex(4), keep, errors, skipped)


def summary(b: Batch) -> str:
    from .render import esc
    lines = [f"📄 <b>{len(b.rows)} compte(s) à créer</b> <i>(fichier effacé de la conversation)</i>"]
    lines += [f"• <code>{esc(r.login)}</code> @ {esc(r.server)}" for r in b.rows[:40]]
    if len(b.rows) > 40:
        lines.append(f"… et {len(b.rows) - 40} autre(s)")
    if b.skipped:
        lines.append("\n⏭ <b>Ignorés</b>\n" + "\n".join("• " + esc(s) for s in b.skipped[:20]))
    if b.errors:
        lines.append("\n⚠️ <b>Lignes refusées</b>\n" + "\n".join("• " + esc(e) for e in b.errors[:20]))
    if b.rows:
        lines.append("\nChaque compte : copie de BASE, connexion, puis preset par défaut. Un mot de passe ou un serveur faux "
                     "est détecté en ~40 s ; sans signe de l'EA, abandon au bout de quelques minutes. Création 2 par 2.")
    return "\n".join(lines)


def progress_text(b: Batch, done: bool) -> str:
    from .render import esc
    ok = sum(1 for r in b.rows if r.ok)
    ko = sum(1 for r in b.rows if r.ok is False)
    head = (f"{'✅' if not ko else '⚠️'} <b>Création terminée</b> : {ok} connecté(s), {ko} échec(s)" if done else
            f"⏳ <b>Création des comptes</b> : {ok + ko}/{len(b.rows)}")
    slow = max((r for r in b.rows if r.timing), key=lambda r: int(r.timing.split(" ", 1)[0]), default=None) if done else None
    tail = f"\n⏱ Connexion MT5 la plus lente : {esc(slow.timing)}" if slow else ""
    for width in (200, 110, 60, 30, 15):                             # Telegram : 4096 caractères au plus
        txt = head + "\n" + "\n".join(f"• <code>{esc(r.login)}</code> @ {esc(r.server)} : {esc(r.state[:width])}"
                                      for r in b.rows[:60]) + tail
        if len(txt) <= 3700:
            break
    return txt


async def run(b: Batch, parallel: int, create, after_ok, edit, remember_server=None, tick_s: float = 3.0) -> None:
    """create(login, pw, server, progress) → CreateResult ; after_ok(iid) → ligne du preset ; edit(texte) met à jour
    le message de suivi (au plus toutes les tick_s secondes)."""
    sem = asyncio.Semaphore(max(1, min(4, parallel)))
    dirty = asyncio.Event()

    async def one(r: Row) -> None:
        async with sem:
            async def progress(t: str) -> None:
                r.state = t
                dirty.set()
            r.state = "📁 démarrage…"
            dirty.set()
            try:
                res = await create(r.login, r.password, r.server, progress)
            except Exception as exc:                             # jamais le mot de passe dans un message
                log.exception("création en lot %s", r.login)
                r.ok, r.state = False, f"❌ erreur : {type(exc).__name__}"
                dirty.set()
                return
            r.timing = getattr(res, "timing", "")
            if res.ok:
                r.password = ""                                  # oublié dès que le compte est connecté
                r.ok = True
                extra = ""
                try:
                    extra = await after_ok(res.iid)
                except Exception:
                    log.exception("preset du compte %s", res.iid)
                pos, orders = getattr(res, "positions", 0), getattr(res, "orders", 0)
                seen = f" · ⚠️ avait déjà {pos} position(s), {orders} ordre(s)" if pos or orders else ""
                r.state = "✅ connecté" + seen + (f" · {extra.strip()}" if extra else "")
                if remember_server:
                    remember_server(r.server)
            else:
                r.ok, r.state = False, f"❌ {res.message}"
            dirty.set()

    tasks = [asyncio.create_task(one(r)) for r in b.rows]

    async def refresher() -> None:
        while True:
            await dirty.wait()
            dirty.clear()
            try:
                await edit(progress_text(b, False))
            except Exception:
                log.debug("suivi de création non mis à jour", exc_info=True)
            await asyncio.sleep(tick_s)

    ref = asyncio.create_task(refresher())
    try:
        await asyncio.gather(*tasks)
    finally:
        ref.cancel()
        if not all(t.done() and not t.cancelled() for t in tasks):   # lot interrompu : rien n'est gardé
            b.forget()
    await edit(progress_text(b, True))
