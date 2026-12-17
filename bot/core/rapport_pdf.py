"""Bot 4.22.0 : 📄 rapport PDF consolidé (tous les comptes) sur une période — modèle « E sombre ».

Rendu seul (aucun accès au bot) : `generer(data)` → octets du PDF. `data` est préparé par core/rapport_data.py :
    debut, fin (datetime), devise, params [{"date", "seuil_min", "seuil_max", "preset"}] (le dernier = actuel),
    courbe [(datetime, capital total)], mouvements [{"date", "compte", "type", "montant"}]
      (type : depot | retrait | apport = capital d'un compte ajouté | sortie = solde d'un compte supprimé),
    comptes [{"numero", "solde_debut", "solde_fin", "depots", "retraits", "cycles", "rechargements",
              "objectifs_ok", "objectifs_rates", "dd_max", "statut", "date_ajout", "courbe"}],
    objectifs_lances (int).
Dépendance : reportlab (requirements.txt) ; polices DejaVu fournies par matplotlib.
"""
from __future__ import annotations

import io
import threading
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates          # noqa: E402
import matplotlib.pyplot as plt            # noqa: E402
import matplotlib.ticker                   # noqa: E402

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

MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août",
        "sept.", "oct.", "nov.", "déc."]
SYMBOLES = {"EUR": "€", "USD": "$", "GBP": "£", "CHF": "CHF", "JPY": "¥"}
_LOCK = threading.Lock()                   # devise du rapport en cours (rendus l'un après l'autre)
_CUR = "€"
_FONTS = False


def _polices() -> None:
    global _FONTS
    if _FONTS:
        return
    d = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
    pdfmetrics.registerFont(TTFont("F", str(d / "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont("FB", str(d / "DejaVuSans-Bold.ttf")))
    pdfmetrics.registerFont(TTFont("FM", str(d / "DejaVuSansMono.ttf")))
    _FONTS = True


# ---------------------------------------------------------------- calculs
def eur(v, signe=False):
    s = f"{abs(v):,.2f}".replace(",", " ").replace(".", ",") + " " + _CUR
    if v < 0:
        return "−" + s
    return ("+" + s) if signe else s


def pct(v, signe=True):
    s = f"{abs(v):.1f}".replace(".", ",") + " %"
    return ("−" if v < 0 else ("+" if signe else "")) + s


def dfr(d, heure=False):
    s = f"{d.day} {MOIS[d.month - 1]} {d.year}"
    return s + d.strftime(" %H:%M") if heure else s


ENTREES = ("depot", "apport")      # apport = capital de départ d'un compte ajouté
SORTIES = ("retrait", "sortie")    # sortie = solde récupéré d'un compte supprimé


def params_hist(data):
    """Historique des paramètres : [{"date", "seuil_min", "seuil_max", "preset"}].
    Rétro-compatible avec seuil_min / seuil_max / preset uniques."""
    h = data.get("params") or [dict(date=data["debut"], seuil_min=data["seuil_min"],
                                    seuil_max=data["seuil_max"], preset=data["preset"])]
    return sorted(h, key=lambda p: p["date"])


def calculer(data):
    """Indicateurs dérivés, communs aux 4 modèles."""
    c = data["courbe"]
    k = {}
    k["cap_debut"], k["cap_fin"] = c[0][1], c[-1][1]
    mvs = data["mouvements"]
    k["depots"] = sum(m["montant"] for m in mvs if m["type"] in ENTREES)
    k["retraits"] = sum(m["montant"] for m in mvs if m["type"] in SORTIES)
    k["apports"] = sum(m["montant"] for m in mvs if m["type"] == "apport")
    k["sorties"] = sum(m["montant"] for m in mvs if m["type"] == "sortie")
    k["params"] = params_hist(data)
    k["smin"], k["smax"] = k["params"][-1]["seuil_min"], k["params"][-1]["seuil_max"]
    k["resultat"] = k["cap_fin"] - k["cap_debut"] - k["depots"] + k["retraits"]
    base = k["cap_debut"] + k["depots"]
    k["rendement"] = 100 * k["resultat"] / base if base else 0
    k["net_retire"] = k["retraits"] - k["depots"]

    # Courbe "performance" : capital + retraits cumulés − dépôts cumulés
    mv = sorted(data["mouvements"], key=lambda m: m["date"])
    perf, cum, i = [], 0.0, 0
    for t, v in c:
        while i < len(mv) and mv[i]["date"] <= t:
            cum += mv[i]["montant"] * (1 if mv[i]["type"] in SORTIES else -1)
            i += 1
        perf.append(v + cum)
    k["perf"] = perf

    # Drawdown sur la courbe de performance (insensible aux retraits)
    pic, dd = perf[0], []
    for v in perf:
        pic = max(pic, v)
        dd.append(100 * (v - pic) / pic if pic else 0)
    k["dd"], k["dd_max"] = dd, min(dd)

    # Résultat par jour et par mois
    jour = defaultdict(lambda: [None, None])
    for (t, _), p in zip(c, perf):
        j = t.date()
        if jour[j][0] is None:
            jour[j][0] = p
        jour[j][1] = p
    jours = sorted(jour)
    pnl_j, prev = [], perf[0]
    for j in jours:
        pnl_j.append((j, jour[j][1] - prev))
        prev = jour[j][1]
    k["pnl_jour"] = pnl_j
    actifs = [x for x in pnl_j if abs(x[1]) > 0.01]
    k["jours_pos"] = sum(1 for x in actifs if x[1] > 0)
    k["jours_neg"] = sum(1 for x in actifs if x[1] < 0)
    k["meilleur_j"] = max(pnl_j, key=lambda x: x[1])
    k["pire_j"] = min(pnl_j, key=lambda x: x[1])
    mois = defaultdict(float)
    for j, v in pnl_j:
        mois[(j.year, j.month)] += v
    k["pnl_mois"] = sorted(mois.items())

    cs = data["comptes"]
    k["nb_comptes"] = len(cs)
    k["cycles"] = sum(x["cycles"] for x in cs)
    k["rechargements"] = sum(x["rechargements"] for x in cs)
    k["obj_ok"] = sum(x["objectifs_ok"] for x in cs)
    k["obj_rates"] = sum(x["objectifs_rates"] for x in cs)
    tot = k["obj_ok"] + k["obj_rates"]
    k["obj_taux"] = 100 * k["obj_ok"] / tot if tot else 0
    k["lances"] = int(data.get("objectifs_lances") or (k["obj_ok"] + k["obj_rates"]))
    k["nb_jours"] = (data["fin"].date() - data["debut"].date()).days + 1
    return k


# ---------------------------------------------------------------- graphiques
def _png(fig):
    b = io.BytesIO()
    fig.savefig(b, format="png", dpi=200, transparent=True)
    plt.close(fig)
    b.seek(0)
    return ImageReader(b)


def _axes(ax, fg, grid):
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(grid)
    ax.tick_params(colors=fg, labelsize=7, length=0)
    ax.grid(axis="y", color=grid, lw=0.6)
    ax.set_axisbelow(True)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(
        lambda v, _: f"{v:,.0f}".replace(",", " ") + " " + _CUR))


def _xdates(ax, n_jours):
    if n_jours <= 3:
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m %Hh"))
    else:
        ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=8))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m" if n_jours <= 180 else "%m/%y"))


def graph_dd(k, data, w, h, th):
    t = [x[0] for x in data["courbe"]]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.fill_between(t, k["dd"], 0, color=th["neg"], alpha=0.35, lw=0)
    ax.plot(t, k["dd"], color=th["neg"], lw=0.8)
    _axes(ax, th["fg"], th["grid"])
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:.1f} %".replace(".", ",")))
    _xdates(ax, k["nb_jours"])
    fig.tight_layout(pad=0.3)
    return _png(fig)


PARAMS_MAX = 20                          # lignes d'historique des réglages affichées
SEMAINES_DES = 120                       # au-delà de 120 jours, barres par semaine (lisibles jusqu'à 1000 jours)


def pnl_barres(k):
    """Résultat par jour, ou par semaine (lundi) pour une longue période. Renvoie (dates, valeurs, largeur)."""
    if k["nb_jours"] <= SEMAINES_DES:
        return [x[0] for x in k["pnl_jour"]], [x[1] for x in k["pnl_jour"]], 0.75
    sem = defaultdict(float)
    for j, v in k["pnl_jour"]:
        sem[j - timedelta(days=j.weekday())] += v
    js = sorted(sem)
    return js, [sem[j] for j in js], 5.0


def graph_pnl_jour(k, w, h, th):
    j, v, larg = pnl_barres(k)
    fig, ax = plt.subplots(figsize=(w, h))
    ax.bar(j, v, color=[th["pos"] if x >= 0 else th["neg"] for x in v], width=larg)
    ax.axhline(0, color=th["grid"], lw=0.8)
    _axes(ax, th["fg"], th["grid"])
    _xdates(ax, k["nb_jours"])
    fig.tight_layout(pad=0.3)
    return _png(fig)


def graph_donut(ok, rate, w, th, centre):
    fig, ax = plt.subplots(figsize=(w, w))
    vide = ok + rate <= 0                                          # aucun objectif sur la période
    ax.pie([1] if vide else [ok, rate], colors=[th["grid"]] if vide else [th["pos"], th["neg"]], startangle=90,
           counterclock=False, wedgeprops=dict(width=0.28, edgecolor="none"))
    ax.text(0, 0.08, centre, ha="center", va="center", fontsize=15, color=th["fg_fort"],
            fontweight="bold")
    ax.text(0, -0.22, "atteints", ha="center", va="center", fontsize=7, color=th["fg"])
    ax.set_aspect("equal")
    fig.tight_layout(pad=0)
    return _png(fig)


def graph_barres_comptes(data, w, h, th):
    cs = sorted(data["comptes"], key=lambda x: x["solde_fin"] - x["solde_debut"]
                - x["depots"] + x["retraits"])
    noms = [(str(x["numero"])[-6:] if str(x["numero"]).isdigit() else str(x["numero"])[:12]) for x in cs]
    v = [x["solde_fin"] - x["solde_debut"] - x["depots"] + x["retraits"] for x in cs]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.barh(noms, v, color=[th["pos"] if x >= 0 else th["neg"] for x in v], height=0.65)
    ax.axvline(0, color=th["grid"], lw=0.8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.spines["left"].set_color(th["grid"])
    ax.spines["bottom"].set_color(th["grid"])
    ax.tick_params(colors=th["fg"], labelsize=7, length=0)
    ax.grid(axis="x", color=th["grid"], lw=0.6)
    ax.set_axisbelow(True)
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: f"{x:,.0f}".replace(",", " ") + " " + _CUR))
    fig.tight_layout(pad=0.3)
    return _png(fig)


# ---------------------------------------------------------------- helpers PDF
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


def table(c, x, y, cols, rows, th, size=7.5, rh=15, zebra=True, head_bg=None,
          head_fg=None, fg=None, line_c=None, header=True):
    """cols = [(titre, largeur, align)]; rows = [[str, ...] ou (cells, couleurs)]. Renvoie y final."""
    fg = fg or th["fg_fort"]
    xs, cx = [], x
    for _, w, _ in cols:
        xs.append(cx)
        cx += w
    tw = cx - x
    if header:
        if head_bg:
            rect(c, x, y - rh + 4, tw, rh, head_bg)
        for (t, w, a), xx in zip(cols, xs):
            px = xx + (w - 4 if a == "r" else 4)
            txt(c, px, y - rh + 9, t, size - 0.5, "FB", head_fg or th["fg"], a)
        y -= rh
    if line_c and not head_bg:
        line(c, x, y + 4, x + tw, y + 4, line_c, 0.8)
    for i, r in enumerate(rows):
        cells, colors = (r if isinstance(r, tuple) else (r, [None] * len(r)))
        if zebra and i % 2 == 1:
            rect(c, x, y - rh + 4, tw, rh, th["zebra"])
        for (t, w, a), xx, s, col in zip(cols, xs, cells, colors):
            px = xx + (w - 4 if a == "r" else 4)
            txt(c, px, y - rh + 9, s, size, "F", col or fg, a)
        y -= rh
    return y


def lignes_mouvements(data, th, n=None):
    mv = sorted(data["mouvements"], key=lambda m: m["date"], reverse=True)
    rows = []
    for m in mv[:n] if n else mv:
        dep = m["type"] in ENTREES
        nature = {"depot": "Dépôt / rechargement", "retrait": "Retrait",
                  "apport": "Nouveau compte (apport)", "sortie": "Compte supprimé"}[m["type"]]
        rows.append(([dfr(m["date"], True), str(m["compte"]), nature,
                      eur(m["montant"] if dep else -m["montant"], True)],
                     [None, None, None, th["pos"] if dep else th["neg"]]))
    return rows


def pied(c, W, data, page, total, th, m=36):
    line(c, m, 30, W - m, 30, th["grid"])
    txt(c, m, 19, f"ScalpX · rapport consolidé · généré le {dfr(datetime.now(), True)}",
        6.5, "F", th["fg"])
    txt(c, W - m, 19, f"{page} / {total}", 6.5, "F", th["fg"], "r")



# ================================================================ MODÈLES E et F — sombres, multipages
TH_N = dict(bg="#0B0F17", card="#121826", border="#1F2633", fg="#8B95A7", fg_fort="#E6EAF2",
            grid="#1F2633", c1="#38BDF8", c2="#A78BFA", pos="#22C55E", neg="#F43F5E",
            warn="#F59E0B", gold="#EAB308", zebra="#0F1521")


def carte(c, x, y, w, h, th, titre=None):
    rect(c, x, y, w, h, th["card"], 8, th["border"])
    if titre:
        txt(c, x + 12, y + h - 18, titre.upper(), 7, "FB", th["fg"])


def fond(c, W, H, th):
    rect(c, 0, 0, W, H, th["bg"])


def graph_capital_ev(data, k, w, h, th):
    """Courbe consolidée + changements de réglages + comptes ajoutés."""
    t = [x[0] for x in data["courbe"]]
    v = [x[1] for x in data["courbe"]]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.fill_between(t, v, min(v) * 0.95, color=th["c1"], alpha=0.12, lw=0)
    ax.plot(t, v, color=th["c1"], lw=1.6, label="Capital total (tous comptes)")
    ax.plot(t, k["perf"], color=th["c2"], lw=1.2, ls="--", label="Performance réelle (+ retraits − apports)")
    for m in data["mouvements"]:
        y = next((vv for tt, vv in data["courbe"] if tt >= m["date"]), v[-1])
        if m["type"] in SORTIES:
            ax.scatter(m["date"], y, marker="v", s=16, color=th["neg"], zorder=5)
        elif m["type"] == "depot":
            ax.scatter(m["date"], y, marker="^", s=16, color=th["pos"], zorder=5)
    top = max(v + k["perf"]) * 1.06
    for p in k["params"][1:]:
        if data["debut"] < p["date"] <= data["fin"]:
            ax.axvline(p["date"], color=th["warn"], lw=0.9, ls=":")
            ax.text(p["date"], top, f" max {p['seuil_max']:.0f} {_CUR}", color=th["warn"], fontsize=6,
                    va="top", ha="left")
    for cpt in data["comptes"]:
        d = cpt.get("date_ajout")
        if d and data["debut"] < d <= data["fin"]:
            ax.axvline(d, color=th["gold"], lw=0.7, ls="--", alpha=0.7)
            ax.text(d, top * 0.965, " +1 compte", color=th["gold"], fontsize=5.5, va="top")
    ax.scatter([], [], marker="v", s=16, color=th["neg"], label="Retrait")
    ax.scatter([], [], marker="^", s=16, color=th["pos"], label="Rechargement")
    ax.plot([], [], color=th["warn"], ls=":", label="Changement de réglage")
    ax.plot([], [], color=th["gold"], ls="--", label="Compte ajouté")
    _axes(ax, th["fg"], th["grid"])
    _xdates(ax, k["nb_jours"])
    ax.set_ylim(min(v + k["perf"]) * 0.95, top * 1.01)
    ax.legend(fontsize=6, frameon=False, loc="upper left", labelcolor=th["fg"], ncol=3,
              bbox_to_anchor=(0, -0.08))
    fig.tight_layout(pad=0.3)
    return _png(fig)


def graph_spark(cpt, k, data, w, h, th):
    """Mini-courbe d'un compte, avec ses seuils min / max (qui suivent les réglages)."""
    cb = cpt.get("courbe") or [(data["debut"], cpt["solde_debut"]), (data["fin"], cpt["solde_fin"])]
    t = [x[0] for x in cb]
    v = [x[1] for x in cb]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.fill_between(t, v, 0, color=th["c1"], alpha=0.12, lw=0)
    ax.plot(t, v, color=th["c1"], lw=1.1)
    ps = k["params"]
    for key, col in (("seuil_max", th["warn"]), ("seuil_min", th["neg"])):
        xs, ys = [], []
        for i, p in enumerate(ps):
            a = max(p["date"], t[0])
            b = ps[i + 1]["date"] if i + 1 < len(ps) else t[-1]
            if b < t[0]:
                continue
            xs += [a, b]
            ys += [p[key], p[key]]
        ax.plot(xs, ys, color=col, lw=0.7, ls="--")
    ax.set_ylim(0, max(v + [ps[-1]["seuil_max"]]) * 1.08)
    ax.set_xlim(data["debut"], data["fin"])
    ax.axis("off")
    fig.tight_layout(pad=0)
    return _png(fig)


def graph_mois(k, w, h, th):
    n = len(k["pnl_mois"])
    lab = [f"{MOIS[m - 1]}\n{a}" if n <= 8 else f"{m:02d}/{a % 100:02d}" for (a, m), _ in k["pnl_mois"]]
    v = [x[1] for x in k["pnl_mois"]]
    fig, ax = plt.subplots(figsize=(w, h))
    ax.bar(lab, v, color=[th["pos"] if x >= 0 else th["neg"] for x in v], width=0.55)
    if n <= 8:                                                     # montants lisibles seulement sur peu de mois
        for i, x in enumerate(v):
            ax.text(i, x, eur(x, True), ha="center", va="bottom" if x >= 0 else "top",
                    fontsize=6.5, color=th["fg_fort"])
    ax.axhline(0, color=th["grid"], lw=0.8)
    _axes(ax, th["fg"], th["grid"])
    if n > 8:
        ax.tick_params(axis="x", labelrotation=90, labelsize=5.5)
        step = max(1, n // 12)
        for i, t in enumerate(ax.get_xticklabels()):
            t.set_visible(i % step == 0)
    lo, hi = min(0, min(v)) * 1.25, max(0, max(v)) * 1.25
    ax.set_ylim(lo, hi if hi > lo else lo + 1)
    fig.tight_layout(pad=0.3)
    return _png(fig)


def res_cpt(x):
    return x["solde_fin"] - x["solde_debut"] - x["depots"] + x["retraits"]


def statut_sym(s, th):
    return {"actif": ("●", th["pos"]), "garé": ("P", th["c1"]), "sous_min": ("●", th["warn"]),
            "weekend": ("☾", th["fg"]), "arrêté": ("■", th["fg"]), "supprimé": ("✕", th["neg"])}.get(s, ("●", th["fg"]))


def kpi(c, x, y, w, h, th, label, val, col, sub=None):
    carte(c, x, y, w, h, th)
    txt(c, x + 10, y + h - 16, label.upper(), 6.3, "FB", th["fg"])
    txt(c, x + 10, y + h - 36, val, 13 if len(val) < 12 else 11, "FB", col)
    if sub:
        txt(c, x + 10, y + 8, sub, 6.3, "F", th["fg"])


def entete_n(c, W, H, data, k, titre, th, m):
    txt(c, m, H - 34, "SCALPX", 13, "FB", th["c1"])
    txt(c, m + 62, H - 34, titre, 13, "F", th["fg_fort"])
    txt(c, W - m, H - 30, f"{dfr(data['debut'])} → {dfr(data['fin'])}", 8, "FB", th["fg_fort"], "r")
    txt(c, W - m, H - 41, f"{k['nb_comptes']} comptes · preset {k['params'][-1]['preset']} · "
        + (f"seuils actuels {k['smin']:.0f} → {k['smax']:.0f} {_CUR}" if k["smax"] > 0 else "seuils inconnus"), 6.5, "F", th["fg"], "r")
    line(c, m, H - 50, W - m, H - 50, th["border"], 0.8)


def passage(c, x, y, w, k, data, th, lh=17):
    rows = [(f"Capital au {dfr(data['debut'])}", eur(k["cap_debut"]), th["fg_fort"]),
            ("+ Apports (comptes ajoutés)", eur(k["apports"], True), th["gold"]),
            ("+ Rechargements", eur(k["depots"] - k["apports"], True), th["pos"]),
            ("− Retraits", eur(-k["retraits"]), th["neg"]),
            ("+ Résultat de trading", eur(k["resultat"], True), th["pos"] if k["resultat"] >= 0 else th["neg"])]
    for l, v, col in rows:
        txt(c, x, y, l, 7.8, "F", th["fg"])
        txt(c, x + w, y, v, 7.8, "FB", col, "r")
        y -= lh
    line(c, x, y + lh - 5, x + w, y + lh - 5, th["fg"], 0.6)
    txt(c, x, y, f"= Capital au {dfr(data['fin'])}", 8.5, "FB", th["fg_fort"])
    txt(c, x + w, y, eur(k["cap_fin"]), 8.5, "FB", th["fg_fort"], "r")


def lignes_cpt_n(data, th, ajout=True):
    rows = []
    for x in sorted(data["comptes"], key=lambda z: -res_cpt(z)):
        r = res_cpt(x)
        base = x["solde_debut"] + x["depots"]
        sym, sc = statut_sym(x["statut"], th)
        d = x.get("date_ajout")
        aj = d.strftime("%d/%m") if d and data["debut"] < d <= data["fin"] else "—"
        cells = [sym, str(x["numero"])] + ([aj] if ajout else []) + [
            eur(x["solde_debut"]), eur(x["depots"]), eur(x["retraits"]), eur(x["solde_fin"]),
            eur(r, True), pct(100 * r / base if base else 0), str(x["cycles"]),
            f'{x["objectifs_ok"]}/{x["objectifs_ok"] + x["objectifs_rates"]}', pct(x["dd_max"], False)]
        cols = [sc, None] + ([th["gold"] if aj != "—" else th["fg"]] if ajout else []) + [
            None, None, None, None, th["pos"] if r >= 0 else th["neg"],
            th["pos"] if r >= 0 else th["neg"], None, None, th["neg"]]
        rows.append((cells, cols))
    return rows


def ligne_total(k, data, ajout=True):
    return ([ "", f"TOTAL · {k['nb_comptes']}"] + ([""] if ajout else []) + [
        eur(sum(x["solde_debut"] for x in data["comptes"])), eur(k["depots"]), eur(k["retraits"]),
        eur(k["cap_fin"]), eur(k["resultat"], True), pct(k["rendement"]), str(k["cycles"]),
        f"{k['obj_ok']}/{k['obj_ok'] + k['obj_rates']}", pct(k["dd_max"], False)], [None] * 13)


def lignes_params(k, th):
    rows, prev = [], None
    for p in k["params"]:
        if prev is None:
            ch = "Réglages en début de période"
        else:
            d = []
            if p["seuil_max"] != prev["seuil_max"]:
                d.append(f"max {prev['seuil_max']:.0f} → {p['seuil_max']:.0f} {_CUR}")
            if p["seuil_min"] != prev["seuil_min"]:
                d.append(f"min {prev['seuil_min']:.0f} → {p['seuil_min']:.0f} {_CUR}")
            if p["preset"] != prev["preset"]:
                d.append(f"preset {prev['preset']} → {p['preset']}")
            ch = " · ".join(d) or "—"
        rows.append(([dfr(p["date"], True), f"{p['seuil_min']:.0f} {_CUR}", f"{p['seuil_max']:.0f} {_CUR}",
                      p["preset"], ch], [None, th["neg"], th["warn"], None, th["fg_fort"]]))
        prev = p
    return rows


def legende_statuts(c, x, y, th):
    for i, (s, l) in enumerate([("actif", "actif"), ("garé", "garé (max atteint)"),
                                ("sous_min", "sous le minimum")]):
        sym, col = statut_sym(s, th)
        xx = x + i * 95
        txt(c, xx, y, sym, 7, "FB", col)
        txt(c, xx + 9, y, l, 6.5, "F", th["fg"])


def fiche_compte(c, x, y, w, h, cpt, k, data, th):
    carte(c, x, y, w, h, th)
    r = res_cpt(cpt)
    sym, sc = statut_sym(cpt["statut"], th)
    txt(c, x + 10, y + h - 17, sym, 8, "FB", sc)
    txt(c, x + 21, y + h - 17, str(cpt["numero"]), 8.5, "FM", th["fg_fort"])
    d = cpt.get("date_ajout")
    if d and data["debut"] < d <= data["fin"]:
        txt(c, x + w - 10, y + h - 17, f"ajouté le {d.strftime('%d/%m')}", 6.3, "F", th["gold"], "r")
    txt(c, x + 10, y + h - 36, eur(cpt["solde_fin"]), 12, "FB", th["fg_fort"])
    txt(c, x + w - 10, y + h - 36, eur(r, True), 10, "FB", th["pos"] if r >= 0 else th["neg"], "r")
    gh = h - 72
    c.drawImage(graph_spark(cpt, k, data, w / 72, gh / 72, th), x + 6, y + 26, w - 12, gh, mask="auto")
    stats = [("cycles", str(cpt["cycles"])), ("retraits", eur(cpt["retraits"])),
             ("obj.", f"{cpt['objectifs_ok']}/{cpt['objectifs_ok'] + cpt['objectifs_rates']}"),
             ("DD", pct(cpt["dd_max"], False))]
    cw = (w - 20) / 4
    for i, (l, v) in enumerate(stats):
        txt(c, x + 10 + i * cw, y + 14, v, 6.8, "FB", th["fg_fort"])
        txt(c, x + 10 + i * cw, y + 5, l, 5.8, "F", th["fg"])


def _rendre(pages, chemin, taille):  # chemin : fichier ou flux
    c = canvas.Canvas(chemin, pagesize=taille)
    n = len(pages)
    for i, (sz, f) in enumerate(pages):
        c.setPageSize(sz)
        f(c, i + 1, n)
        c.showPage()
    c.save()


# ---------------------------------------------------------------- E : rapport sombre portrait
def modele_e(data, k, chemin):
    th = TH_N
    W, H = A4
    m = 26
    pages = []

    def p_synthese(c, no, n):
        fond(c, W, H, th)
        entete_n(c, W, H, data, k, "Rapport consolidé", th, m)
        # héros + tableau de passage
        y0 = H - 178
        hw = (W - 2 * m - 10) * 0.42
        carte(c, m, y0, hw, 116, th)
        txt(c, m + 14, y0 + 94, "RÉSULTAT NET DE LA PÉRIODE", 6.8, "FB", th["fg"])
        txt(c, m + 14, y0 + 62, eur(k["resultat"], True), 22, "FB",
            th["pos"] if k["resultat"] >= 0 else th["neg"])
        txt(c, m + 14, y0 + 42, f"{pct(k['rendement'])} sur le capital engagé", 8, "F", th["fg_fort"])
        txt(c, m + 14, y0 + 16, f"{k['nb_jours']} jours · {k['nb_comptes']} comptes", 7, "F", th["fg"])
        px = m + hw + 10
        pw = W - m - px
        carte(c, px, y0, pw, 116, th, "Tableau de passage du capital")
        passage(c, px + 14, y0 + 76, pw - 28, k, data, th, lh=14)
        # 8 tuiles
        tiles = [("Capital actuel", eur(k["cap_fin"]), th["fg_fort"], f"début {eur(k['cap_debut'])}"),
                 ("Retiré net", eur(k["net_retire"], True), th["c1"], f"{sum(1 for x in data['mouvements'] if x['type']=='retrait')} retraits"),
                 ("Cycles complétés", str(k["cycles"]), th["c2"], "max atteint puis retrait"),
                 ("Drawdown max", pct(k["dd_max"], False), th["neg"], "global, hors retraits"),
                 ("Objectifs atteints", f"{k['obj_taux']:.0f} %", th["pos"], f"{k['obj_ok']} / {k['obj_ok'] + k['obj_rates']}"),
                 ("Objectifs lancés", str(k["lances"]), th["fg_fort"], f"{k['obj_rates']} ratés"),
                 ("Rechargements", str(k["rechargements"]), th["warn"], eur(k["depots"] - k["apports"])),
                 ("Comptes ajoutés", str(sum(1 for x in data["comptes"] if x.get("date_ajout") and x["date_ajout"] > data["debut"])), th["gold"], eur(k["apports"]))]
        tw = (W - 2 * m - 3 * 8) / 4
        for i, (l, v, col, sub) in enumerate(tiles):
            kpi(c, m + (i % 4) * (tw + 8), y0 - 66 - (i // 4) * 64, tw, 56, th, l, v, col, sub)
        gy = y0 - 140
        carte(c, m, 40, W - 2 * m, gy - 40, th, "Capital total · tous comptes cumulés")
        c.drawImage(graph_capital_ev(data, k, 7.6, 4.6, th), m + 6, 46, W - 2 * m - 12, gy - 70, mask="auto")
        pied(c, W, data, no, n, th, m)

    def p_perf(c, no, n):
        fond(c, W, H, th)
        entete_n(c, W, H, data, k, "Performance", th, m)
        y = H - 62
        carte(c, m, y - 170, W - 2 * m, 170, th, "Résultat par " + ("jour" if k["nb_jours"] <= SEMAINES_DES else "semaine")
              + " · tous comptes")
        c.drawImage(graph_pnl_jour(k, 7.6, 2.0, th), m + 6, y - 164, W - 2 * m - 12, 140, mask="auto")
        y -= 180
        carte(c, m, y - 130, W - 2 * m, 130, th, "Drawdown global (sur la performance réelle)")
        c.drawImage(graph_dd(k, data, 7.6, 1.45, th), m + 6, y - 124, W - 2 * m - 12, 100, mask="auto")
        y -= 140
        hw = (W - 2 * m - 10) / 2
        carte(c, m, y - 190, hw, 190, th, "Résultat par mois")
        c.drawImage(graph_mois(k, 3.6, 2.2, th), m + 6, y - 184, hw - 12, 160, mask="auto")
        carte(c, m + hw + 10, y - 190, hw, 190, th, "Objectifs")
        c.drawImage(graph_donut(k["obj_ok"], k["obj_rates"], 1.7, th,
                                f"{k['obj_taux']:.0f}%" if k["obj_ok"] + k["obj_rates"] else "—"),
                    m + hw + 16, y - 170, 120, 120, mask="auto")
        st = [("Atteints", str(k["obj_ok"]), th["pos"]), ("Ratés", str(k["obj_rates"]), th["neg"]),
              ("Lancés", str(k["lances"]), th["fg_fort"]),
              ("Taux", f"{k['obj_taux']:.0f} %", th["fg_fort"])]
        for i, (l, v, col) in enumerate(st):
            txt(c, m + hw + 145, y - 60 - i * 20, l, 7.5, "F", th["fg"])
            txt(c, W - m - 12, y - 60 - i * 20, v, 8.5, "FB", col, "r")
        y -= 200
        carte(c, m, 40, W - 2 * m, y - 40, th, "Records")
        rec = [("Meilleur jour", f"{dfr(k['meilleur_j'][0])}", eur(k["meilleur_j"][1], True), th["pos"]),
               ("Pire jour", f"{dfr(k['pire_j'][0])}", eur(k["pire_j"][1], True), th["neg"]),
               ("Jours gagnants / perdants", "", f"{k['jours_pos']} / {k['jours_neg']}", th["fg_fort"]),
               ("Résultat moyen par jour actif", "", eur(k["resultat"] / max(1, k["jours_pos"] + k["jours_neg"]), True), th["fg_fort"])]
        for i, (l, d, v, col) in enumerate(rec):
            yy = y - 38 - i * 17
            txt(c, m + 14, yy, l, 7.8, "F", th["fg"])
            txt(c, W / 2 + 40, yy, d, 7.8, "F", th["fg_fort"], "r")
            txt(c, W - m - 14, yy, v, 8, "FB", col, "r")
        pied(c, W, data, no, n, th, m)

    cols = [("", 12, "l"), ("Compte", 58, "l"), ("Ajouté", 34, "r"), ("Début", 50, "r"),
            ("Apports+dép.", 52, "r"), ("Retraits", 50, "r"), ("Solde fin", 50, "r"),
            ("Résultat", 52, "r"), ("Rdt", 38, "r"), ("Cyc.", 24, "r"), ("Obj.", 44, "r"),
            ("DD", 0, "r")]
    cols[-1] = ("DD", W - 2 * m - 20 - sum(x[1] for x in cols[:-1]), "r")
    rows = lignes_cpt_n(data, th)
    par = 30
    chunks = [rows[i:i + par] for i in range(0, len(rows), par)] or [[]]

    def p_comptes(i, ch):
        def f(c, no, n):
            fond(c, W, H, th)
            entete_n(c, W, H, data, k, "Comptes" + (" (suite)" if i else ""), th, m)
            hh = 40 + 15.5 * (len(ch) + (2 if i == len(chunks) - 1 else 1))
            carte(c, m, H - 62 - hh, W - 2 * m, hh, th)
            y = table(c, m + 10, H - 70, cols, ch, th, size=7, rh=15.5, line_c=th["border"])
            if i == len(chunks) - 1:
                rect(c, m + 10, y - 11, W - 2 * m - 20, 15.5, "#172033")
                table(c, m + 10, y, cols, [ligne_total(k, data)], th, size=7, rh=15.5, zebra=False, header=False)
            legende_statuts(c, m + 10, H - 62 - hh + 10, th)
            yb = H - 62 - hh - 10
            if i == len(chunks) - 1 and yb > 200:
                carte(c, m, 40, W - 2 * m, yb - 40, th, "Résultat par compte")
                c.drawImage(graph_barres_comptes(data, 7.6, (yb - 80) / 72, th), m + 6, 46,
                            W - 2 * m - 12, yb - 76, mask="auto")
            pied(c, W, data, no, n, th, m)
        return f

    cpts = sorted(data["comptes"], key=lambda z: z["numero"])
    fpp = 8

    def p_fiches(i, grp):
        def f(c, no, n):
            fond(c, W, H, th)
            entete_n(c, W, H, data, k, "Fiches comptes" + (" (suite)" if i else ""), th, m)
            fw, fh = (W - 2 * m - 10) / 2, (H - 62 - 46 - 3 * 10) / 4
            for j, cp in enumerate(grp):
                fiche_compte(c, m + (j % 2) * (fw + 10), H - 62 - fh - (j // 2) * (fh + 10),
                             fw, fh, cp, k, data, th)
            txt(c, m, 36, "- - -", 7, "FB", th["warn"])
            txt(c, m + 20, 36, "seuil max (suit les réglages)", 6.3, "F", th["fg"])
            txt(c, m + 140, 36, "- - -", 7, "FB", th["neg"])
            txt(c, m + 160, 36, "seuil min", 6.3, "F", th["fg"])
            pied(c, W, data, no, n, th, m)
        return f

    mv = lignes_mouvements(data, th)
    mpp = 36
    pr = lignes_params(k, th)
    if len(pr) > PARAMS_MAX:                                   # très longue période : début + derniers changements
        pr = pr[:1] + pr[-(PARAMS_MAX - 1):]

    def p_params(i, ch):
        def f(c, no, n):
            fond(c, W, H, th)
            entete_n(c, W, H, data, k, "Réglages et mouvements" + (" (suite)" if i else ""), th, m)
            y = H - 62
            if i == 0:
                hh = 46 + 15 * len(pr)
                carte(c, m, y - hh, W - 2 * m, hh, th, "Historique des réglages")
                table(c, m + 10, y - 26, [("Depuis le", 100, "l"), ("Minimum", 60, "r"),
                                          ("Max (arrêt)", 70, "r"), ("Preset", 70, "l"),
                                          ("Changement", W - 2 * m - 320, "l")],
                      pr, th, size=7.3, rh=15, line_c=th["border"])
                y -= hh + 10
            hh = y - 40
            carte(c, m, 40, W - 2 * m, hh, th, "Journal des mouvements de fonds")
            table(c, m + 10, y - 26, [("Date", 110, "l"), ("Compte", 90, "l"), ("Nature", 160, "l"),
                                      ("Montant", W - 2 * m - 380, "r")], ch, th, size=7.3, rh=14.5,
                  line_c=th["border"])
            pied(c, W, data, no, n, th, m)
        return f

    first = int((H - 62 - (46 + 15 * len(pr) + 10) - 40 - 40) / 14.5)
    mchunks = [mv[:first]] + [mv[j:j + mpp] for j in range(first, len(mv), mpp)]

    pages = [(A4, p_synthese), (A4, p_perf)]
    pages += [(A4, p_comptes(i, ch)) for i, ch in enumerate(chunks)]
    pages += [(A4, p_fiches(i, cpts[j:j + fpp])) for i, j in enumerate(range(0, len(cpts), fpp))]
    pages += [(A4, p_params(i, ch)) for i, ch in enumerate(mchunks)]
    _rendre(pages, chemin, A4)




def generer(data: dict) -> bytes:
    """PDF complet (octets). Lève RuntimeError si reportlab manque."""
    global _CUR
    if not DISPONIBLE:
        raise RuntimeError("bibliothèque reportlab absente : installe la mise à jour du bot (📦 bibliothèques)")
    with _LOCK:
        _polices()
        _CUR = SYMBOLES.get((data.get("devise") or "EUR").upper(), data.get("devise") or "€")
        buf = io.BytesIO()
        modele_e(data, calculer(data), buf)
        return buf.getvalue()
