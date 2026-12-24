"""Bot 3.21.0 : ☁️ sauvegarde complète (base + presets) et restauration au démarrage."""
from __future__ import annotations

import base64

import pytest

from core import fullbackup as fb
from storage.db import Database, Instance


def _db(path, folder):
    db = Database(path)
    db.add_instance(Instance("1_X", 1, "X", "", str(folder), 0, "", "DEMARRE", None, "EUR"))
    db.add_balance("1_X", 321.0, 321.0, 0.0, 2, "ACTIF")
    db.meta_set("opt_day", "3")
    return db


def test_archive_complete_puis_restauration(tmp_path):
    src = tmp_path / "ancien"
    src.mkdir()
    (src / "presets.json").write_text('{"presets": {"Martin": {"fast": "12"}}}')
    db = _db(src / "scalpx.db", tmp_path / "absent")
    data = fb.build(db, src, "3.21.0")
    man = fb.check(data)
    assert man["comptes"] == 1 and man["version_bot"] == "3.21.0"
    # nouveau serveur : base vide + presets différents
    new = tmp_path / "neuf"
    new.mkdir()
    Database(new / "scalpx.db").meta_set("x", "1")
    (new / "presets.json").write_text("{}")
    fb.stage(new, data)
    note = fb.apply_pending(new)
    assert "1 compte" in note and not (new / fb.PENDING).exists()
    assert "Martin" in (new / "presets.json").read_text() and list(new.glob("presets.json.avant_restauration_*"))
    db2 = Database(new / "scalpx.db")
    assert db2.meta_get("opt_day") == "3" and db2.balances("1_X", 0)
    assert fb.archive_missing(db2, tmp_path / "instances") == ["1_X"] and db2.list() == []
    assert fb.apply_pending(new) == ""                                     # rien à refaire


def test_archive_refusee(tmp_path):
    with pytest.raises(ValueError):
        fb.check(b"pas une archive")
    (tmp_path / fb.PENDING).write_bytes(b"abime")
    assert fb.apply_pending(tmp_path).startswith("ÉCHEC") and (tmp_path / f"{fb.PENDING}.refusee").exists()


class FauxGitHub:
    """Dépôt GitHub simulé (API Contents + API Git), aussi strict que le vrai : gros envoi refusé en 422, « sha » exigé pour
    remplacer un fichier, suppression d'un fichier absent refusée, branche qui n'avance que depuis son dernier commit."""

    def __init__(self, limite=10**9, vide=False):
        self.limite, self.blobs, self.trees, self.commits = limite, {}, {}, {}
        self.head, self.calls, self.avant_patch = "", [], None
        if not vide:
            self._commit({"README.md": self._blob(b"x")}, [])

    def _blob(self, data):
        sha = f"b{len(self.blobs)}"
        self.blobs[sha] = data
        return sha

    def _commit(self, files, parents):
        t, c = f"t{len(self.trees)}", f"c{len(self.commits)}"
        self.trees[t] = files
        self.commits[c] = {"tree": t, "parents": parents}
        self.head = c

    def files(self):
        return self.trees[self.commits[self.head]["tree"]] if self.head else {}

    def content(self, name):
        return self.blobs[self.files()[name]]

    def __call__(self, method, url, body=None):
        path = url.split("/repos/moi/scalpx-sauvegarde", 1)[1].strip("/")
        self.calls.append((method, path))
        if body and len(body.get("content") or "") > self.limite:
            return 422, {"message": "Sorry, the file is too large to be processed."}
        if path == "":
            return 200, {"default_branch": "main", "private": True}
        if path == "contents":
            return (200, [{"name": n} for n in self.files()]) if self.head else (404, {})
        if path.startswith("contents/"):
            name = path.split("/", 1)[1]
            if method == "GET":
                if name not in self.files():
                    return 404, {}
                return 200, {"sha": self.files()[name], "content": base64.b64encode(self.content(name)).decode()}
            if name in self.files() and body.get("sha") != self.files()[name]:
                return 422, {"message": "Invalid request.\n\n\"sha\" wasn't supplied."}
            self._commit({**self.files(), name: self._blob(base64.b64decode(body["content"]))}, [self.head])
            return 201, {}
        if not self.head:
            return 409, {"message": "Git Repository is empty."}
        if path == "git/ref/heads/main":
            return 200, {"object": {"sha": self.head}}
        if path == "git/blobs":
            assert body["encoding"] == "base64"
            return 201, {"sha": self._blob(base64.b64decode(body["content"]))}
        if path.startswith("git/commits/"):
            return 200, {"tree": {"sha": self.commits[path.rsplit("/", 1)[1]]["tree"]}}
        if path.startswith("git/trees/"):
            return 200, {"tree": [{"path": n} for n in self.trees[path.rsplit("/", 1)[1]]]}
        if path == "git/trees":
            files = dict(self.trees[body["base_tree"]])
            for e in body["tree"]:
                assert e["mode"] == "100644" and e["type"] == "blob"
                if e["sha"] is None:
                    if e["path"] not in files:
                        return 422, {"message": "GitRPC::BadObjectState"}
                    del files[e["path"]]
                else:
                    files[e["path"]] = e["sha"]
            self.trees[f"t{len(self.trees)}"] = files
            return 201, {"sha": f"t{len(self.trees) - 1}"}
        if path == "git/commits":
            c = f"c{len(self.commits)}"
            self.commits[c] = {"tree": body["tree"], "parents": body["parents"]}
            return 201, {"sha": c}
        assert (method, path) == ("PATCH", "git/refs/heads/main") and body["force"] is False
        if self.avant_patch:
            f, self.avant_patch = self.avant_patch, None
            f()
        if self.commits[body["sha"]]["parents"] != [self.head]:
            return 422, {"message": "Update is not a fast forward"}
        self.head = body["sha"]
        return 200, {}


def _cfg_gh(cfg):
    cfg.backup_token, cfg.backup_repo = "tok", "moi/scalpx-sauvegarde"
    return cfg


def test_envoi_et_lecture_github(tmp_path, cfg):
    _cfg_gh(cfg)
    db = _db(tmp_path / "s.db", tmp_path)
    data = fb.build(db, tmp_path)
    gh = FauxGitHub()
    assert fb.push(cfg, data, gh) == "" and gh.content("sauvegarde.tar.xz") == data
    got, err = fb.fetch(cfg, gh)
    assert err == "" and got == data
    from core import crypt                                             # chiffrée : remplace la version en clair
    cfg.backup_key = crypt.new_key("motdepasse-1")
    assert fb.push(cfg, data, gh) == "" and set(gh.files()) == {"README.md", "sauvegarde.enc"}
    got, err = fb.fetch(cfg, gh)
    assert crypt.is_encrypted(got) and crypt.decrypt(got, password="motdepasse-1") == data
    assert fb.check(crypt.decrypt(got, cfg.backup_key))["comptes"] == 1


def test_grosse_sauvegarde_en_morceaux(cfg, monkeypatch):
    """Bot 4.36.4 : GitHub refuse les gros fichiers (422). Morceaux dans un seul commit, relus à l'identique ; l'ancien fichier
    entier (ou les morceaux en trop) est retiré ; presets écrits pendant l'envoi conservés."""
    from core import ghbackup as g
    monkeypatch.setattr(g, "PART_BYTES", 1000)
    _cfg_gh(cfg)
    gh = FauxGitHub(limite=1400)
    big, mid, small = bytes(range(256)) * 10, b"m" * 1500, b"petit"
    err = g.put(cfg, "sauvegarde.enc", big, "Sauvegarde", gh)            # ancien envoi : la raison de GitHub est affichée
    assert "422" in err and "too large" in err
    assert g.put(cfg, "sauvegarde.enc", small, "Sauvegarde", gh) == ""  # déposée par une version précédente
    gh.avant_patch = lambda: g.put(cfg, "presets.enc", b"p", "Presets", gh)
    n = len(gh.commits)
    assert g.put_big(cfg, "sauvegarde.enc", big, "Sauvegarde", (), gh) == ""
    assert set(gh.files()) == {"README.md", "presets.enc", "sauvegarde.enc.001", "sauvegarde.enc.002", "sauvegarde.enc.003"}
    assert len(gh.commits) == n + 3 and g.get_big(cfg, ("sauvegarde.enc",), gh) == (big, "")
    import importlib.util                                               # conftest neutralise ghbackup.existing : copie neuve
    spec = importlib.util.spec_from_file_location("gh_neuf", g.__file__)
    neuf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(neuf)
    assert neuf.existing(cfg, gh) == ({"sauvegarde.enc", "presets.enc"}, "")
    assert g.put_big(cfg, "sauvegarde.enc", mid, "Sauvegarde", (), gh) == "" and "sauvegarde.enc.003" not in gh.files()
    assert g.get_big(cfg, ("sauvegarde.enc",), gh) == (mid, "")
    assert g.put_big(cfg, "sauvegarde.enc", small, "Sauvegarde", (), gh) == ""
    assert set(gh.files()) == {"README.md", "presets.enc", "sauvegarde.enc"}


def test_envoi_interrompu_ou_depot_vide(cfg, monkeypatch):
    from core import ghbackup as g
    monkeypatch.setattr(g, "PART_BYTES", 1000)
    _cfg_gh(cfg)
    gh = FauxGitHub(vide=True)                                          # dépôt créé à la main, sans aucun commit
    assert g.put_big(cfg, "sauvegarde.enc", b"a" * 1500, "Sauvegarde", (), gh) == ""
    head = gh.head

    def coupe(m, u, b=None):
        if u.endswith("/git/trees") and m == "POST":
            raise OSError("réseau coupé")
        return gh(m, u, b)
    assert "réseau coupé" in g.put_big(cfg, "sauvegarde.enc", b"b" * 2500, "Sauvegarde", (), coupe)
    assert gh.head == head and g.get_big(cfg, ("sauvegarde.enc",), gh) == (b"a" * 1500, "")   # précédente intacte
    assert g.get_big(cfg, ("sauvegarde.tar.xz",), gh) == (b"", "aucune sauvegarde dans le dépôt")
    del gh.files()["sauvegarde.enc.001"]
    assert "manque un morceau" in g.get_big(cfg, ("sauvegarde.enc",), gh)[1]


def test_ancienne_archive_gz_et_index_recrees(tmp_path):
    """Bot 4.36.4 : les archives tar.gz d'avant se restaurent toujours ; les index retirés de la copie sont recréés."""
    import io
    import tarfile
    db = _db(tmp_path / "s.db", tmp_path)
    data = fb.build(db, tmp_path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(data)) as src, tarfile.open(fileobj=buf, mode="w:gz") as out:
        for m in src.getmembers():
            out.addfile(m, src.extractfile(m))
    for i, blob in enumerate((buf.getvalue(), data)):
        d = tmp_path / f"n{i}"
        d.mkdir()
        fb.stage(d, blob)
        assert "1 compte" in fb.apply_pending(d)
        got = Database(d / "scalpx.db")
        assert got.balances("1_X", 0) and got._all("SELECT 1 FROM sqlite_master WHERE name='ix_bal'")
    for abime in (data[:200], data[:100] + b"\x00" * 50 + data[150:]):
        with pytest.raises(ValueError):
            fb.check(abime)


def test_copie_de_la_base_sans_bloquer_le_bot(tmp_path):
    """Bot 4.36.4 : la copie n'attend pas (et ne prend pas) le verrou de la base ; dernières écritures comprises."""
    import threading
    db = _db(tmp_path / "s.db", tmp_path)
    db.meta_set("dernier", "oui")
    with db._lock:
        t = threading.Thread(target=db.backup_to, args=(tmp_path / "copie.db",), daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive()
    assert Database(tmp_path / "copie.db").meta_get("dernier") == "oui"


def test_importer_accepte_tous_les_formats_de_sauvegarde(tmp_path):
    """Bot 4.2.0 : 📥 Importer lit le texte exporté, presets.txt / presets.enc de GitHub, presets.json et la sauvegarde
    complète (tar.gz ou .enc) : les presets reviennent à l'identique."""
    from core import crypt, presets as ps
    st = ps.PresetStore(tmp_path / "presets.json")
    st.put("Martin", {"fast": "12", "lot": "0.02"})
    st.put("🧩 Base avant optimisation", {"fast": "9"})
    want = {"Martin": {"fast": "12", "lot": "0.02"}, "🧩 Base avant optimisation": {"fast": "9"}}
    txt = ps.export_text(st, st.names()).encode("utf-8")
    db = _db(tmp_path / "s.db", tmp_path)
    full = fb.build(db, tmp_path)
    key = crypt.new_key("motdepasse-1")
    for blob in (txt, (tmp_path / "presets.json").read_bytes(), full,
                 crypt.encrypt(txt, key), crypt.encrypt(full, key)):
        text = ps.import_text_from(blob, key_b64=key) if crypt.is_encrypted(blob) else ps.import_text_from(blob)
        assert ps.parse_import(text)[0] == want
    with pytest.raises(ValueError, match="mot de passe requis"):
        ps.import_text_from(crypt.encrypt(txt, key))
    assert ps.parse_import(ps.import_text_from(crypt.encrypt(txt, key), password="motdepasse-1"))[0] == want
    with pytest.raises(ValueError):
        ps.parse_import(ps.import_text_from(b"\x00\x01binaire"))
