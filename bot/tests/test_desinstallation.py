"""Bot 4.29.3 : la désinstallation ne retire Wine que si ScalpX l'a installé et que personne d'autre ne s'en sert.

Les vrais scripts de linux/ sont lancés, mais dans un faux serveur : chemins système renvoyés dans un dossier temporaire et
commandes système (apt-get, dpkg-query, systemctl…) remplacées par de petits scripts qui notent leurs appels.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from bot.server_ui import wine_choice
from core import server as sv

LINUX = Path(__file__).resolve().parents[2] / "linux"
WINEHQ = ["wine-devel", "wine-devel-amd64", "wine-devel-i386:i386", "winehq-devel"]
AUTRES = ["libsdl2-2.0-0:amd64", "python3"]
SOURCES, CLE = "etc/apt/sources.list.d/winehq-resolute.sources", "etc/apt/keyrings/winehq-archive.key"

STUBS = {
    "dpkg-query": 'sed "s/^/installed /" "$R/paquets"',
    "dpkg": "echo amd64",
    "apt-get": r'''echo "apt-get $*" >> "$R/appels"
noms=$(for a in "$@"; do case "$a" in -*|*=*|purge|update) ;; *) echo "$a" ;; esac; done)
case " $* " in
  *" -s "*) for n in $noms $(cat "$R/entraine" 2>/dev/null); do echo "Purg $n [1.0]"; done ;;
  *" purge "*) grep -vxF -f <(echo "$noms") "$R/paquets" > "$R/p2"; mv "$R/p2" "$R/paquets"
               grep -q '^wine' "$R/paquets" || rm -f "$R/bin/wine" ;;
esac''',
    "systemctl": 'echo "systemctl $*" >> "$R/appels"',
    "id": '''case "$1" in -nu) echo robot ;; -u) [ -d "$R/home/scalpx" ] && echo 990 ;; *) [ -d "$R/home/scalpx" ] ;; esac''',
    "userdel": 'rm -rf "$R/home/scalpx"',
    "curl": '''for a in "$@"; do case "$a" in text=*) printf '%s\\n' "${a#text=}" >> "$R/telegram" ;; esac; done''',
    "hostname": "echo vps", "sleep": ":", "pkill": ":", "udevadm": ":",
}


class Serveur:
    def __init__(self, root: Path):
        self.r = root
        for d in ("bin", "proc", "tmp", "root", "home/scalpx/scalpx/bot", "home/scalpx/.wine", "var/log", "var/lib", "usr/local/sbin",
                  "etc/apt/sources.list.d", "etc/apt/keyrings", "etc/systemd/system/multi-user.target.wants", "etc/scalpx",
                  "etc/modules-load.d", "etc/udev/rules.d"):
            (root / d).mkdir(parents=True)
        for name, body in STUBS.items():
            self.cmd(name, body)
        self.f("home/scalpx/scalpx/bot/.env", "TELEGRAM_TOKEN=1:a\nALLOWED_CHAT_IDS=42\n")
        self.f("home/scalpx/.wine/system.reg")
        for u in ("bot", "xvfb", "vnc"):
            self.f(f"etc/systemd/system/scalpx-{u}.service", "ExecStart=/usr/bin/Xvfb")
        self.f("etc/systemd/system/autre.service")
        self.f("etc/modules-load.d/scalpx-ntsync.conf")
        self.f("etc/udev/rules.d/60-scalpx-ntsync.rules")
        self.paquets(AUTRES)

    def f(self, rel: str, text: str = "x") -> Path:
        p = self.r / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def cmd(self, name: str, body: str) -> None:
        self.f(f"bin/{name}", f"#!/bin/bash\n{body}\n").chmod(0o755)

    def paquets(self, names) -> None:
        self.f("paquets", "\n".join(sorted(names)) + "\n")

    def liste(self) -> set[str]:
        return set((self.r / "paquets").read_text().split())

    def wine(self) -> None:
        """Wine de WineHQ présent : paquets, commande, dépôt et clé."""
        self.paquets(self.liste() | set(WINEHQ))
        self.cmd("wine", "echo wine-12.0")
        self.f(SOURCES, "URIs: https://dl.winehq.org/wine-builds/ubuntu\nSigned-By: x\n")
        self.f(CLE)

    def script(self, name: str) -> str:
        txt = (LINUX / name).read_text(encoding="utf-8").replace("@USER@", "scalpx")
        txt = re.sub(r"(?<![\w.}*])/(etc|home|var|usr/local|proc|root|tmp)(?=/|\b)", lambda m: f"{self.r}/{m.group(1)}", txt)
        return txt.replace("find / ", f"find {self.r}/ ")

    def lance(self, code: str, *args: str) -> None:
        self.f("script.sh", code)
        env = {**os.environ, "PATH": f"{self.r}/bin:{os.environ['PATH']}", "R": str(self.r), "SCALPX_DETACHED": "1", "U": "scalpx"}
        r = subprocess.run(["bash", str(self.r / "script.sh"), *args], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr

    def installe(self, pendant=lambda: None) -> None:
        """Étape 1 de install.sh : registre avant, installation (pendant), registre après."""
        reg = self.f("registre.sh", self.script("scalpx-registre.sh"))
        self.lance(f'set -euo pipefail; . "{reg}"; reg_avant; declare -p REG_AVANT REG_FICHIERS_AVANT REG_CMD_AVANT REG_DEJA REG_OUVERT > "$R/etat"')
        pendant()
        self.lance(f'set -euo pipefail; . "{reg}"; . "$R/etat"; reg_noter')

    def desinstalle(self, *args: str) -> str:
        self.lance(self.script("scalpx-uninstall.sh"), *args)
        return (self.r / "telegram").read_text(encoding="utf-8")

    def appels(self) -> str:
        return (self.r / "appels").read_text(encoding="utf-8")

    def registre(self) -> sv.WineOrigin:
        return sv.wine_origin(self.r / "var/lib/scalpx/installed-by-scalpx")


@pytest.fixture
def neuf(tmp_path) -> Serveur:
    """Serveur sans aucune trace de ScalpX (avant l'installation)."""
    s = Serveur(tmp_path)
    for p in ("home/scalpx", "etc/scalpx", "etc/systemd/system/scalpx-bot.service"):
        subprocess.run(["mv", str(s.r / p), str(s.r / ("_" + p.replace("/", "_")))], check=True)
    return s


def pose(s: Serveur) -> None:
    """Suite de l'installation : utilisateur, services."""
    for p in ("home/scalpx", "etc/scalpx", "etc/systemd/system/scalpx-bot.service"):
        subprocess.run(["mv", str(s.r / ("_" + p.replace("/", "_"))), str(s.r / p)], check=True)


def scalpx_installe_wine(s: Serveur) -> None:
    def pendant():
        s.wine()
        s.paquets(s.liste() | {"xvfb", "cabextract", "libodbc2:amd64"})
    s.installe(pendant)
    pose(s)


def wine_intact(s: Serveur) -> bool:
    return set(WINEHQ) <= s.liste() and (s.r / "bin/wine").exists() and (s.r / SOURCES).exists() and (s.r / CLE).exists()


def test_wine_deja_la_avant_scalpx_reste_en_place(neuf):
    neuf.wine()
    neuf.installe(lambda: neuf.paquets(neuf.liste() | {"xvfb", "cabextract"}))
    pose(neuf)
    o = neuf.registre()
    assert o.state == "present" and o.packages == ["cabextract", "xvfb"] and not o.files
    avant = neuf.liste()
    txt = neuf.desinstalle("--supprimer-wine")
    assert wine_intact(neuf) and avant - neuf.liste() == {"xvfb", "cabextract"}
    assert "<b>Wine</b> wine-12.0 : déjà installé avant ScalpX" in txt and "dépôt WineHQ" in txt


def test_wine_installe_par_scalpx_retire_apres_confirmation(neuf):
    scalpx_installe_wine(neuf)
    o = neuf.registre()
    assert o.state == "scalpx" and set(o.packages) == {*WINEHQ, "xvfb", "cabextract"} and len(o.files) == 2
    avant = neuf.liste()
    txt = neuf.desinstalle("--supprimer-wine")
    assert avant - neuf.liste() == {*WINEHQ, "xvfb", "cabextract"}                 # rien d'autre (libodbc2 reste)
    assert not (neuf.r / SOURCES).exists() and not (neuf.r / CLE).exists()
    assert "autoremove" not in neuf.appels() and "winehq-devel" in txt.split("Conservé")[0]


def test_sans_confirmation_wine_est_garde(neuf):
    scalpx_installe_wine(neuf)
    txt = neuf.desinstalle()
    assert wine_intact(neuf) and "xvfb" in neuf.liste() and "gardé à ta demande" in txt
    assert not (neuf.r / "appels").read_text().count("apt-get")


def test_sans_registre_origine_inconnue_wine_garde(tmp_path):
    s = Serveur(tmp_path)
    s.wine()
    s.paquets(s.liste() | {"xvfb"})
    txt = s.desinstalle("--supprimer-wine")
    assert wine_intact(s) and "xvfb" in s.liste() and "origine inconnue" in txt


def test_mise_a_jour_d_un_ancien_serveur_ne_s_attribue_pas_wine(tmp_path):
    s = Serveur(tmp_path)                                                         # ScalpX déjà là, sans registre
    s.wine()
    s.installe()
    assert s.registre().state == "inconnu" and not s.registre().packages
    s.installe()                                                                  # relancer ne change rien
    assert s.registre().state == "inconnu" and not s.registre().packages


def test_relancer_l_installation_garde_le_registre(neuf):
    scalpx_installe_wine(neuf)
    o = neuf.registre()
    neuf.installe()
    assert neuf.registre() == o


def test_wine_remplace_par_quelqu_un_d_autre_n_est_plus_a_scalpx(neuf):
    scalpx_installe_wine(neuf)
    neuf.paquets((neuf.liste() - set(WINEHQ)) | {"winehq-staging", "wine-staging"})
    neuf.installe()
    assert neuf.registre().state == "inconnu" and neuf.registre().packages == ["cabextract", "xvfb"]


def test_wine_d_un_autre_remplace_pendant_l_installation_reste_garde(neuf):
    """install.sh remplace un Wine incompatible avec MT5 : le nouveau sert aussi à l'autre programme."""
    neuf.paquets(neuf.liste() | {"wine", "wine64"})
    neuf.cmd("wine", "echo wine-11.0")

    def pendant():
        neuf.paquets(neuf.liste() - {"wine", "wine64"})
        neuf.wine()
    neuf.installe(pendant)
    pose(neuf)
    assert neuf.registre().state == "present"
    neuf.desinstalle("--supprimer-wine")
    assert wine_intact(neuf)


@pytest.mark.parametrize("ailleurs", ["processus", "terminal", "prefixe", "dependance"])
def test_wine_utilise_ailleurs_est_garde(neuf, ailleurs):
    scalpx_installe_wine(neuf)
    if ailleurs in ("processus", "terminal"):
        neuf.f("proc/77/status", "Name:\tx\nUid:\t1001\t1001\t1001\t1001\n")
        neuf.f("proc/77/comm", "wineserver" if ailleurs == "processus" else "main")
        neuf.f("proc/77/cmdline", "wineserver\0" if ailleurs == "processus" else "C:\\MT4\\terminal.exe\0/portable\0")
    elif ailleurs == "prefixe":
        neuf.f("home/autre/.wine/system.reg")
    else:
        neuf.f("entraine", "winetricks")
    avant = neuf.liste()
    txt = neuf.desinstalle("--supprimer-wine")
    assert wine_intact(neuf) and neuf.liste() == avant
    raison = {"processus": "utilisé en ce moment par : wineserver (robot)", "terminal": "utilisé en ce moment par : main (robot)",
              "prefixe": "home/autre/.wine", "dependance": "winetricks"}[ailleurs]
    assert raison in txt.split("Conservé")[1]


def test_processus_de_scalpx_ne_compte_pas(neuf):
    scalpx_installe_wine(neuf)
    neuf.f("proc/78/status", "Uid:\t990\t990\t990\t990\n")
    neuf.f("proc/78/comm", "wineserver")
    neuf.desinstalle("--supprimer-wine")
    assert not set(WINEHQ) & neuf.liste()


def test_xvfb_d_un_autre_programme_garde(neuf):
    scalpx_installe_wine(neuf)
    neuf.f("etc/systemd/system/robot.service", "ExecStart=/usr/bin/Xvfb :5")
    txt = neuf.desinstalle("--supprimer-wine")
    assert "xvfb" in neuf.liste() and not set(WINEHQ) & neuf.liste() and "robot.service" in txt


def test_tous_les_services_et_reglages_scalpx_partent(tmp_path):
    s = Serveur(tmp_path)
    (s.r / "etc/systemd/system/multi-user.target.wants/scalpx-vnc.service").symlink_to("../scalpx-vnc.service")
    txt = s.desinstalle()
    assert not list((s.r / "etc").rglob("*scalpx*")) and (s.r / "etc/systemd/system/autre.service").exists()
    for u in ("bot", "xvfb", "vnc"):
        assert f"systemctl disable --now scalpx-{u}.service" in s.appels() and f"scalpx-{u}.service" in txt
    assert "daemon-reload" in s.appels() and "reset-failed" in s.appels()
    assert not (s.r / "home/scalpx").exists() and not (s.r / "var/lib/scalpx").exists()


def test_registre_lu_par_le_bot(tmp_path):
    assert sv.wine_origin(tmp_path / "absent") == sv.WineOrigin("inconnu", [], [])
    text, kb = wine_choice(sv.wine_origin(tmp_path / "absent"), False)
    assert "inconnue" in text and not any("uniw:del" in b[1] for row in kb for b in row)      # rien à supprimer : pas proposé
    assert kb[0][0] == ("✔ 🍷 Garder Wine", "d:uniw:keep")


def test_vieux_script_root_refuse(tmp_path):
    assert not sv.uninstall_safe(tmp_path / "absent")
    old = tmp_path / "vieux"
    old.write_text("apt-get purge -y wine")
    assert not sv.uninstall_safe(old) and sv.uninstall_safe(LINUX / "scalpx-uninstall.sh")
    inst = (LINUX / "install.sh").read_text(encoding="utf-8")
    assert "/usr/local/sbin/scalpx-uninstall --supprimer-wine" in inst                         # autorisé par sudo


# ---------------------------------------------------------------- Bot 4.37.0 : réserve de mémoire sur le disque
def _swap_env(s: Serveur, present: str = "", refuse: bool = False, libre: int = 90000) -> str:
    s.f("etc/fstab", "UUID=1 / ext4 defaults 0 1\n")
    (s.r / "etc/sysctl.d").mkdir(exist_ok=True)
    s.cmd("swapon", f'case "$1" in --noheadings) echo "{present}" ;; *) echo "swapon $1" >> "$R/appels"; exit {int(refuse)} ;; esac')
    s.cmd("dd", 'for a in "$@"; do case "$a" in of=*) echo > "${a#of=}" ;; esac; done')
    s.cmd("mkswap", ":")
    s.cmd("sysctl", ":")
    s.cmd("df", f"echo Avail; echo {libre}")
    txt = s.script("install.sh")
    bloc = txt[txt.index("SWAP=/swapfile-scalpx"):txt.index("# ------", txt.index("SWAP=/swapfile-scalpx"))]
    return ('set -euo pipefail; ok() { echo "$*"; }; warn() { echo "$*"; }\n' + bloc).replace("/swapfile-scalpx", f"{s.r}/swapfile-scalpx")


def test_swap_ajoute_une_seule_fois_puis_retire(tmp_path):
    s = Serveur(tmp_path)
    s.f("appels", "")
    code = _swap_env(s)
    s.lance(code)
    s.lance(code)                                                      # 🔧 relancée : pas de deuxième ligne
    fstab = (s.r / "etc/fstab").read_text()
    assert fstab.count("swapfile-scalpx none swap") == 1 and (s.r / "swapfile-scalpx").is_file()
    assert "swappiness = 10" in (s.r / "etc/sysctl.d/60-scalpx.conf").read_text()
    s.cmd("swapoff", ":")
    s.f("proc/swaps", "Filename Type\n")
    s.lance(s.script("scalpx-uninstall.sh").replace("/swapfile-scalpx", f"{s.r}/swapfile-scalpx"))
    assert (s.r / "etc/fstab").read_text() == "UUID=1 / ext4 defaults 0 1\n"
    assert not (s.r / "swapfile-scalpx").exists() and not (s.r / "etc/sysctl.d/60-scalpx.conf").exists()


@pytest.mark.parametrize("kw", [{"present": "/swap.img"}, {"refuse": True}, {"libre": 5000}])
def test_swap_deja_la_refuse_ou_disque_plein(tmp_path, kw):
    s = Serveur(tmp_path)
    s.f("appels", "")
    s.lance(_swap_env(s, **kw))
    assert not (s.r / "swapfile-scalpx").exists() and "scalpx" not in (s.r / "etc/fstab").read_text()
