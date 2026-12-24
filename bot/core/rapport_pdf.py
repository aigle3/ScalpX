"""📄 Rapport PDF consolidé (tous les comptes) sur une période — modèle sombre (Bot 4.22.0, revu en 4.24.0).

Rendu seul (aucun accès au bot) : `generer(data)` → octets du PDF. `data` est préparé par core/rapport_data.py
(voir son en-tête : types de mouvements, comptes vidés, issues des objectifs).
Pages : synthèse · performance · risques · comptes · fiches · réglages et mouvements.
Dépendance : reportlab (requirements.txt) ; polices DejaVu fournies par matplotlib.
"""
from __future__ import annotations

import io
import threading
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates          # noqa: E402
import matplotlib.pyplot as plt            # noqa: E402
import matplotlib.ticker                   # noqa: E402

from core.rapport_data import ENGAGE, SIGNE    # noqa: E402

try:                                       # absent tant que la mise à jour n'a pas installé la bibliothèque
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas
    DISPONIBLE = True
except ImportError:                        # pragma: no cover
    DISPONIBLE = False

MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
SYMBOLES = {"EUR": "€", "USD": "$", "GBP": "£", "CHF": "CHF", "JPY": "¥"}
NATURE = {"initial": "Solde déjà présent au début du suivi", "apport": "Compte ouvert (dépôt initial)", "depot": "Rechargement", "recharge_vide": "Rechargement après compte vidé",
          "correction": "Correction solde négatif (courtier)", "retrait": "Retrait", "sortie": "Compte supprimé",
          "transfert_out": "Transfert interne →", "transfert_in": "Transfert interne ←"}
PARAMS_MAX = 20                            # lignes d'historique des réglages affichées
SEMAINES_DES = 120                         # au-delà de 120 jours, barres par semaine
_LOCK = threading.Lock()                   # devise du rapport en cours (rendus l'un après l'autre)
_CUR = "€"
_FONTS = False

TH = dict(bg="#0B0F17", card="#121826", border="#1F2633", fg="#8B95A7", fg_fort="#E6EAF2", grid="#1F2633",
          c1="#38BDF8", c2="#A78BFA", pos="#22C55E", neg="#F43F5E", warn="#F59E0B", gold="#EAB308", zebra="#0F1521")


def _polices() -> None:
    global _FONTS
    if _FONTS:
        return
    d = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
    pdfmetrics.registerFont(TTFont("F", str(d / "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont("FB", str(d / "DejaVuSans-Bold.ttf")))
    pdfmetrics.registerFont(TTFont("FM", str(d / "DejaVuSansMono.ttf")))
    _FONTS = True


# ---------------------------------------------------------------- formats
def eur(v, signe=False):
    s = f"{abs(v):,.2f}".replace(",", " ").replace(".", ",") + " " + _CUR
    if v < 0:
        return "−" + s
    return ("+" + s) if signe else s


def eur0(v, signe=False):
    """Montant court : sans centimes au-delà de 1000 (comptes cent convertis : petits montants gardés précis)."""
    if abs(v) < 1000:
        return eur(v, signe and v != 0)
    s = f"{abs(v):,.0f}".replace(",", " ") + " " + _CUR
    if v < 0:
        return "−" + s
    return ("+" + s) if signe and v > 0 else s


def _axe(v, _=None):
    d = 2 if abs(v) < 10 and v != int(v) else (1 if abs(v) < 100 and v != int(v) else 0)
    return f"{v:,.{d}f}".replace(",", " ").replace(".", ",") + " " + _CUR


def taux(v):
    """Taux d'objectifs : jamais arrondi à 100 % s'il en manque un (99,9 % au plus)."""
    return "100 %" if v >= 100 else f"{min(v, 99.9):.1f}".replace(".", ",") + " %"


def pct(v, signe=True):
    s = f"{abs(v):.1f}".replace(".", ",") + " %"
    return ("−" if v < 0 else ("+" if signe else "")) + s


def dfr(d, heure=False):
    s = f"{d.day} {MOIS[d.month - 1]} {d.year}"
    return s + d.strftime(" %H:%M") if heure else s


def couleur(v):
    return TH["pos"] if v >= 0 else TH["neg"]


# ---------------------------------------------------------------- calculs
def params_hist(data):
    """Historique des réglages : [{"date", "seuil_min", "seuil_max", "preset"}] (le dernier = actuel)."""
    h = data.get("params") or [dict(date=data["debut"], seuil_min=data.get("seuil_min", 0),
                                    seuil_max=data.get("seuil_max", 0), preset=data.get("preset", ""))]
    return sorted(h, key=lambda p: p["date"])


def calculer(data):
    """Tous les indicateurs du rapport."""
    c = [(x[0], x[1], x[2] if len(x) > 2 else x[1]) for x in data["courbe"]]
    mv = sorted(data["mouvements"], key=lambda m: m["date"])
    k = {"courbe": c}
    k["cap_debut"], k["cap_fin"], k["eq_fin"] = c[0][1], c[-1][1], c[-1][2]
    k["latent"] = k["eq_fin"] - k["cap_fin"]
    som = Counter()
    for m in mv:
        som[m["type"]] += m["montant"]
    k["som"] = som
    k["entrees"] = sum(v for t, v in som.items() if SIGNE.get(t, 0) > 0)
    k["sorties"] = sum(v for t, v in som.items() if SIGNE.get(t, 0) < 0)
    k["resultat"] = k["cap_fin"] - k["cap_debut"] - k["entrees"] + k["sorties"]
    k["params"] = params_hist(data)
    k["smin"], k["smax"] = k["params"][-1]["seuil_min"], k["params"][-1]["seuil_max"]

    # argent net engagé : capital du début + entrées − sorties de l'utilisateur (hors courtier, hors transferts)
    net = k["cap_debut"]
    k["net_pts"] = [(data["debut"], net)]
    k["net_max"], k["net_max_date"] = net, data["debut"]
    for m in mv:
        if m["type"] in ENGAGE:
            net += SIGNE[m["type"]] * m["montant"]
            k["net_pts"].append((m["date"], net))
            if net > k["net_max"]:
                k["net_max"], k["net_max_date"] = net, m["date"]
    k["net_pts"].append((data["fin"], net))
    k["net_fin"] = net
    k["rendement"] = 100 * k["resultat"] / k["net_max"] if k["net_max"] > 0 else None

    # performance (solde − entrées + sorties cumulées) : fournie par la collecte (exacte compte par compte), sinon
    # recalculée ici ; drawdown en € et en % de l'argent présent au sommet + entrées depuis (sur l'équité)
    flux = [(m["date"], SIGNE[m["type"]] * m["montant"]) for m in mv]
    if all(len(x) >= 5 for x in data["courbe"]):
        perf = [x[3] for x in data["courbe"]]
        perf_eq = [x[4] for x in data["courbe"]]
    else:
        perf, perf_eq, cum, i = [], [], 0.0, 0
        for t, b, e in c:
            while i < len(flux) and flux[i][0] <= t:
                cum += flux[i][1]
                i += 1
            perf.append(b - cum)
            perf_eq.append(e - cum)
    k["perf"] = perf
    entrees = sorted((t, v) for t, v in flux if v > 0)
    pic = None
    pic_cap = depuis = 0.0
    pic_t = data["debut"]
    k["dd_du"] = k["dd_au"] = None                            # sommet et creux de la plus forte baisse
    k["dd_courbe"], k["dd_eur"], k["dd_pct"], j = [], 0.0, 0.0, 0
    for (t, _, e), p in zip(c, perf_eq):
        while j < len(entrees) and entrees[j][0] <= t:
            depuis += entrees[j][1]
            j += 1
        if pic is None or p >= pic:
            pic, pic_cap, depuis, pic_t = p, e, 0.0, t
        k["dd_courbe"].append(p - pic)
        if p - pic < k["dd_eur"]:
            k["dd_eur"] = p - pic
            k["dd_du"], k["dd_au"] = pic_t, t
            base = pic_cap + depuis
            k["dd_pct"] = max(-100.0, 100 * (p - pic) / base) if base > 0 else -100.0

    # résultat par jour (et la pire journée en % du capital présent ce jour-là) et par mois
    jour, cap_j = {}, {}
    for (t, b, _), p in zip(c, perf):
        j = t.date()
        if j not in jour:
            jour[j], cap_j[j] = [p, p], b
        jour[j][1] = p
    pnl_j, prev = [], perf[0]
    for j in sorted(jour):
        pnl_j.append((j, jour[j][1] - prev))
        prev = jour[j][1]
    k["pnl_jour"] = pnl_j
    actifs = [x for x in pnl_j if abs(x[1]) > 0.01]
    k["jours_pos"] = sum(1 for x in actifs if x[1] > 0)
    k["jours_neg"] = sum(1 for x in actifs if x[1] < 0)
    k["meilleur_j"] = max(pnl_j, key=lambda x: x[1])
    k["pire_j"] = min(pnl_j, key=lambda x: x[1])
    base = cap_j.get(k["pire_j"][0], 0) or 0
    k["pire_pct"] = 100 * k["pire_j"][1] / base if base > 0 else None
    mois = defaultdict(float)
    for j, v in pnl_j:
        mois[(j.year, j.month)] += v
    k["pnl_mois"] = sorted(mois.items())

    cs = data["comptes"]
    k["nb_comptes"] = len(cs)
    k["cycles"] = sum(x["cycles"] for x in cs)
    for key, src in (("obj_ok", "objectifs_ok"), ("obj_rates", "objectifs_rates"), ("obj_perdus", "objectifs_perdus"),
                     ("obj_interrompus", "objectifs_interrompus"), ("obj_en_cours", "objectifs_en_cours")):
        k[key] = sum(x.get(src, 0) for x in cs)
    issues = k["obj_ok"] + k["obj_rates"] + k["obj_perdus"]
    k["obj_taux"] = 100 * k["obj_ok"] / issues if issues else 0
    k["lances"] = int(data.get("objectifs_lances") or 0)

    vid = data.get("vidages", [])
    k["vidages"] = vid
    k["vid_nb"] = len(vid)
    k["vid_comptes"] = len({v["compte"] for v in vid})
    k["vid_cout"] = sum(v["perte"] for v in vid)
    par_jour = Counter(v["date"].date() for v in vid)
    k["vid_jour"] = par_jour.most_common(1)[0] if par_jour else None
    k["transferts"] = [m for m in mv if m["type"] == "transfert_out"]
    k["symboles"] = data.get("symboles") or {}
    k["nb_jours"] = (data["fin"].date() - data["debut"].date()).days + 1
    p = data.get("poche")                       # 👛 argent réellement sorti de la poche, et wallet du courtier
    k["poche"] = p
    if p:
        k["total"] = k["cap_fin"] + p["wallet"]
        k["total_eq"] = k["eq_fin"] + p["wallet"]                 # positions ouvertes comprises
        k["gain_total"] = k["total"] - p["net"]
        k["gain_total_eq"] = k["total_eq"] - p["net"]
        k["multiple"] = k["total"] / p["net"] if p["net"] > 0 else None
    return k


# ---------------------------------------------------------------- graphiques
def _png(fig, dpi=200):
    b = io.BytesIO()
    fig.savefig(b, format="png", dpi=dpi, transparent=True)
    plt.close(fig)
    b.seek(0)
    return ImageReader(b)


def _axes(ax):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(TH["grid"])
    ax.tick_params(colors=TH["fg"], labelsize=7, length=0)
    ax.grid(axis="y", color=TH["grid"], lw=0.6)
    ax.set_axisbelow(True)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(_axe))


def _xdates(ax, n_jours):
    if n_jours <= 3:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m %Hh"))
    else:
        ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=8))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m" if n_jours <= 180 else "%m/%y"))


def graph_capital(data, k, w, h):
    """Capital total (solde), équité, performance réelle ; retraits, rechargements, comptes vidés, réglages, ajouts."""
    c = k["courbe"]
    t = [x[0] for x in c]
    v = [x[1] for x in c]
    e = [x[2] for x in c]
    fig, ax = plt.subplots(figsize=(w, h))
    lo = min(v + e + k["perf"])
    ax.fill_between(t, v, lo, color=TH["c1"], alpha=0.12, lw=0)
    ax.plot(t, v, color=TH["c1"], lw=1.6, label="Capital total (solde)")
    ax.plot(t, e, color=TH["c1"], lw=0.7, alpha=0.55, label="Équité (positions ouvertes)")
    ax.plot(t, k["perf"], color=TH["c2"], lw=1.2, ls="--", label="Performance réelle (+ sorties − entrées)")

    def y_at(d):
        return next((vv for tt, vv, _ in c if tt >= d), v[-1])
    for m in data["mouvements"]:
        if m["type"] in ("retrait", "sortie"):
            ax.scatter(m["date"], y_at(m["date"]), marker="v", s=14, color=TH["neg"], zorder=5)
        elif m["type"] in ("depot", "recharge_vide"):
            ax.scatter(m["date"], y_at(m["date"]), marker="^", s=14, color=TH["pos"], zorder=5)
    for vd in k["vidages"]:
        ax.scatter(vd["date"], y_at(vd["date"]), marker="x", s=22, color=TH["warn"], zorder=6)
    top = max(v + e + k["perf"]) * 1.06
    for p in k["params"][1:]:
        if data["debut"] < p["date"] <= data["fin"]:
            ax.axvline(p["date"], color=TH["warn"], lw=0.9, ls=":")
            ax.text(p["date"], top, f" max {eur0(p['seuil_max'])}", color=TH["warn"], fontsize=6, va="top")
    ajouts = Counter(cp["date_ajout"].date() for cp in data["comptes"]
                     if cp.get("date_ajout") and data["debut"] < cp["date_ajout"] <= data["fin"])
    for d, n in ajouts.items():
        x = datetime.combine(d, datetime.min.time())
        ax.axvline(x, color=TH["gold"], lw=0.7, ls="--", alpha=0.7)
        ax.text(x, top * 0.965, f" +{n} compte" + ("s" if n > 1 else ""), color=TH["gold"], fontsize=5.5, va="top")
    ax.scatter([], [], marker="v", s=14, color=TH["neg"], label="Retrait")
    ax.scatter([], [], marker="^", s=14, color=TH["pos"], label="Rechargement")
    ax.scatter([], [], marker="x", s=22, color=TH["warn"], label="Compte vidé")
    ax.plot([], [], color=TH["warn"], ls=":", label="Changement de réglage")
    ax.plot([], [], color=TH["gold"], ls="--", label="Compte ajouté")
    _axes(ax)
    _xdates(ax, k["nb_jours"])
    ax.set_ylim(lo - abs(lo) * 0.05 - 1, top * 1.01 + 1)
    ax.legend(fontsize=5.8, frameon=False, loc="upper left", labelcolor=TH["fg"], ncol=4, bbox_to_anchor=(0, -0.08))
    fig.tight_layout(pad=0.3)
    return _png(fig)


def graph_ligne(t, v, w, h, n_jours, col, fill=True, step=False, hline=None):
    fig, ax = plt.subplots(figsize=(w, h))
    if step:
        ax.step(t, v, where="post", color=col, lw=1.2)
        if fill:
            ax.fill_between(t, v, 0, step="post", color=col, alpha=0.18, lw=0)
    else:
        ax.plot(t, v, color=col, lw=0.9)
        if fill:
            ax.fill_between(t, v, 0, color=col, alpha=0.3, lw=0)
    if hline is not None:
        ax.axhline(hline[0], color=TH["warn"], lw=0.8, ls=":")
        ax.text(t[0], hline[0], " " + hline[1], color=TH["warn"], fontsize=6, va="bottom")
    _axes(ax)
    _xdates(ax, n_jours)
    fig.tight_layout(pad=0.3)
    return _png(fig)


def pnl_barres(k):
    """Résultat par jour, ou par semaine (lundi) pour une longue période. Renvoie (dates, valeurs, largeur)."""
    if k["nb_jours"] <= SEMAINES_DES:
        return [x[0] for x in k["pnl_jour"]], [x[1] for x in k["pnl_jour"]], 0.75
    sem = defaultdict(float)
    for j, v in k["pnl_jour"]:
        sem[j - timedelta(days=j.weekday())] += v
    js = sorted(sem)
    return js, [sem[j] for j in js], 5.0


def graph_pnl(k, w, h):
    j, v, larg = pnl_barres(k)
    fig, ax = plt.subplots(figsize=(w, h))
    ax.bar(j, v, color=[couleur(x) for x in v], width=larg)
    ax.axhline(0, color=TH["grid"], lw=0.8)
    _axes(ax)
    _xdates(ax, k["nb_jours"])
    fig.tight_layout(pad=0.3)
    return _png(fig)


def graph_mois(k, w, h):
    n = len(k["pnl_mois"])
    lab = [f"{MOIS[m - 1]}\n{a}" if n <= 8 else f"{m:02d}/{a % 100:02d}" for (a, m), _ in k["pnl_mois"]]
    v = [x[1] for x in k["pnl_mois"]]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.bar(lab, v, color=[couleur(x) for x in v], width=0.55)
    if n <= 8:
        for i, x in enumerate(v):
            ax.text(i, x, eur0(x, True), ha="center", va="bottom" if x >= 0 else "top", fontsize=6.5, color=TH["fg_fort"])
    ax.axhline(0, color=TH["grid"], lw=0.8)
    _axes(ax)
    if n > 8:
        ax.tick_params(axis="x", labelrotation=90, labelsize=5.5)
        step = max(1, n // 12)
        for i, t in enumerate(ax.get_xticklabels()):
            t.set_visible(i % step == 0)
    lo, hi = min(0, min(v)) * 1.25, max(0, max(v)) * 1.25
    ax.set_ylim(lo, hi if hi > lo else lo + 1)
    fig.tight_layout(pad=0.3)
    return _png(fig)


def graph_donut(parts, w, centre):
    """parts : [(valeur, couleur)] ; anneau gris si tout est à zéro."""
    vals = [p for p in parts if p[0] > 0] or [(1, TH["grid"])]
    fig, ax = plt.subplots(figsize=(w, w))
    ax.pie([p[0] for p in vals], colors=[p[1] for p in vals], startangle=90, counterclock=False,
           wedgeprops=dict(width=0.28, edgecolor="none"))
    ax.text(0, 0.08, centre, ha="center", va="center", fontsize=15, color=TH["fg_fort"], fontweight="bold")
    ax.text(0, -0.22, "atteints", ha="center", va="center", fontsize=7, color=TH["fg"])
    ax.set_aspect("equal")
    fig.tight_layout(pad=0)
    return _png(fig)


def res_cpt(x):
    return x["solde_fin"] - x["solde_debut"] - x["depots"] + x["retraits"]


def graph_barres_comptes(data, w, h):
    cs = sorted(data["comptes"], key=res_cpt)
    noms = [(str(x["numero"])[-6:] if str(x["numero"]).isdigit() else str(x["numero"])[:12]) for x in cs]
    v = [res_cpt(x) for x in cs]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.barh(noms, v, color=[couleur(x) for x in v], height=0.65)
    ax.axvline(0, color=TH["grid"], lw=0.8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.spines["left"].set_color(TH["grid"])
    ax.spines["bottom"].set_color(TH["grid"])
    ax.tick_params(colors=TH["fg"], labelsize=7 if len(cs) <= 30 else 5, length=0)
    ax.grid(axis="x", color=TH["grid"], lw=0.6)
    ax.set_axisbelow(True)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(_axe))
    fig.tight_layout(pad=0.3)
    return _png(fig)


def graph_spark(cpt, k, data, w, h):
    """Mini-courbe d'un compte, avec ses seuils min / max (qui suivent les réglages)."""
    cb = cpt.get("courbe") or [(data["debut"], cpt["solde_debut"]), (data["fin"], cpt["solde_fin"])]
    t = [x[0] for x in cb]
    v = [x[1] for x in cb]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.fill_between(t, v, 0, color=TH["c1"], alpha=0.12, lw=0)
    ax.plot(t, v, color=TH["c1"], lw=1.1)
    ps = k["params"]
    for key, col in (("seuil_max", TH["warn"]), ("seuil_min", TH["neg"])):
        xs, ys = [], []
        for i, p in enumerate(ps):
            a = max(p["date"], t[0])
            b = ps[i + 1]["date"] if i + 1 < len(ps) else t[-1]
            if b < t[0]:
                continue
            xs += [a, b]
            ys += [p[key], p[key]]
        ax.plot(xs, ys, color=col, lw=0.7, ls="--")
    ax.set_ylim(0, max(v + [ps[-1]["seuil_max"], 1]) * 1.08)
    ax.set_xlim(data["debut"], data["fin"])
    ax.axis("off")
    fig.tight_layout(pad=0)
    return _png(fig, dpi=150)


# ---------------------------------------------------------------- dessin
def txt(c, x, y, s, size=9, font="F", color="#000000", align="l"):
    c.setFont(font, size)
    c.setFillColor(HexColor(color))
    if align == "r":
        c.drawRightString(x, y, s)
    elif align == "c":
        c.drawCentredString(x, y, s)
    else:
        c.drawString(x, y, s)


def rect(c, x, y, w, h, fill, r=0, stroke=None):
    c.setFillColor(HexColor(fill))
    if stroke:
        c.setStrokeColor(HexColor(stroke))
        c.setLineWidth(0.6)
    if r:
        c.roundRect(x, y, w, h, r, fill=1, stroke=1 if stroke else 0)
    else:
        c.rect(x, y, w, h, fill=1, stroke=1 if stroke else 0)


def line(c, x1, y1, x2, y2, color, w=0.5):
    c.setStrokeColor(HexColor(color))
    c.setLineWidth(w)
    c.line(x1, y1, x2, y2)


def table(c, x, y, cols, rows, size=7.5, rh=15, zebra=True, header=True):
    """cols = [(titre, largeur, align)] ; rows = [cells] ou (cells, couleurs). Renvoie le y final."""
    xs, cx = [], x
    for _, w, _ in cols:
        xs.append(cx)
        cx += w
    tw = cx - x
    if header:
        for (t, w, a), xx in zip(cols, xs):
            txt(c, xx + (w - 4 if a == "r" else 4), y - rh + 9, t, size - 0.5, "FB", TH["fg"], a)
        y -= rh
        line(c, x, y + 4, x + tw, y + 4, TH["border"], 0.8)
    for i, r in enumerate(rows):
        cells, colors = (r if isinstance(r, tuple) else (r, [None] * len(r)))
        if zebra and i % 2 == 1:
            rect(c, x, y - rh + 4, tw, rh, TH["zebra"])
        for (t, w, a), xx, s, col in zip(cols, xs, cells, colors):
            txt(c, xx + (w - 4 if a == "r" else 4), y - rh + 9, s, size, "F", col or TH["fg_fort"], a)
        y -= rh
    return y


def carte(c, x, y, w, h, titre=None):
    rect(c, x, y, w, h, TH["card"], 8, TH["border"])
    if titre:
        txt(c, x + 12, y + h - 18, titre.upper(), 7, "FB", TH["fg"])


def kpi(c, x, y, w, h, label, val, col, sub=None):
    carte(c, x, y, w, h)
    txt(c, x + 10, y + h - 16, label.upper(), 6.3, "FB", TH["fg"])
    txt(c, x + 10, y + h - 36, val, 13 if len(val) < 12 else 11, "FB", col)
    if sub:
        txt(c, x + 10, y + 8, sub, 6.1, "F", TH["fg"])


def statut_sym(s):
    return {"actif": ("●", TH["pos"]), "garé": ("P", TH["c1"]), "sous_min": ("●", TH["warn"]),
            "weekend": ("☾", TH["fg"]), "arrêté": ("■", TH["fg"]), "supprimé": ("✕", TH["neg"])}.get(s, ("●", TH["fg"]))


def legende_statuts(c, x, y):
    for i, (s, lb) in enumerate([("actif", "actif"), ("garé", "garé (max atteint)"), ("sous_min", "sous le minimum")]):
        sym, col = statut_sym(s)
        txt(c, x + i * 95, y, sym, 7, "FB", col)
        txt(c, x + i * 95 + 9, y, lb, 6.5, "F", TH["fg"])


def fond(c, W, H):
    rect(c, 0, 0, W, H, TH["bg"])


def periode_txt(data, k):
    s = f"{dfr(data['debut'])} → {dfr(data['fin'])}"
    return s


def entete(c, W, H, data, k, titre, m):
    txt(c, m, H - 34, "SCALPX", 13, "FB", TH["c1"])
    txt(c, m + 62, H - 34, titre, 13, "F", TH["fg_fort"])
    txt(c, W - m, H - 30, periode_txt(data, k), 8, "FB", TH["fg_fort"], "r")
    seuils = (f"seuils actuels {eur0(k['smin'])} → {eur0(k['smax'])}" if k["smax"] > 0 else "seuils inconnus")
    cent = " · comptes cent : montants en vrais euros (÷ 100)" if data.get("cent") else ""
    txt(c, W - m, H - 41, f"{k['nb_comptes']} comptes · preset {k['params'][-1]['preset']} · {seuils}{cent}", 6.5, "F", TH["fg"], "r")
    line(c, m, H - 50, W - m, H - 50, TH["border"], 0.8)


def pied(c, W, page, total, m):
    line(c, m, 30, W - m, 30, TH["grid"])
    txt(c, m, 19, f"ScalpX · rapport consolidé · généré le {dfr(datetime.now(), True)}", 6.5, "F", TH["fg"])
    txt(c, W - m, 19, f"{page} / {total}", 6.5, "F", TH["fg"], "r")


def passage(c, x, y, w, k, data, lh=12.2):
    s = k["som"]
    rows = [(f"Capital au {dfr(data['debut'])}", eur(k["cap_debut"]), TH["fg_fort"])]
    for typ, lb, col in (("initial", "+ Soldes déjà présents au début du suivi", TH["gold"]),
                         ("apport", "+ Comptes ouverts ensuite (dépôt initial)", TH["gold"]),
                         ("depot", "+ Rechargements volontaires", TH["pos"]),
                         ("recharge_vide", "+ Rechargements après compte vidé", TH["warn"]),
                         ("correction", "+ Corrections solde négatif (courtier)", TH["warn"])):
        if s[typ] or typ == "depot":                          # lignes vides masquées (la carte reste lisible)
            rows.append((lb, eur(s[typ], True), col))
    rows.append(("− Retraits" + (" et comptes supprimés" if s["sortie"] else ""), eur(-(s["retrait"] + s["sortie"])), TH["neg"]))
    ecart = s["transfert_in"] - s["transfert_out"]
    if s["transfert_out"]:
        rows.append((f"± Transferts internes ({eur0(s['transfert_out'])} déplacés)", eur(ecart, True), TH["c1"]))
    rows.append(("+ Résultat de trading", eur(k["resultat"], True), couleur(k["resultat"])))
    for lb, v, col in rows:
        txt(c, x, y, lb, 7.4, "F", TH["fg"])
        txt(c, x + w, y, v, 7.4, "FB", col, "r")
        y -= lh
    line(c, x, y + lh - 4, x + w, y + lh - 4, TH["fg"], 0.6)
    txt(c, x, y, f"= Capital (solde) au {dfr(data['fin'])}", 8, "FB", TH["fg_fort"])
    txt(c, x + w, y, eur(k["cap_fin"]), 8, "FB", TH["fg_fort"], "r")
    y -= lh
    txt(c, x, y, "   Équité (positions ouvertes comprises)", 7, "F", TH["fg"])
    txt(c, x + w, y, f"{eur(k['eq_fin'])} · latent {eur(k['latent'], True)}", 7, "F", couleur(k["latent"]), "r")


def lignes_comptes(data):
    rows = []
    for x in sorted(data["comptes"], key=lambda z: -res_cpt(z)):
        r = res_cpt(x)
        sym, sc = statut_sym(x["statut"])
        d = x.get("date_ajout")
        aj = d.strftime("%d/%m") if d and data["debut"] < d <= data["fin"] else "—"
        lat = x.get("equite_fin", x["solde_fin"]) - x["solde_fin"]
        nobj = x["objectifs_ok"] + x["objectifs_rates"] + x.get("objectifs_perdus", 0)
        vid = x.get("vidages", 0)
        rows.append(([sym, str(x["numero"]), aj, eur0(x["solde_debut"]), eur0(x["depots"]), eur0(x["retraits"]),
                      eur0(x["solde_fin"]), eur0(lat, True), eur0(r, True), str(x["cycles"]), f"{x['objectifs_ok']}/{nobj}",
                      str(vid) if vid else "—", eur0(x.get("dd_eur", 0))],
                     [sc, None, TH["gold"] if aj != "—" else TH["fg"], None, None, None, None,
                      couleur(lat) if abs(lat) >= 0.5 else TH["fg"], couleur(r), None, None,
                      TH["warn"] if vid else TH["fg"], TH["neg"] if x.get("dd_eur", 0) < 0 else TH["fg"]]))
    return rows


def wallet_libelle(pk):
    """« Wallet estimé » dès qu'un mouvement a suivi la dernière saisie, sinon « Wallet au JJ/MM »."""
    if pk.get("wallet_estime"):
        return "Wallet estimé"
    return "Wallet" + (f" au {pk['wallet_date']:%d/%m}" if pk.get("wallet_date") else "")


def wallet_note(pk):
    """D'où vient le wallet estimé (vide s'il n'a pas bougé depuis la saisie)."""
    if not pk.get("wallet_estime"):
        return ""
    s = f"Wallet estimé : {eur(pk['wallet_saisi'])} saisis le {pk['wallet_date']:%d/%m}, {eur(pk['wallet_depuis'], True)} depuis"
    return s + (f" (il manque {eur(pk['wallet_manque'])})" if pk["wallet_manque"] else "")


def dd_dates(k):
    """« du 27/11 au 01/12 » (ou « le 01/12 ») : du sommet au creux de la plus forte baisse."""
    if k["dd_du"] is None:
        return "aucune baisse"
    a, b = f"{k['dd_du']:%d/%m}", f"{k['dd_au']:%d/%m}"
    return f"le {b}" if a == b else f"du {a} au {b}"


def depuis_debut(k):
    """Le rapport part (presque) de zéro : le capital au-delà de l'argent net engagé vient alors des gains."""
    return k["cap_debut"] <= 0.1 * k["net_max"]


def ligne_total(k, data):
    lat = k["latent"]
    return (["", f"TOTAL · {k['nb_comptes']}", "", eur0(k["cap_debut"]), eur0(k["entrees"]), eur0(k["sorties"]),
             eur0(k["cap_fin"]), eur0(lat, True), eur0(k["resultat"], True), str(k["cycles"]),
             f"{k['obj_ok']}/{k['obj_ok'] + k['obj_rates'] + k['obj_perdus']}", str(k["vid_nb"]) if k["vid_nb"] else "—",
             "—"], [None] * 13)                                # la baisse de l'ensemble n'est pas la somme des comptes


def lignes_mouvements(data):
    rows = []
    for m in sorted(data["mouvements"], key=lambda m: m["date"], reverse=True):
        sg = SIGNE[m["type"]]
        nat = NATURE[m["type"]] + (f" {m['autre']}" if m.get("autre") else "")
        col = TH["c1"] if m["type"].startswith("transfert") else (TH["warn"] if m["type"] in ("correction", "recharge_vide")
                                                                  else couleur(sg))
        rows.append(([dfr(m["date"], True), str(m["compte"]), nat, eur(sg * m["montant"], True)], [None, None, None, col]))
    return rows


def lignes_params(k):
    rows, prev = [], None
    for p in k["params"]:
        if prev is None:
            ch = "Réglages en début de période"
        else:
            d = []
            if p["seuil_max"] != prev["seuil_max"]:
                d.append(f"max {eur0(prev['seuil_max'])} → {eur0(p['seuil_max'])}")
            if p["seuil_min"] != prev["seuil_min"]:
                d.append(f"min {eur0(prev['seuil_min'])} → {eur0(p['seuil_min'])}")
            if p["preset"] != prev["preset"]:
                d.append(f"preset {prev['preset']} → {p['preset']}")
            ch = " · ".join(d) or "—"
        rows.append(([dfr(p["date"], True), eur0(p["seuil_min"]), eur0(p["seuil_max"]), p["preset"], ch],
                     [None, TH["neg"], TH["warn"], None, TH["fg_fort"]]))
        prev = p
    return rows


def fiche_compte(c, x, y, w, h, cpt, k, data):
    carte(c, x, y, w, h)
    r = res_cpt(cpt)
    sym, sc = statut_sym(cpt["statut"])
    txt(c, x + 10, y + h - 17, sym, 8, "FB", sc)
    txt(c, x + 21, y + h - 17, str(cpt["numero"]), 8.5, "FM", TH["fg_fort"])
    d = cpt.get("date_ajout")
    if d and data["debut"] < d <= data["fin"]:
        txt(c, x + w - 10, y + h - 17, f"ajouté le {d.strftime('%d/%m')}", 6.3, "F", TH["gold"], "r")
    txt(c, x + 10, y + h - 36, eur(cpt["solde_fin"]), 12, "FB", TH["fg_fort"])
    txt(c, x + w - 10, y + h - 36, eur(r, True), 10, "FB", couleur(r), "r")
    lat = cpt.get("equite_fin", cpt["solde_fin"]) - cpt["solde_fin"]
    if abs(lat) >= 0.5:
        txt(c, x + 10, y + h - 47, f"équité {eur(cpt['equite_fin'])} · latent {eur(lat, True)}", 6, "F", couleur(lat))
    gh = h - 82
    c.drawImage(graph_spark(cpt, k, data, w / 72, gh / 72), x + 6, y + 26, w - 12, gh, mask="auto")
    nobj = cpt["objectifs_ok"] + cpt["objectifs_rates"] + cpt.get("objectifs_perdus", 0)
    stats = [("cycles", str(cpt["cycles"]), TH["fg_fort"]), ("sorties", eur0(cpt["retraits"]), TH["fg_fort"]),
             ("obj.", f"{cpt['objectifs_ok']}/{nobj}", TH["fg_fort"]), ("DD", eur0(cpt.get("dd_eur", 0)), TH["neg"]),
             ("vidé", str(cpt.get("vidages", 0)), TH["warn"] if cpt.get("vidages") else TH["fg_fort"])]
    cw = (w - 20) / len(stats)
    for i, (lb, v, col) in enumerate(stats):
        txt(c, x + 10 + i * cw, y + 14, v, 6.8, "FB", col)
        txt(c, x + 10 + i * cw, y + 5, lb, 5.8, "F", TH["fg"])


# ---------------------------------------------------------------- pages
def _rendre(pages, flux):
    c = canvas.Canvas(flux, pagesize=A4)
    n = len(pages)
    for i, f in enumerate(pages):
        f(c, i + 1, n)
        c.showPage()
    c.save()


def rapport(data, k, flux):
    W, H = A4
    m = 26
    cw = W - 2 * m

    def p_synthese(c, no, n):
        fond(c, W, H)
        entete(c, W, H, data, k, "Rapport consolidé", m)
        y0 = H - 222
        hw = cw * 0.40
        carte(c, m, y0, hw, 160)
        txt(c, m + 14, y0 + 138, "RÉSULTAT NET DE LA PÉRIODE", 6.8, "FB", TH["fg"])
        txt(c, m + 14, y0 + 106, eur(k["resultat"], True), 21, "FB", couleur(k["resultat"]))
        if k["poche"]:
            mult = f" (×{k['multiple']:.1f})".replace(".", ",") if k["multiple"] else ""
            txt(c, m + 14, y0 + 86, f"Depuis le début : {eur(k['gain_total'], True)}", 7.8, "FB", couleur(k["gain_total"]))
            txt(c, m + 14, y0 + 75, f"pour {eur(k['poche']['net'])} sortis de ta poche{mult}", 7, "F", TH["fg"])
        elif k["rendement"] is not None:
            txt(c, m + 14, y0 + 86, f"{pct(k['rendement'])} de l'argent net engagé", 7.8, "F", TH["fg_fort"])
            txt(c, m + 14, y0 + 75, f"au plus haut ({eur0(k['net_max'])} le {k['net_max_date']:%d/%m})", 7, "F", TH["fg"])
        txt(c, m + 14, y0 + 48, f"Activité sur {k['nb_jours']} jour" + ("s" if k["nb_jours"] > 1 else ""), 7.4, "FB", TH["fg_fort"])
        if data.get("debut_demande"):
            txt(c, m + 14, y0 + 37, f"(demandé depuis le {data['debut_demande']:%d/%m/%Y},", 6.5, "F", TH["fg"])
            txt(c, m + 14, y0 + 27, "aucune activité avant)", 6.5, "F", TH["fg"])
        txt(c, m + 14, y0 + 4, f"{k['nb_comptes']} comptes", 6.5, "F", TH["fg"])
        px = m + hw + 10
        pw = W - m - px
        carte(c, px, y0, pw, 160, "Passage du capital des comptes" + (" (mouvements via le wallet)" if k["poche"] else ""))
        passage(c, px + 12, y0 + 128, pw - 24, k, data)

        pk = k["poche"]
        reste = pk["net"] if pk else k["net_fin"]
        sym = ",".join(sorted(k["symboles"])) if k["symboles"] else ""
        t1 = (("Capital total", eur(k["total"]), TH["fg_fort"], f"comptes {eur0(k['cap_fin'])} + wallet {eur0(pk['wallet'])}")
              if pk else ("Capital actuel (solde)", eur(k["cap_fin"]), TH["fg_fort"], f"équité {eur(k['eq_fin'])}"))
        t4 = (("Mis de ta poche", eur(pk["depots"]), TH["c1"], f"retiré vers ta banque {eur0(pk['retraits'])}")
              if pk else ("Argent net engagé, au plus", eur(k["net_max"]), TH["c1"], f"le {dfr(k['net_max_date'])}"))
        tiles = [t1,
                 ("Perte / gain latent", eur(k["latent"], True), couleur(k["latent"]), "positions ouvertes"),
                 ("Reste à récupérer" if reste > 0 else "Déjà récupéré en plus", eur(abs(reste)),
                  TH["warn"] if reste > 0 else TH["pos"],
                  "ta poche − ta banque" if pk else "placé sur les comptes : dépôts − retraits"),
                 t4,
                 ("Plus forte baisse", eur(k["dd_eur"]), TH["neg"], f"{pct(k['dd_pct'], False)} · {dd_dates(k)}"),
                 ("Objectifs atteints", taux(k["obj_taux"]), couleur(-1 if k["obj_perdus"] else 1),
                  f"{k['obj_rates']} ratés · {k['obj_perdus']} perdus (compte vidé)"),
                 ("Comptes vidés", str(k["vid_nb"]), TH["warn"] if k["vid_nb"] else TH["pos"],
                  (f"coût {eur0(k['vid_cout'])} · {k['vid_jour'][1]} le {k['vid_jour'][0]:%d/%m}" if k["vid_jour"] else "aucun")),
                 ("Cycles complétés", str(k["cycles"]), TH["c2"], "transferts internes exclus" + (f" · {sym}" if sym else ""))]
        tw = (cw - 3 * 8) / 4
        for i, (lb, v, col, sub) in enumerate(tiles):
            kpi(c, m + (i % 4) * (tw + 8), y0 - 66 - (i // 4) * 64, tw, 56, lb, v, col, sub)
        gy = y0 - 140
        hp = 56
        carte(c, m, gy - hp, cw, hp, "Ta poche (argent réellement sorti / rentré)")
        if pk:
            cells = [("Mis de ta poche", eur(pk["depots"]), TH["fg_fort"]), ("Retiré vers ta banque", eur(pk["retraits"]), TH["fg_fort"]),
                     ("Comptes (solde)", eur(k["cap_fin"]), TH["fg_fort"]), (wallet_libelle(pk), eur(pk["wallet"]), TH["fg_fort"]),
                     ("Total aujourd'hui", eur(k["total"]), TH["c1"]), ("Gain depuis le début", eur(k["gain_total"], True),
                                                                        couleur(k["gain_total"]))]
            colw = (cw - 24) / len(cells)
            for i, (lb, v, col) in enumerate(cells):
                txt(c, m + 12 + i * colw, gy - hp + 24, v, 8.6, "FB", col)
                txt(c, m + 12 + i * colw, gy - hp + 13, lb, 6, "F", TH["fg"])
            txt(c, m + 12, gy - hp + 4, wallet_note(pk), 5.8, "F", TH["warn"] if pk.get("wallet_manque") else TH["fg"])
            if abs(k["latent"]) >= 0.005:
                txt(c, W - m - 12, gy - hp + 4, f"positions ouvertes comprises : total {eur(k['total_eq'])} · gain "
                    f"{eur(k['gain_total_eq'], True)}", 5.8, "F", TH["fg"], "r")
        else:
            txt(c, m + 12, gy - hp + 20, "Non renseigné : Telegram → Rapports → Rapport PDF → Ma poche et wallet (dépôts par carte, "
                "retraits vers ta banque, solde du wallet).", 6.8, "F", TH["warn"])
        gy -= hp + 8
        carte(c, m, 40, cw, gy - 40, "Capital total · tous comptes cumulés")
        c.drawImage(graph_capital(data, k, 7.6, 4.3), m + 6, 46, cw - 12, gy - 70, mask="auto")
        pied(c, W, no, n, m)

    def p_perf(c, no, n):
        fond(c, W, H)
        entete(c, W, H, data, k, "Performance", m)
        y = H - 62
        hb = 145
        par = "jour" if k["nb_jours"] <= SEMAINES_DES else "semaine"
        carte(c, m, y - hb, cw, hb, f"Résultat par {par} · tous comptes")
        c.drawImage(graph_pnl(k, 7.6, 1.7), m + 6, y - hb + 6, cw - 12, hb - 30, mask="auto")
        y -= hb + 8
        hd = 115
        hw = (cw - 8) / 2
        carte(c, m, y - hd, hw, hd, f"Plus forte baisse depuis un sommet : {eur(k['dd_eur'])}")
        txt(c, m + 12, y - 27, f"{dd_dates(k)[0].upper() + dd_dates(k)[1:]}, tous comptes ensemble, positions ouvertes comprises",
            5.6, "F", TH["fg"])
        c.drawImage(graph_ligne([t for t, _, _ in k["courbe"]], k["dd_courbe"], 3.7, 1.14, k["nb_jours"], TH["neg"]),
                    m + 6, y - hd + 6, hw - 12, hd - 38, mask="auto")
        carte(c, m + hw + 8, y - hd, hw, hd, f"Argent net engagé : au plus {eur(k['net_max'])}")
        txt(c, m + hw + 20, y - 27, "Dépôts − retraits, hors transferts" + (
            " ; le reste vient des gains réinvestis" if depuis_debut(k) else ", à partir du capital du début"), 5.6, "F", TH["fg"])
        np_ = k["net_pts"]
        c.drawImage(graph_ligne([t for t, _ in np_], [v for _, v in np_], 3.7, 1.14, k["nb_jours"], TH["c1"], step=True,
                                hline=(k["net_max"], "max")), m + hw + 14, y - hd + 6, hw - 12, hd - 38, mask="auto")
        y -= hd + 8
        ho = 185
        carte(c, m, y - ho, hw, ho, "Résultat par mois")
        c.drawImage(graph_mois(k, 3.6, 2.1), m + 6, y - ho + 6, hw - 12, ho - 30, mask="auto")
        ox = m + hw + 8
        carte(c, ox, y - ho, hw, ho, "Objectifs")
        c.drawImage(graph_donut([(k["obj_ok"], TH["pos"]), (k["obj_rates"], TH["neg"]), (k["obj_perdus"], TH["warn"])], 1.5,
                                taux(k["obj_taux"]).replace(" ", "") if k["obj_ok"] + k["obj_rates"] + k["obj_perdus"] else "—"),
                    ox + 6, y - ho + 50, 108, 108, mask="auto")
        st = [("Lancés", k["lances"], TH["fg_fort"]), ("Atteints", k["obj_ok"], TH["pos"]),
              ("Ratés (annulés, coupés)", k["obj_rates"], TH["neg"]), ("Perdus (compte vidé)", k["obj_perdus"], TH["warn"]),
              ("Interrompus", k["obj_interrompus"], TH["fg"]), ("En cours", k["obj_en_cours"], TH["fg"])]
        for i, (lb, v, col) in enumerate(st):
            txt(c, ox + 118, y - 40 - i * 17, lb, 7, "F", TH["fg"])
            txt(c, ox + hw - 12, y - 40 - i * 17, str(v), 8, "FB", col, "r")
        txt(c, ox + 12, y - ho + 30, "Taux = atteints / (atteints + ratés + perdus).", 5.8, "F", TH["fg"])
        txt(c, ox + 12, y - ho + 21, "Interrompus : relancé sans issue (redémarrage, arrêt,", 5.8, "F", TH["fg"])
        txt(c, ox + 12, y - ho + 12, "week-end, nouvel objectif) ; en cours : pas encore fini.", 5.8, "F", TH["fg"])
        y -= ho + 8
        carte(c, m, 40, cw, y - 40, "Records")
        pire = eur(k["pire_j"][1], True) + (f"  ({pct(k['pire_pct'])} du capital)" if k["pire_pct"] is not None else "")
        rec = [("Meilleur jour", dfr(k["meilleur_j"][0]), eur(k["meilleur_j"][1], True), TH["pos"]),
               ("Pire jour", dfr(k["pire_j"][0]), pire, TH["neg"]),
               ("Jours gagnants / perdants", "", f"{k['jours_pos']} / {k['jours_neg']}", TH["fg_fort"]),
               ("Résultat moyen par jour actif", "", eur(k["resultat"] / max(1, k["jours_pos"] + k["jours_neg"]), True), TH["fg_fort"])]
        for i, (lb, d, v, col) in enumerate(rec):
            yy = y - 36 - i * 16
            if yy < 48:
                break
            txt(c, m + 14, yy, lb, 7.6, "F", TH["fg"])
            txt(c, W / 2 + 10, yy, d, 7.6, "F", TH["fg_fort"], "r")
            txt(c, W - m - 14, yy, v, 7.8, "FB", col, "r")
        pied(c, W, no, n, m)

    vid_rows = [([dfr(v["date"], True), str(v["compte"]), eur(-v["perte"])], [None, None, TH["neg"]])
                for v in reversed(k["vidages"])]
    tr_rows = [([dfr(t["date"], True), str(t["compte"]), str(t.get("autre", "")), eur(t["montant"])],
                [None, None, None, TH["c1"]]) for t in reversed(k["transferts"])]

    def p_risques(c, no, n):
        fond(c, W, H)
        entete(c, W, H, data, k, "Risques", m)
        y = H - 62
        s = k["som"]
        pk = k["poche"]
        if pk and pk.get("autres") is not None:
            hr = 128
            hw2 = (cw - 8) / 2
            ds = f"{pk['debut_suivi']:%d/%m}" if pk.get("debut_suivi") else "début du suivi"
            carte(c, m, y - hr, hw2, hr, "Rapprochement du wallet")
            rl = [("Mis de ta poche − retiré vers ta banque", eur(pk["net"]), TH["fg_fort"]),
                  (f"− Dont placé sur les comptes avant le {ds}", eur(-pk["poche_avant_suivi"]), TH["gold"]),
                  ("+ Retraits des comptes vers le wallet", eur(pk["retraits_comptes"], True), TH["pos"]),
                  ("− Dépôts vers les comptes (rechargements,", eur(-pk["depots_comptes"]), TH["neg"]),
                  ("   comptes ouverts ensuite)", "", TH["fg"]),
                  ("± Autres entrées / sorties du wallet", eur(pk["autres"], True), TH["warn"])]
            for i, (lb, v, col) in enumerate(rl):
                txt(c, m + 12, y - 34 - i * 12, lb, 6.6, "F", TH["fg"])
                txt(c, m + hw2 - 12, y - 34 - i * 12, v, 6.9, "FB", col, "r")
            yy = y - 34 - len(rl) * 12
            line(c, m + 12, yy + 8, m + hw2 - 12, yy + 8, TH["fg"], 0.6)
            txt(c, m + 12, yy, "= " + wallet_libelle(pk), 7.2, "FB", TH["fg_fort"])
            txt(c, m + hw2 - 12, yy, eur(pk["wallet"]), 7.2, "FB", TH["fg_fort"], "r")
            txt(c, m + 12, y - hr + 6, "Autres : remises, cashback, bonus, intérêts, frais (à vérifier chez le courtier).",
                5.6, "F", TH["fg"])
            gx = m + hw2 + 8
            carte(c, gx, y - hr, hw2, hr, "D'où vient le gain réel")
            gl = [(f"Trading suivi par ScalpX (depuis le {ds})", pk["trading_suivi"], couleur(pk["trading_suivi"])),
                  (f"Trading avant le suivi (≈ soldes du {ds} − ta poche)", pk["avant_suivi"], couleur(pk["avant_suivi"])),
                  ("Corrections de solde négatif (courtier)", pk["corrections"], TH["warn"]),
                  ("Autres entrées / sorties du wallet", pk["autres"], TH["warn"])]
            for i, (lb, v, col) in enumerate(gl):
                txt(c, gx + 12, y - 34 - i * 14, lb, 6.6, "F", TH["fg"])
                txt(c, gx + hw2 - 12, y - 34 - i * 14, eur(v, True), 7, "FB", col, "r")
            yy = y - 34 - len(gl) * 14
            line(c, gx + 12, yy + 9, gx + hw2 - 12, yy + 9, TH["fg"], 0.6)
            txt(c, gx + 12, yy, "= Gain réel depuis le début", 7.2, "FB", TH["fg_fort"])
            txt(c, gx + hw2 - 12, yy, eur(k["gain_total"], True), 7.2, "FB", couleur(k["gain_total"]), "r")
            txt(c, gx + 12, y - hr + 6, "Le trading suivi couvre tout l'historique, pas seulement la période.", 5.6, "F", TH["fg"])
            y -= hr + 8
        hs = 120
        carte(c, m, y - hs, cw, hs, "Comptes vidés (stop-out)")
        jour = f"{k['vid_jour'][1]} le {dfr(k['vid_jour'][0])}" if k["vid_jour"] else "—"
        lig = [("Comptes vidés sur la période", f"{k['vid_nb']} fois · {k['vid_comptes']} compte(s) différent(s)"),
               ("Le plus de comptes vidés le même jour", jour),
               ("Argent perdu dans ces comptes", eur(k["vid_cout"])),
               ("Rechargements après compte vidé", eur(s["recharge_vide"])),
               ("Corrections de solde négatif (courtier)", eur(s["correction"])),
               ("Objectifs perdus (compte vidé pendant l'objectif)", str(k["obj_perdus"]))]
        for i, (lb, v) in enumerate(lig):
            txt(c, m + 14, y - 36 - i * 13.5, lb, 7.5, "F", TH["fg"])
            txt(c, W - m - 14, y - 36 - i * 13.5, v, 7.8, "FB", TH["warn"] if k["vid_nb"] else TH["fg_fort"], "r")
        y -= hs + 8
        nv = max(0, min(len(vid_rows), int((y - 40 - 64 - 60 - 46) / 14)))
        deux = len(vid_rows) > 8                                           # longue liste : deux colonnes
        if deux:
            nv = min(nv, 16, (len(vid_rows) + 1) // 2)                         # lignes par colonne
        vus = min(len(vid_rows), nv * (2 if deux else 1))
        hv = 46 + 14 * max(1, nv) + (12 if len(vid_rows) > vus else 0)
        carte(c, m, y - hv, cw, hv, "Détail des comptes vidés")
        if vid_rows and deux:
            for i in (0, 1):
                table(c, m + 10 + i * (cw / 2), y - 24, [("Date", 105, "l"), ("Compte", 80, "l"),
                                                         ("Argent perdu", cw / 2 - 210, "r")],
                      vid_rows[:vus][i * nv:(i + 1) * nv], size=7.2, rh=14)
        elif vid_rows:
            table(c, m + 10, y - 24, [("Date", 130, "l"), ("Compte", 140, "l"), ("Argent perdu", cw - 290, "r")],
                  vid_rows[:nv], size=7.2, rh=14)
        else:
            txt(c, m + 14, y - 40, "Aucun compte vidé sur la période.", 7.5, "F", TH["pos"])
        if len(vid_rows) > vus:
            txt(c, m + 14, y - hv + 8, f"… et {len(vid_rows) - vus} autre(s) plus ancien(s)", 6.5, "F", TH["fg"])
        y -= hv + 8
        nt = max(0, min(len(tr_rows), int((y - 40 - 64 - 46) / 14)))
        ht = 46 + 14 * max(1, nt)
        carte(c, m, y - ht, cw, ht, f"Transferts internes détectés ({len(tr_rows)})")
        if tr_rows:
            table(c, m + 10, y - 24, [("Date", 120, "l"), ("De", 110, "l"), ("Vers", 110, "l"), ("Montant", cw - 360, "r")],
                  tr_rows[:nt], size=7.2, rh=14)
        else:
            txt(c, m + 14, y - 40, "Aucun : retrait puis dépôt du même montant sur un autre compte dans les 30 min.",
                7, "F", TH["fg"])
        y -= ht + 8
        carte(c, m, 40, cw, y - 40, "Concentration")
        syms = k["symboles"]
        if syms:
            principal, nb = max(syms.items(), key=lambda x: x[1])
            l1 = (f"{nb} compte(s) sur {k['nb_comptes']} tradent le même instrument ({principal})"
                  f" avec le même preset ({k['params'][-1]['preset']}).")
        else:
            l1 = f"Les {k['nb_comptes']} comptes tradent avec le même preset ({k['params'][-1]['preset']})."
        expo = []
        if k["pire_pct"] is not None:
            expo.append(f"Exposition : {eur(k['cap_fin'])} sur les comptes aujourd'hui ; une journée comme le pire jour "
                        f"({pct(k['pire_pct'])}) coûterait ≈ {eur(abs(k['pire_pct']) / 100 * k['cap_fin'])}.")
        if k["poche"]:
            expo.append(f"À l'abri du marché : le wallet ({eur(k['poche']['wallet'])}). Le reste est exposé tant qu'il reste "
                        "sur les comptes.")
        for i, l in enumerate([l1, "Un mouvement fort de cet instrument touche tous les comptes en même temps :",
                               "plusieurs comptes peuvent être vidés le même jour (voir ci-dessus).",
                               "Pire jour : " + eur(k["pire_j"][1], True) + f" le {dfr(k['pire_j'][0])}"
                               + (f" ({pct(k['pire_pct'])} du capital)" if k["pire_pct"] is not None else "") + "."] + expo):
            if y - 36 - i * 12 < 46:
                break
            txt(c, m + 14, y - 36 - i * 12, l, 7.4, "F", TH["fg_fort"] if i == 0 else TH["fg"])
        pied(c, W, no, n, m)

    cols = [("", 12, "l"), ("Compte", 56, "l"), ("Ajouté", 32, "r"), ("Début", 44, "r"), ("Entrées", 46, "r"),
            ("Sorties", 46, "r"), ("Solde fin", 46, "r"), ("Latent", 40, "r"), ("Résultat", 50, "r"), ("Cyc.", 24, "r"),
            ("Obj.", 44, "r"), ("Vidé", 26, "r"), ("DD", 0, "r")]
    cols[-1] = ("DD", cw - 20 - sum(x[1] for x in cols[:-1]), "r")
    rows = lignes_comptes(data)
    par = 30
    chunks = [rows[i:i + par] for i in range(0, len(rows), par)] or [[]]

    def p_comptes(i, ch):
        def f(c, no, n):
            fond(c, W, H)
            entete(c, W, H, data, k, "Comptes" + (" (suite)" if i else ""), m)
            last = i == len(chunks) - 1
            hh = 52 + 15 * (len(ch) + (2 if last else 1))
            carte(c, m, H - 62 - hh, cw, hh)
            y = table(c, m + 10, H - 70, cols, ch, size=6.8, rh=15)
            if last:
                rect(c, m + 10, y - 11, cw - 20, 15, "#172033")
                table(c, m + 10, y, cols, [ligne_total(k, data)], size=6.8, rh=15, zebra=False, header=False)
            legende_statuts(c, m + 10, H - 62 - hh + 18)
            txt(c, m + 10, H - 62 - hh + 7, "Entrées : apports, rechargements, corrections, transferts reçus · Sorties : "
                "retraits, transferts envoyés · DD : plus forte baisse du compte en " + _CUR + " (ne s'additionne pas)", 5.8, "F", TH["fg"])
            yb = H - 62 - hh - 10
            if last and yb > 200:
                carte(c, m, 40, cw, yb - 40, "Résultat par compte")
                c.drawImage(graph_barres_comptes(data, 7.6, (yb - 80) / 72), m + 6, 46, cw - 12, yb - 76, mask="auto")
            pied(c, W, no, n, m)
        return f

    cpts = sorted(data["comptes"], key=lambda z: str(z["numero"]))
    fpp = 8

    def p_fiches(i, grp):
        def f(c, no, n):
            fond(c, W, H)
            entete(c, W, H, data, k, "Fiches comptes" + (" (suite)" if i else ""), m)
            fw, fh = (cw - 10) / 2, (H - 62 - 46 - 3 * 10) / 4
            for j, cp in enumerate(grp):
                fiche_compte(c, m + (j % 2) * (fw + 10), H - 62 - fh - (j // 2) * (fh + 10), fw, fh, cp, k, data)
            txt(c, m, 36, "- - -", 7, "FB", TH["warn"])
            txt(c, m + 20, 36, "seuil max (suit les réglages)", 6.3, "F", TH["fg"])
            txt(c, m + 140, 36, "- - -", 7, "FB", TH["neg"])
            txt(c, m + 160, 36, "seuil min", 6.3, "F", TH["fg"])
            pied(c, W, no, n, m)
        return f

    mv = lignes_mouvements(data)
    mpp = 36
    pr = lignes_params(k)
    if len(pr) > PARAMS_MAX:                                   # très longue période : début + derniers changements
        pr = pr[:1] + pr[-(PARAMS_MAX - 1):]

    def p_reglages(i, ch):
        def f(c, no, n):
            fond(c, W, H)
            entete(c, W, H, data, k, "Réglages et mouvements" + (" (suite)" if i else ""), m)
            y = H - 62
            if i == 0:
                hh = 46 + 15 * len(pr)
                carte(c, m, y - hh, cw, hh, "Historique des réglages")
                table(c, m + 10, y - 26, [("Depuis le", 100, "l"), ("Minimum", 60, "r"), ("Max (arrêt)", 70, "r"),
                                          ("Preset", 70, "l"), ("Changement", cw - 320, "l")], pr, size=7.3, rh=15)
                y -= hh + 10
            carte(c, m, 40, cw, y - 40, "Journal des mouvements de fonds")
            table(c, m + 10, y - 26, [("Date", 100, "l"), ("Compte", 80, "l"), ("Nature", 230, "l"),
                                      ("Montant", cw - 430, "r")], ch, size=7.1, rh=14.5)
            pied(c, W, no, n, m)
        return f

    first = int((H - 62 - (46 + 15 * len(pr) + 10) - 40 - 40) / 14.5)
    mchunks = [mv[:first]] + [mv[j:j + mpp] for j in range(first, len(mv), mpp)]

    pages = [p_synthese, p_perf, p_risques]
    pages += [p_comptes(i, ch) for i, ch in enumerate(chunks)]
    pages += [p_fiches(i, cpts[j:j + fpp]) for i, j in enumerate(range(0, len(cpts), fpp))]
    pages += [p_reglages(i, ch) for i, ch in enumerate(mchunks)]
    _rendre(pages, flux)


def generer(data: dict) -> bytes:
    """PDF complet (octets). Lève RuntimeError si reportlab manque."""
    global _CUR
    if not DISPONIBLE:
        raise RuntimeError("bibliothèque reportlab absente : installe la mise à jour du bot (📦 bibliothèques)")
    with _LOCK:
        _polices()
        _CUR = SYMBOLES.get((data.get("devise") or "EUR").upper(), data.get("devise") or "€")
        buf = io.BytesIO()
        rapport(data, calculer(data), buf)
        return buf.getvalue()
