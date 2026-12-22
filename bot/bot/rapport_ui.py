"""Bot 4.22.0 : 📄 Rapport PDF (📈 Rapports → 📄 Rapport PDF) : choix de la date de début, puis PDF consolidé
de tous les comptes jusqu'à maintenant (modèle sombre, toujours le même ; seules les données changent)."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime

from core import rapport_data as rd

log = logging.getLogger("scalpx.rapport")

CHOIX = (("7", "7 j"), ("30", "30 j"), ("90", "90 j"), ("182", "6 mois"), ("365", "1 an"))


def _tz(router):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(router.ctx.cfg.reports.timezone)
    except Exception:
        return None


def debut_du_mois(now: float, tz=None, annee: bool = False) -> int:
    """Minuit du 1er du mois (ou du 1er janvier si annee) dans le fuseau des rapports."""
    d = datetime.fromtimestamp(now, tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return int((d.replace(month=1) if annee else d).timestamp())


def parse_debut(text: str, now: float, tz=None) -> int | None:
    """« 15/11/2026 », « 15/11/26 », « 15/11 » (année en cours, ou précédente si la date est à venir) → minuit de ce
    jour (fuseau des rapports). None si non reconnue ou pas dans le passé."""
    t = text.strip().replace("-", "/").replace(".", "/").replace(" ", "")
    today = datetime.fromtimestamp(now, tz)
    d = None
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            d = datetime.strptime(t, fmt)
            break
        except ValueError:
            pass
    if d is None:
        try:
            d = datetime.strptime(f"{t}/{today.year}", "%d/%m/%Y")
            if d.date() > today.date():
                d = d.replace(year=today.year - 1)
        except ValueError:
            return None
    d = d.replace(tzinfo=tz) if tz else d
    ts = int(d.timestamp())
    return ts if ts < now else None


def borner(since: int, now: float) -> tuple[int, bool]:
    """Début ramené à MAX_JOURS jours au plus (historique des soldes conservé). Renvoie (début, raccourci ?)."""
    lim = int(now) - rd.MAX_JOURS * 86400
    return (lim, True) if since < lim else (since, False)


async def picker(router) -> None:
    rows = [[(lbl, f"pdf:{k}") for k, lbl in CHOIX],
            [("🗓 Ce mois-ci", "pdf:m"), ("🗓 Cette année", "pdf:y"), ("♾ Tout", "pdf:all")],
            [("📅 Autre date…", "pdf:date"), ("👛 Ma poche et wallet", "pdf:poche")],
            [("✖ Fermer", "pdf:close")]]
    await router.sender.send(router.chat_id,
                             "📄 <b>Rapport PDF</b> — tous les comptes, de la date choisie jusqu'à maintenant.\n"
                             f"Choisis le début (historique disponible : {rd.MAX_JOURS} jours au plus).", rows, True)


async def on_cb(router, p: list[str], message_id: int = 0) -> str:
    sub = p[1] if len(p) > 1 else "close"
    now = time.time()
    if sub == "close":
        router.awaiting_pdf = ""
        if message_id:
            await router.sender.delete(router.chat_id, message_id)
        return ""
    if sub == "date":
        router.awaiting_pdf = "date"
        await router.sender.send(router.chat_id, "📅 Envoie la <b>date de début</b> : JJ/MM/AAAA (ou JJ/MM).", None, True)
        return ""
    if sub in ("poche", "pdep", "pret", "pwal", "pund", "pcent"):
        return await poche_cb(router, sub)
    if sub in ("m", "y"):
        since = debut_du_mois(now, _tz(router), annee=sub == "y")
    elif sub == "all":
        since = router.ctx.db.first_balance_ts() or int(now) - rd.MAX_JOURS * 86400
    elif sub.isdigit() and 1 <= int(sub) <= rd.MAX_JOURS:
        since = int(now) - int(sub) * 86400
    else:
        return "Période inconnue"
    router._bg(envoyer(router, since))
    return "⏳ Rapport PDF en préparation…"


async def on_text(router, text: str, mode: str = "date") -> None:
    now = time.time()
    if mode in ("dep", "ret", "wal"):
        await poche_text(router, text, mode)
        return
    since = parse_debut(text, now, _tz(router))
    if since is None:
        router.awaiting_pdf = "date"
        await router.sender.send(router.chat_id, "❌ Date non reconnue (ou à venir) : JJ/MM/AAAA, ex. 01/11/2026.", None, True)
        return
    await envoyer(router, since)


def construire(router, since: int, now: int) -> bytes:
    """Collecte + rendu (hors de la boucle du bot)."""
    from core import rapport_pdf
    views = router.ctx.views()
    preset = getattr(router.dash.store, "active", "") or ""
    data = rd.collecter(router.ctx.db, views, since, now, router.ctx.cfg.reports.timezone, preset)
    if not data["comptes"]:
        raise ValueError("aucun historique de solde sur cette période")
    return rapport_pdf.generer(data)


async def envoyer(router, since: int) -> None:
    if getattr(router, "_pdf_busy", False):                 # un rapport à la fois (CPU du VPS)
        await router.sender.send(router.chat_id, "⏳ Un rapport PDF est déjà en préparation : il arrive.", None, True)
        return
    router._pdf_busy = True
    try:
        await _envoyer(router, since)
    finally:
        router._pdf_busy = False


async def _envoyer(router, since: int) -> None:
    now = int(time.time())
    since, cut = borner(int(since), now)
    tz = _tz(router)
    d0 = datetime.fromtimestamp(since, tz)
    d1 = datetime.fromtimestamp(now, tz)
    msg = f"⏳ Rapport PDF du {d0:%d/%m/%Y} au {d1:%d/%m/%Y} en préparation…"
    if cut:
        msg += f"\nℹ️ Début ramené au {d0:%d/%m/%Y} : historique conservé {rd.MAX_JOURS} jours."
    await router.sender.send(router.chat_id, msg, None, True)
    try:
        pdf = await asyncio.to_thread(construire, router, since, now)
    except Exception as exc:
        log.exception("rapport PDF")
        await router.sender.send(router.chat_id, f"❌ Rapport PDF impossible : {exc}", [[("✖ Fermer", "d:close")]], True)
        return
    name = f"ScalpX_rapport_{d0:%Y-%m-%d}_{d1:%Y-%m-%d}.pdf"
    await router.sender.document(router.chat_id, pdf, name,
                                 f"📄 Rapport consolidé · {d0:%d/%m/%Y} → {d1:%d/%m/%Y}")



# ------------------------------------------------------------------ 📑 relevé du courtier (Bot 4.29.0)
async def releve_recu(router, document) -> None:
    """Fichier « ScalpX_releve… » envoyé au bot : complète l'historique une fois pour toutes (core/releve.py)."""
    from core import releve
    fermer = [[("✖ Fermer", "pdf:close")]]
    if getattr(router, "_releve_busy", False):
        await router.sender.send(router.chat_id, "⏳ Un relevé est déjà en cours d'import.", None, True)
        return
    router._releve_busy = True
    try:
        if (document.file_size or 0) > 20 * 2**20:
            raise ValueError("fichier trop gros (20 Mo au plus)")
        blob = bytes(await (await document.get_file()).download_as_bytearray())
        d = await asyncio.to_thread(releve.lire, blob)
        if d is None:
            raise ValueError("ce n'est pas un relevé ScalpX")
        await router.sender.send(router.chat_id, "⏳ Relevé du courtier reçu : l'historique du bot est complété…", None, True)
        r = await asyncio.to_thread(releve.importer, router.ctx.db, d, router.ctx.cfg.paths.data)
    except Exception as exc:
        log.exception("import du relevé")
        await router.sender.send(router.chat_id, f"❌ Relevé non importé : {_esc(exc)}", fermer, True)
        return
    finally:
        router._releve_busy = False
    await router.sender.send(router.chat_id, releve_texte(router, r),
                             [[("📄 Rapport PDF depuis le début", "pdf:all")]] + fermer, True)


def releve_texte(router, r: dict) -> str:
    tz = _tz(router)
    if not r["comptes"]:
        return "⚠️ Aucun compte du relevé n'est connu du bot : aucun historique de compte ajouté."
    d0, d1 = (datetime.fromtimestamp(r[k], tz) for k in ("premier", "fin"))
    t = (f"✅ <b>Historique complété</b> avec le relevé du courtier, du {d0:%d/%m/%Y} au {d1:%d/%m/%Y}.\n"
         f"• {r['comptes']} compte(s) · {r['mouvements']} dépôts, retraits et corrections (à la place des {r['remplaces']} "
         f"notés par le bot)\n• {r['ajoutes']} soldes ajoutés · {r['corriges']} soldes corrigés\n"
         f"• {r['poche']} mouvement(s) de ta poche ajouté(s) (ceux déjà saisis sont gardés)\n\n"
         "C'est fait une fois pour toutes : les prochains rapports s'en servent, et le wallet est calculé tout seul.")
    if r["inconnus"]:
        t += "\n\n⚠️ Comptes du relevé inconnus du bot, ignorés : " + ", ".join(r["inconnus"])
    return t


# ------------------------------------------------------------------ 👛 ta poche et le wallet du courtier (Bot 4.25.0)
def _esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def poche_texte(router) -> str:
    from core import poche
    d = poche.lire(router.ctx.db)
    b = poche.bilan(d, time.time())
    tz = _tz(router)
    lignes = ["👛 <b>Ta poche et le wallet</b>",
              "Ce qui sort vraiment de ta poche (carte, virement) ou revient sur ta banque, en <b>vrais euros</b>. Les "
              "dépôts et retraits des comptes MT5 passent par le wallet du courtier : ce n'est que de l'argent qui circule.", ""]
    for m in d["mouvements"][-12:]:
        when = datetime.fromtimestamp(m["ts"], tz).strftime("%d/%m/%Y %H:%M")
        lignes.append(f"{'➕' if m['montant'] > 0 else '➖'} {when} : {abs(m['montant']):.2f}")
    if len(d["mouvements"]) > 12:
        lignes.append(f"… {len(d['mouvements']) - 12} plus ancien(s)")
    if not d["mouvements"]:
        lignes.append("Aucun mouvement saisi.")
    lignes += ["", f"Mis de ta poche : <b>{b['depots']:.2f}</b> · retiré vers ta banque : <b>{b['retraits']:.2f}</b>",
               "Wallet : " + (f"<b>{b['wallet']:.2f}</b> (au {datetime.fromtimestamp(b['wallet_ts'], tz):%d/%m %H:%M})"
                              if b["wallet_ts"] else "non renseigné")]
    if b["wallet_ts"]:
        lignes.append("<i>Le rapport part de ce solde et y ajoute tout seul les retraits et dépôts faits depuis.</i>")
    cent = d.get("cent")
    devise = next((v.st.devise for v in router.ctx.views() if v.st and v.st.devise), "")
    auto = poche.est_cent({"cent": None}, devise)
    lignes.append("🪙 Comptes cent (montants MT5 en centimes, ÷ 100 dans le rapport) : <b>"
                  + ("oui" if cent else "non" if cent is False else f"auto ({'oui' if auto else 'non'} pour {devise or '?'})") + "</b>")
    return "\n".join(lignes)


def _poche_kb():
    return [[("➕ Dépôt de ma poche", "pdf:pdep"), ("➖ Retrait vers ma banque", "pdf:pret")],
            [("👛 Solde du wallet", "pdf:pwal"), ("↩️ Annuler la dernière saisie", "pdf:pund")],
            [("🪙 Comptes cent : changer", "pdf:pcent")],
            [("✖ Fermer", "pdf:close")]]


async def poche_cb(router, sub: str) -> str:
    from core import poche
    if sub == "pund":
        what = poche.annuler(router.ctx.db)
        await router.sender.send(router.chat_id, (f"↩️ Annulé : {what}.\n\n" if what else "Rien à annuler.\n\n")
                                 + poche_texte(router), _poche_kb(), True)
        return ""
    if sub == "poche":
        await router.sender.send(router.chat_id, poche_texte(router), _poche_kb(), True)
        return ""
    if sub == "pcent":                                     # auto → oui → non → auto
        cur = poche.lire(router.ctx.db).get("cent")
        poche.regler_cent(router.ctx.db, True if cur is None else (False if cur else None))
        await router.sender.send(router.chat_id, poche_texte(router), _poche_kb(), True)
        return ""
    router.awaiting_pdf = {"pdep": "dep", "pret": "ret", "pwal": "wal"}[sub]
    if sub == "pwal":
        ask = ("👛 Envoie le <b>solde actuel du wallet</b> du courtier, ex. <code>41.70</code>.\n"
               "(Après un dépôt ou un retrait, attends que le bot l'ait annoncé.)")
    else:
        quoi = "dépôts faits depuis ta poche (carte, virement)" if sub == "pdep" else "retraits arrivés sur ta banque"
        ask = (f"Envoie les <b>{quoi}</b>, une ligne par mouvement : date, heure (facultative) et montant.\n"
               "<code>29/10/2026 00:11 10\n12/11/2026 01:31 10</code>")
    await router.sender.send(router.chat_id, ask, None, True)
    return ""


async def poche_text(router, text: str, mode: str) -> None:
    from core import poche
    now = time.time()
    try:
        if mode == "wal":
            v = float(re.sub(r"[^\d.,-]", "", text).replace(",", ".") or "x")
            if v < 0:
                raise ValueError(text.strip())
            poche.regler_wallet(router.ctx.db, v, now)
            msg = f"✅ Wallet : {v:.2f}."
        else:
            lignes = poche.parse_lignes(text, now, _tz(router))
            n = poche.ajouter(router.ctx.db, lignes, 1 if mode == "dep" else -1)
            msg = f"✅ {n} {'dépôt(s)' if mode == 'dep' else 'retrait(s)'} ajouté(s)" + (
                f" ({len(lignes) - n} déjà connu(s))" if n < len(lignes) else "") + "."
    except ValueError as exc:
        router.awaiting_pdf = mode
        await router.sender.send(router.chat_id, f"❌ Non reconnu : <code>{_esc(exc)}</code>\nRenvoie le texte corrigé.",
                                 None, True)
        return
    await router.sender.send(router.chat_id, msg + "\n\n" + poche_texte(router), _poche_kb(), True)
