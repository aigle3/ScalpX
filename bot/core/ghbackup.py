"""☁️ Sauvegarde sur GitHub, propre à chaque utilisateur (Bot 4.2.0).

Le code de ScalpX est public ; la sauvegarde va dans un dépôt PRIVÉ du compte GitHub de l'utilisateur
(`<son login>/scalpx-sauvegarde`), avec SON jeton (BACKUP_TOKEN) et, s'il le veut, chiffrée par son mot de passe
(BACKUP_KEY, voir core.crypt). Activée depuis Telegram : le bot crée lui-même le dépôt si le jeton le permet.
- presets (format de 📤 Exporter) : `presets.txt`, ou `presets.enc` chiffré ; réécrits dès qu'ils changent ;
- sauvegarde complète (core.fullbackup) : `sauvegarde.tar.xz`, ou `sauvegarde.enc` chiffrée ; chaque nuit. Bot 4.36.4 :
  au-delà de PART_BYTES, découpée en `sauvegarde.enc.001`, `.002`… (GitHub refuse les gros envois : erreur 422).
Chaque version reste dans l'historique du dépôt.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import socket
import urllib.error
import urllib.request

from core.config import Config

log = logging.getLogger(__name__)
API = "https://api.github.com"
PATH = "presets.txt"
PATH_ENC = "presets.enc"
DEFAULT_NAME = "scalpx-sauvegarde"
PART_BYTES = 10 * 2**20                     # taille d'un morceau, bien en dessous de ce que l'API de GitHub refuse


def repo(cfg: Config) -> str:
    """Dépôt de sauvegarde ('' = sauvegarde non activée)."""
    if not cfg.backup_token:
        return ""
    return (cfg.backup.github or cfg.backup_repo or "").strip()


def _req(cfg: Config, method: str, url: str, body: dict | None = None, raw: bool = False) -> tuple[int, dict | bytes]:
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {cfg.backup_token}", "User-Agent": "scalpx-bot", "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json"})
    from core.github import _ssl_context
    try:
        with urllib.request.urlopen(r, timeout=120, context=_ssl_context()) as resp:
            content = resp.read()
            return resp.status, (content if raw else json.loads(content or b"{}"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, (b"" if raw else json.loads(e.read() or b"{}"))
        except ValueError:
            return e.code, (b"" if raw else {})


def explain(code: int, body: object = None) -> str:
    """Erreur GitHub en clair. Bot 4.36.4 : avec le message de GitHub, qui seul dit la cause d'un 422."""
    said = ""
    if isinstance(body, dict):
        errs = body.get("errors") if isinstance(body.get("errors"), list) else []
        said = " ; ".join(str(x) for x in [body.get("message"), *(e.get("message") if isinstance(e, dict) else e for e in errs)]
                          if x)[:300]
    known = {401: "jeton BACKUP_TOKEN refusé (expiré ou faux)",
            403: "jeton sans droit d'écriture sur le dépôt de sauvegarde (Contents : Read and write)",
            404: "dépôt de sauvegarde introuvable (crée-le, privé, et donne l'accès au jeton)"}.get(code)
    if known and code != 403:
        return known
    return (known or f"erreur GitHub {code}") + (f" : {said}" if said else "")


def digest(data: str | bytes) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()[:16]


def ensure_repo(cfg: Config, http=None) -> tuple[str, str]:
    """(dépôt, erreur) : dépôt PRIVÉ de sauvegarde du compte du jeton. Essaie `scalpx-sauvegarde`, puis
    `scalpx-sauvegarde-2` … `-6` : un dépôt PRIVÉ existant est repris (sauvegarde d'une installation précédente), un nom
    déjà pris par un dépôt public ou refusé par GitHub (nom récemment supprimé, réservé…) passe au suivant, sinon il est
    créé. Jamais d'exception : toute impossibilité revient en message d'erreur."""
    call = http or (lambda m, u, b=None: _req(cfg, m, u, b))
    try:
        if cfg.backup.github:                                   # dépôt imposé dans config.toml
            name = cfg.backup.github.strip()
            code, info = call("GET", f"{API}/repos/{name}")
            if code != 200:
                return "", explain(code)
            return (name, "") if info.get("private", True) else ("", f"le dépôt {name} est public : passe-le en privé")
        code, me = call("GET", f"{API}/user")
        if code != 200 or not isinstance(me, dict) or not me.get("login"):
            return "", explain(code if code != 200 else 401)
        login = me["login"]
        cant_create = False
        for i in range(1, 7):
            name = f"{login}/{DEFAULT_NAME}" + (f"-{i}" if i > 1 else "")
            code, info = call("GET", f"{API}/repos/{name}")
            if code == 200:
                if isinstance(info, dict) and info.get("private", False):
                    return name, ""
                continue                                        # nom pris par un dépôt public : jamais utilisé
            if code != 404:
                return "", explain(code)
            if cant_create:
                continue
            code, _ = call("POST", f"{API}/user/repos", {"name": name.split("/", 1)[1], "private": True, "auto_init": True,
                                                        "description": "Sauvegarde privée de ScalpX (créée par le bot)"})
            if code in (200, 201):
                log.info("dépôt de sauvegarde %s créé (privé)", name)
                return name, ""
            if code in (403, 404):                              # jeton limité à un dépôt : pas le droit d'en créer
                cant_create = True
                continue
            # 422 et autres : nom indisponible (récemment supprimé, réservé…) → nom suivant
        if cant_create:
            return "", (f"le jeton ne peut pas créer de dépôt : crée toi-même un dépôt PRIVÉ « {DEFAULT_NAME} » sur GitHub, "
                        "donne-lui l'accès au jeton (Contents : Read and write), puis renvoie le jeton")
        return "", f"aucun nom de dépôt disponible ({DEFAULT_NAME} à {DEFAULT_NAME}-6)"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return "", f"GitHub injoignable : {exc}"


def put(cfg: Config, path: str, data: bytes, message: str, http=None) -> str:
    """Écrit un fichier du dépôt de sauvegarde ('' si OK, sinon l'erreur)."""
    rp = repo(cfg)
    if not rp:
        return "sauvegarde GitHub non activée (🛠 Système → ☁️ Sauvegarde)"
    call = http or (lambda m, u, b=None: _req(cfg, m, u, b))
    url = f"{API}/repos/{rp}/contents/{path}"
    try:
        code, cur = call("GET", url)
        if code not in (200, 404):
            return explain(code, cur)
        body = {"message": f"{message} ({socket.gethostname()})", "content": base64.b64encode(data).decode("ascii")}
        if code == 200 and isinstance(cur, dict) and cur.get("sha"):
            body["sha"] = cur["sha"]
        code, ans = call("PUT", url, body)
        if code in (200, 201):
            return ""
        log.warning("écriture de %s refusée par GitHub (%d Ko) : %s", path, len(data) // 1024, explain(code, ans))
        return explain(code, ans)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"GitHub injoignable : {exc}"


def _base_name(name: str) -> str:
    """`sauvegarde.enc.002` → `sauvegarde.enc`."""
    return re.sub(r"\.\d{3}$", "", name)


class _Refused(Exception):
    pass


def put_big(cfg: Config, path: str, data: bytes, message: str, replaces: tuple[str, ...] = (), http=None) -> str:
    """Bot 4.36.4 : gros fichier, en morceaux de PART_BYTES, dans UN seul commit (API Git : blobs, arbre, commit, branche).
    Tout ou rien : une coupure en route laisse la sauvegarde précédente intacte. L'ancienne version de `path` et les fichiers
    `replaces` (entiers ou en morceaux) sont retirés dans le même commit, et restent dans l'historique du dépôt."""
    rp = repo(cfg)
    if not rp:
        return "sauvegarde GitHub non activée (🛠 Système → ☁️ Sauvegarde)"
    call = http or (lambda m, u, b=None: _req(cfg, m, u, b))
    base = f"{API}/repos/{rp}"

    def ok(step: str, method: str, url: str, body: dict | None = None) -> dict:
        code, ans = call(method, url, body)
        if code not in (200, 201):
            log.warning("sauvegarde GitHub, %s (%d Ko) : %s", step, len(data) // 1024, explain(code, ans))
            raise _Refused(explain(code, ans))
        return ans if isinstance(ans, dict) else {}

    try:
        branch = ok("dépôt", "GET", base).get("default_branch") or "main"
        ref = f"{base}/git/ref/heads/{branch}"
        if call("GET", ref)[0] in (404, 409):                   # dépôt sans aucun commit : l'API Git y est refusée
            err = put(cfg, "README.md", "Sauvegarde privée de ScalpX.\n".encode(), "Premier commit", http)
            if err:
                return err
        chunks = [data[i:i + PART_BYTES] for i in range(0, len(data), PART_BYTES)] or [b""]
        names = [path] if len(chunks) == 1 else [f"{path}.{i:03d}" for i in range(1, len(chunks) + 1)]
        new = [{"path": n, "mode": "100644", "type": "blob",
                "sha": ok(f"envoi de {n}", "POST", f"{base}/git/blobs",
                          {"content": base64.b64encode(c).decode("ascii"), "encoding": "base64"})["sha"]}
               for n, c in zip(names, chunks)]
        for attempt in (1, 2, 3):
            head = ok("branche", "GET", ref)["object"]["sha"]
            tree = ok("dernier commit", "GET", f"{base}/git/commits/{head}")["tree"]["sha"]
            old = [x["path"] for x in ok("liste des fichiers", "GET", f"{base}/git/trees/{tree}").get("tree", [])]
            gone = [{"path": n, "mode": "100644", "type": "blob", "sha": None} for n in old
                    if n not in names and _base_name(n) in (path, *replaces)]
            t = ok("arbre", "POST", f"{base}/git/trees", {"base_tree": tree, "tree": new + gone})["sha"]
            c = ok("commit", "POST", f"{base}/git/commits",
                   {"message": f"{message} ({socket.gethostname()})", "tree": t, "parents": [head]})["sha"]
            code, ans = call("PATCH", f"{base}/git/refs/heads/{branch}", {"sha": c, "force": False})
            if code == 200:
                return ""
            if code not in (409, 422) or attempt == 3:          # 422 ici : presets écrits entre-temps → on repart du nouveau commit
                log.warning("sauvegarde GitHub, mise à jour de la branche : %s", explain(code, ans))
                return explain(code, ans)
        return ""
    except _Refused as exc:
        return str(exc)
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
        return f"GitHub injoignable ou réponse inattendue : {exc}"


def _names(cfg: Config, call) -> tuple[list[str], str]:
    """(noms des fichiers à la racine du dépôt, erreur) ; dépôt vide → liste vide."""
    code, cur = call("GET", f"{API}/repos/{repo(cfg)}/contents")
    if code == 404:
        return [], ""
    if code != 200:
        return [], explain(code, cur)
    return ([str(x.get("name", "")) for x in cur] if isinstance(cur, list) else []), ""


def get_big(cfg: Config, paths: tuple[str, ...], http=None) -> tuple[bytes, str]:
    """Premier fichier présent parmi `paths`, entier ou en morceaux (put_big)."""
    if not repo(cfg):
        return b"", "sauvegarde GitHub non activée (🛠 Système → ☁️ Sauvegarde)"
    call = http or (lambda m, u, b=None: _req(cfg, m, u, b))
    try:
        names, err = _names(cfg, call)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return b"", f"GitHub injoignable : {exc}"
    if err:
        return b"", err
    for p in paths:
        parts = [p] if p in names else sorted(n for n in names if n != p and _base_name(n) == p)
        if not parts:
            continue
        if parts != [p] and parts != [f"{p}.{i:03d}" for i in range(1, len(parts) + 1)]:
            return b"", f"sauvegarde incomplète dans le dépôt : il manque un morceau de {p}"
        out = []
        for n in parts:
            blob, err, _ = get(cfg, n, http)
            if err:
                return b"", err
            out.append(blob)
        return b"".join(out), ""
    return b"", "aucune sauvegarde dans le dépôt"


def get(cfg: Config, path: str, http=None) -> tuple[bytes, str, int]:
    """(contenu, erreur, code HTTP) d'un fichier du dépôt de sauvegarde (contenu brut : marche au-delà de 1 Mo)."""
    rp = repo(cfg)
    if not rp:
        return b"", "sauvegarde GitHub non activée (🛠 Système → ☁️ Sauvegarde)", 0
    url = f"{API}/repos/{rp}/contents/{path}"
    try:
        if http is not None:
            code, cur = http("GET", url)
            return ((base64.b64decode(cur.get("content", "")), "", 200) if code == 200 else (b"", explain(code), code))
        code, content = _req(cfg, "GET", url, raw=True)
        return (content, "", 200) if code == 200 else (b"", explain(code), code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return b"", f"GitHub injoignable : {exc}", 0


BACKUP_FILES = ("sauvegarde.enc", "sauvegarde.tar.xz", "sauvegarde.tar.gz", "presets.enc", "presets.txt")


def existing(cfg: Config, http=None) -> tuple[set[str], str]:
    """Bot 4.4.0 : ({fichiers de sauvegarde déjà présents}, erreur). Dépôt vide (aucun commit) → ensemble vide."""
    rp = repo(cfg)
    if not rp:
        return set(), "sauvegarde GitHub non activée (🛠 Système → ☁️ Sauvegarde)"
    call = http or (lambda m, u, b=None: _req(cfg, m, u, b))
    try:
        names, err = _names(cfg, call)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return set(), f"GitHub injoignable : {exc}"
    return {_base_name(n) for n in names} & set(BACKUP_FILES), err


def get_first(cfg: Config, paths: tuple[str, ...], http=None) -> tuple[bytes, str]:
    """Premier fichier présent parmi `paths` (version chiffrée d'abord)."""
    last = ""
    for p in paths:
        data, err, code = get(cfg, p, http)
        if not err:
            return data, ""
        if code != 404:
            return b"", err
        last = err
    return b"", ("aucune sauvegarde dans le dépôt" if last.startswith("dépôt de sauvegarde introuvable") else last)


def push(cfg: Config, text: str, http=None) -> str:
    """Presets → `presets.enc` (chiffrés si BACKUP_KEY) ou `presets.txt`."""
    data = text.encode("utf-8")
    if cfg.backup_key:
        from core import crypt
        return put(cfg, PATH_ENC, crypt.encrypt(data, cfg.backup_key), "Presets (chiffrés)", http)
    return put(cfg, PATH, data, "Presets", http)


def fetch(cfg: Config, http=None) -> tuple[bytes, str]:
    """Dernière sauvegarde des presets, BRUTE (chiffrée ou non : 📥 Importer s'en charge)."""
    return get_first(cfg, (PATH_ENC, PATH), http)
