"""Registre SQLite : instances, état souhaité, historique (soldes, cycles, clôtures au seuil d'arrêt, retraits,
événements, versions de l'EA, déploiements). Aucun mot de passe n'est jamais stocké ici."""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

# Historique des soldes (Bot 4.22.1) : détaillé 120 j, puis 1 point / 15 min jusqu'à 1000 j (rapport PDF)
FULL_DAYS = 120
KEEP_DAYS = 1000
COMPACT_STEP_S = 900

# États souhaités d'une instance
EN_CREATION = "EN_CREATION"
DEMARRE = "DEMARRE"
ARRETE = "ARRETE"
MAINTENANCE = "MAINTENANCE"
ARCHIVE = "ARCHIVE"
DESIRED_STATES = (EN_CREATION, DEMARRE, ARRETE, MAINTENANCE, ARCHIVE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS instances(
  id TEXT PRIMARY KEY, login INTEGER NOT NULL, server TEXT NOT NULL, alias TEXT DEFAULT '',
  folder TEXT NOT NULL, created_at INTEGER NOT NULL, ea_version TEXT DEFAULT '',
  desired_state TEXT NOT NULL, archived_at INTEGER, currency TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS balances(
  iid TEXT, ts INTEGER, balance REAL, equity REAL, floating_ea REAL, cycle INTEGER, etat TEXT);
CREATE INDEX IF NOT EXISTS ix_bal ON balances(iid, ts);
CREATE TABLE IF NOT EXISTS events(
  iid TEXT, ts INTEGER, type TEXT, prio INTEGER, text TEXT);
CREATE INDEX IF NOT EXISTS ix_ev ON events(ts);
CREATE TABLE IF NOT EXISTS cycles(
  iid TEXT, cycle INTEGER, started_ts INTEGER, ended_ts INTEGER, final_balance REAL, withdrawn REAL);
CREATE TABLE IF NOT EXISTS closures500(
  iid TEXT, ts INTEGER, kind TEXT, final_balance REAL, delta REAL);
CREATE TABLE IF NOT EXISTS withdrawals(
  iid TEXT, ts INTEGER, amount REAL, balance_before REAL, balance_after REAL);
CREATE TABLE IF NOT EXISTS versions(
  iid TEXT, ts INTEGER, version TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS deployments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, started_ts INTEGER, ended_ts INTEGER, from_version TEXT,
  to_version TEXT, status TEXT, targets TEXT, report TEXT, pending TEXT);
CREATE TABLE IF NOT EXISTS absences(
  iid TEXT, left_ts INTEGER, back_ts INTEGER);
CREATE TABLE IF NOT EXISTS incidents(
  iid TEXT, ts INTEGER, kind TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS actions(
  ts INTEGER, iid TEXT, ok INTEGER, text TEXT, result TEXT);
CREATE INDEX IF NOT EXISTS ix_act ON actions(ts);
CREATE TABLE IF NOT EXISTS labo(
  iid TEXT, ts INTEGER, kind TEXT, sc TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS ix_labo ON labo(ts);
CREATE TABLE IF NOT EXISTS opt_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, grp TEXT, status TEXT, summary TEXT, applied TEXT, bt INTEGER,
  reverted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS backtests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created INTEGER, kind TEXT, d_from INTEGER, d_to INTEGER, model TEXT,
  source TEXT, status TEXT, result TEXT, ended INTEGER, error TEXT);
"""


@dataclass
class Instance:
    id: str
    login: int
    server: str
    alias: str
    folder: str
    created_at: int
    ea_version: str
    desired_state: str
    archived_at: int | None = None
    currency: str = ""

    @property
    def label(self) -> str:
        """Alias lisible, sinon le login."""
        return self.alias or str(self.login)


def _row_to_inst(r: sqlite3.Row) -> Instance:
    return Instance(r["id"], r["login"], r["server"], r["alias"] or "", r["folder"], r["created_at"],
                    r["ea_version"] or "", r["desired_state"], r["archived_at"], r["currency"] or "")


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._cx = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._cx.row_factory = sqlite3.Row
        with self._lock:
            try:
                # journal WAL : chaque écriture (solde, événement, méta) ne force plus deux synchronisations disque,
                # les lectures ne bloquent pas les écritures ; NORMAL reste sûr en WAL (au pire la dernière écriture
                # est perdue sur coupure de courant, la base n'est jamais corrompue)
                self._cx.execute("PRAGMA journal_mode=WAL")
                self._cx.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.DatabaseError:
                pass                                            # système de fichiers sans WAL : mode par défaut
            self._cx.executescript(SCHEMA)
            self._cx.commit()

    def backup_to(self, dest: Path | str) -> None:
        """Copie cohérente de la base (API de sauvegarde SQLite, sans arrêter le bot). Bot 4.36.4 : lue par une connexion à
        part (WAL), sans le verrou : avec une grosse base, le bot restait bloqué pendant toute la copie."""
        dest = Path(dest)
        tmp = dest.with_name(dest.name + ".tmp")
        src = sqlite3.connect(self.path, timeout=10)
        out = sqlite3.connect(str(tmp))
        try:
            src.backup(out)
        finally:
            out.close()
            src.close()
        os.replace(tmp, dest)

    def close(self) -> None:
        with self._lock:
            self._cx.close()

    def _exec(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._cx.execute(sql, tuple(args))
            self._cx.commit()
            return cur

    def _all(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._cx.execute(sql, tuple(args)).fetchall())

    # ---- méta (message du tableau de bord, serveurs mémorisés, mises à jour…)
    def meta_get(self, key: str, default: str = "") -> str:
        r = self._all("SELECT value FROM meta WHERE key=?", (key,))
        return r[0]["value"] if r else default

    def meta_set(self, key: str, value: str) -> None:
        self._exec("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, value))

    # ---- instances
    def add_instance(self, inst: Instance) -> None:
        """Nouvelle instance. Si le même compte avait été supprimé (ligne ARCHIVE conservée avec son historique), on le réactive.
        Bot 4.30.1 : sa date d'ajout d'origine est gardée (rapport PDF) ; la date du retour va dans la méta « recree »."""
        self.release(inst.id)
        old = self.get(inst.id)
        if old is not None and old.desired_state == ARCHIVE:
            self.meta_set(f"avant_recreation:{inst.id}", json.dumps(asdict(old)))      # remise en place si la création échoue
            self._exec("UPDATE instances SET login=?, server=?, alias=?, folder=?, created_at=?, ea_version=?, desired_state=?, "
                       "archived_at=NULL, currency=? WHERE id=?",
                       (inst.login, inst.server, inst.alias, inst.folder, min(old.created_at, inst.created_at),
                        inst.ea_version, inst.desired_state, inst.currency, inst.id))
            self._exec("UPDATE absences SET back_ts=? WHERE iid=? AND back_ts IS NULL", (inst.created_at, inst.id))
            self.meta_set(f"recree:{inst.id}", str(inst.created_at))
            self.meta_set(f"preset_ok:{inst.id}", "")                                   # à réaligner sur le preset ⭐ actif
            return
        self.meta_set(f"avant_recreation:{inst.id}", "")
        # soldes déjà connus sans ligne (essai de création raté avant la 4.30.1) : le premier donne la date d'ajout d'origine
        t = self._all("SELECT MIN(ts) AS t FROM balances WHERE iid=? AND ts<?", (inst.id, inst.created_at))[0]["t"]
        if t is not None:
            self.meta_set(f"recree:{inst.id}", str(inst.created_at))
            self.meta_set(f"preset_ok:{inst.id}", "")
        self._exec("INSERT INTO instances(id,login,server,alias,folder,created_at,ea_version,desired_state,currency) "
                   "VALUES(?,?,?,?,?,?,?,?,?)",
                   (inst.id, inst.login, inst.server, inst.alias, inst.folder, inst.created_at if t is None else int(t),
                    inst.ea_version, inst.desired_state, inst.currency))

    def get(self, iid: str) -> Instance | None:
        r = self._all("SELECT * FROM instances WHERE id=?", (iid,))
        return _row_to_inst(r[0]) if r else None

    def exists_active(self, iid: str) -> bool:
        """Vrai si une instance non archivée porte déjà cet identifiant."""
        r = self._all("SELECT 1 FROM instances WHERE id=? AND desired_state<>?", (iid, ARCHIVE))
        return bool(r)

    def list(self, include_archived: bool = False, states: tuple[str, ...] | None = None) -> list[Instance]:
        sql = "SELECT * FROM instances"
        cond: list[str] = []
        args: list[Any] = []
        if not include_archived:
            cond.append("desired_state<>?")
            args.append(ARCHIVE)
        if states:
            cond.append("desired_state IN (%s)" % ",".join("?" * len(states)))
            args += list(states)
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY created_at, id"
        return [_row_to_inst(r) for r in self._all(sql, args)]

    # Bot 4.38.0 : arrêt voulu par l'utilisateur (🛑). Tient face à TOUTES les relances automatiques (garage, week-end, mise à
    # jour de l'EA, surveillance, redémarrage du bot ou du VPS) jusqu'à un lancement demandé dans Telegram.
    def held(self, iid: str) -> bool:
        return self.meta_get("ustop:" + iid) == "1"

    def hold(self, iid: str) -> None:
        self.meta_set("ustop:" + iid, "1")
        self.set_desired(iid, ARRETE)

    def release(self, iid: str) -> None:
        if self.held(iid):
            self.meta_set("ustop:" + iid, "")

    def set_desired(self, iid: str, state: str) -> None:
        assert state in DESIRED_STATES, state
        if state in (DEMARRE, MAINTENANCE) and self.held(iid):
            return                                       # une tâche en cours ne défait pas l'arrêt demandé
        self._exec("UPDATE instances SET desired_state=? WHERE id=?", (state, iid))

    def set_version(self, iid: str, version: str, note: str = "") -> None:
        cur = self.get(iid)
        self._exec("UPDATE instances SET ea_version=? WHERE id=?", (version, iid))
        if cur is None or cur.ea_version != version:
            self._exec("INSERT INTO versions(iid,ts,version,note) VALUES(?,?,?,?)", (iid, int(time.time()), version, note))

    def set_currency(self, iid: str, cur: str) -> None:
        self._exec("UPDATE instances SET currency=? WHERE id=?", (cur, iid))

    def archive(self, iid: str, sortie: bool = True) -> None:
        """sortie=False (Bot 4.30.1) : compte seulement absent de ce serveur après une restauration ; s'il est recréé, le
        rapport PDF le suit sans interruption. Sinon (« Supprimer ») : son argent sort, puis revient s'il est recréé."""
        now = int(time.time())
        self._exec("UPDATE instances SET desired_state=?, archived_at=? WHERE id=?", (ARCHIVE, now, iid))
        if sortie:
            self._exec("INSERT INTO absences(iid,left_ts,back_ts) VALUES(?,?,NULL)", (iid, now))

    def delete_instance(self, iid: str) -> None:
        """Échec de création : aucune instance fantôme. Compte neuf : suppression pure du registre. Compte qui avait déjà un
        historique (Bot 4.30.1) : la ligne ARCHIVE d'avant l'essai est remise, avec sa date d'ajout d'origine."""
        try:
            old = Instance(**json.loads(self.meta_get(f"avant_recreation:{iid}") or "null"))
        except (TypeError, ValueError):
            old = None
        self._exec("DELETE FROM instances WHERE id=?", (iid,))
        if old is None:
            return
        back = int(self.meta_get(f"recree:{iid}") or 0)
        self._exec("INSERT INTO instances(id,login,server,alias,folder,created_at,ea_version,desired_state,archived_at,currency) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (old.id, old.login, old.server, old.alias, old.folder, old.created_at, old.ea_version, ARCHIVE,
                    old.archived_at, old.currency))
        self._exec("UPDATE absences SET back_ts=NULL WHERE iid=? AND back_ts=?", (iid, back))

    def absences(self, iid: str) -> list[tuple[int, int]]:
        """Bot 4.30.1 : périodes terminées où le compte était supprimé du bot : [(départ, retour)]."""
        return [(int(r["left_ts"]), int(r["back_ts"])) for r in self._all(
            "SELECT left_ts, back_ts FROM absences WHERE iid=? AND back_ts IS NOT NULL ORDER BY left_ts", (iid,))]

    def reparer_dates_ajout(self, now: float | None = None) -> int:
        """Bot 4.30.1, une seule fois par base : avant, recréer un compte remplaçait sa date d'ajout. Elle est retrouvée par
        son premier solde enregistré. Une suppression volontaire est reconnue au journal des actions (gardé 30 j) ; plus
        ancienne, elle est supposée volontaire. Renvoie le nombre de dates corrigées."""
        if self.meta_get("dates_ajout_reparees"):
            return 0
        now = int(now if now is not None else time.time())

        def supprime(iid: str, lo: int, hi: int) -> int | None:
            r = self._all("SELECT MAX(ts) AS t FROM actions WHERE iid=? AND ts>=? AND ts<=? AND text LIKE 'COMPTE supprimé%'",
                          (iid, lo, hi))
            return r[0]["t"]
        n = 0
        for inst in self.list(include_archived=True):
            r = self._all("SELECT MIN(ts) AS t FROM balances WHERE iid=? AND ts<?", (inst.id, inst.created_at))
            if r[0]["t"] is not None:
                dernier = int(self.balances_last(inst.id, 0, inst.created_at)["ts"])
                parti = supprime(inst.id, dernier - 120, inst.created_at)
                if parti is None and inst.created_at < now - 30 * 86400:
                    parti = dernier
                if parti is not None:
                    self._exec("INSERT INTO absences VALUES(?,?,?)", (inst.id, int(parti), inst.created_at))
                self._exec("UPDATE instances SET created_at=? WHERE id=?", (int(r[0]["t"]), inst.id))
                n += 1
            if inst.desired_state == ARCHIVE and inst.archived_at and (
                    inst.archived_at < now - 30 * 86400
                    or supprime(inst.id, inst.archived_at - 120, inst.archived_at + 120) is not None):
                self._exec("INSERT INTO absences VALUES(?,?,NULL)", (inst.id, inst.archived_at))
        self.meta_set("dates_ajout_reparees", str(now))
        return n

    # ---- historique
    def add_balance(self, iid: str, balance: float, equity: float, floating: float, cycle: int, etat: str,
                    ts: int | None = None) -> None:
        self._exec("INSERT INTO balances VALUES(?,?,?,?,?,?,?)",
                   (iid, ts or int(time.time()), balance, equity, floating, cycle, etat))

    def balances(self, iid: str, since: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM balances WHERE iid=? AND ts>=? ORDER BY ts", (iid, since))

    def balances_sampled(self, iid: str, since: int, until: int, step: int) -> list[sqlite3.Row]:
        """Bot 4.22.0 (rapport PDF) : un point par tranche de `step` s (le dernier de la tranche), sans charger 1 point/min."""
        return self._all("SELECT MAX(ts) AS ts, balance, equity FROM balances WHERE iid=? AND ts>=? AND ts<=? "
                         "GROUP BY ts / ? ORDER BY ts", (iid, since, until, max(1, int(step))))

    def balances_tous(self, iid: str, since: int, until: int) -> list[tuple[int, float, float]]:
        """Bot 4.36.1 : tous les relevés (ts, solde, équité) de la période, dans l'ordre (baisses du rapport PDF).
        Tuples simples : jusqu'à 170 000 lignes par compte."""
        with self._lock:
            cur = self._cx.cursor()
            cur.row_factory = None
            return cur.execute("SELECT ts, balance, COALESCE(equity, 0) FROM balances WHERE iid=? AND ts>=? AND ts<=? "
                               "ORDER BY ts, rowid", (iid, since, until)).fetchall()

    def balances_low(self, iid: str, since: int, until: int, seuil: float) -> list[sqlite3.Row]:
        """Bot 4.24.0 : points où le solde est au plus `seuil` (comptes vidés)."""
        return self._all("SELECT ts, balance FROM balances WHERE iid=? AND ts>=? AND ts<=? AND balance<=? ORDER BY ts",
                         (iid, since, until, seuil))

    def balance_next_above(self, iid: str, ts: int, seuil: float) -> sqlite3.Row | None:
        """Premier point APRÈS ts dont le solde dépasse `seuil` (fin d'un épisode « compte vidé »)."""
        r = self._all("SELECT ts, balance FROM balances WHERE iid=? AND ts>? AND balance>? ORDER BY ts LIMIT 1",
                      (iid, ts, seuil))
        return r[0] if r else None

    def first_balance_between(self, since: int, until: int) -> int | None:
        """Premier point de solde (tous comptes) dans la période : début réel de l'activité."""
        r = self._all("SELECT MIN(ts) AS t FROM balances WHERE ts>=? AND ts<=?", (since, until))
        return int(r[0]["t"]) if r and r[0]["t"] is not None else None

    def first_balance_ts(self) -> int | None:
        """Plus ancien point de solde conservé (tous comptes)."""
        r = self._all("SELECT MIN(ts) AS t FROM balances")
        return int(r[0]["t"]) if r and r[0]["t"] is not None else None

    def balance_before(self, iid: str, ts: int) -> float | None:
        """Dernier solde enregistré AVANT ts (None si aucun)."""
        r = self._all("SELECT balance FROM balances WHERE iid=? AND ts<? ORDER BY ts DESC LIMIT 1", (iid, ts))
        return r[0]["balance"] if r else None

    def balances_last(self, iid: str, since: int, ts: int) -> sqlite3.Row | None:
        """Bot 4.28.1 : dernier point de solde dans [since, ts[ (None si aucun)."""
        r = self._all("SELECT ts, balance FROM balances WHERE iid=? AND ts>=? AND ts<? ORDER BY ts DESC LIMIT 1",
                      (iid, since, ts))
        return r[0] if r else None

    def add_event(self, iid: str, ts: int, typ: str, prio: int, text: str) -> None:
        self._exec("INSERT INTO events VALUES(?,?,?,?,?)", (iid, ts, typ, prio, text))

    def events_between(self, since: int, until: int, types: tuple[str, ...]) -> list[sqlite3.Row]:
        """Événements de certains types sur une période (rapport PDF : pas de lecture de tout le journal)."""
        return self._all("SELECT * FROM events WHERE ts>=? AND ts<=? AND type IN (%s) ORDER BY ts" % ",".join("?" * len(types)),
                         (since, until, *types))

    def events_since(self, since: int, iid: str | None = None) -> list[sqlite3.Row]:
        if iid:
            return self._all("SELECT * FROM events WHERE ts>=? AND iid=? ORDER BY ts", (since, iid))
        return self._all("SELECT * FROM events WHERE ts>=? ORDER BY ts", (since,))

    # ---- labo des filtres (EA 7.1.0) : REEL (objectif réel) / SERIE (objectif virtuel)
    def add_labo(self, iid: str, ts: int, kind: str, sc: str, data: str) -> None:
        self._exec("INSERT INTO labo VALUES(?,?,?,?,?)", (iid, ts, kind, sc, data))

    def labo_since(self, since: int, iid: str | None = None) -> list[sqlite3.Row]:
        if iid:
            return self._all("SELECT * FROM labo WHERE ts>=? AND iid=? ORDER BY ts", (since, iid))
        return self._all("SELECT * FROM labo WHERE ts>=? ORDER BY ts", (since,))

    # ---- backtests (EA 7.2.0)
    def bt_create(self, kind: str, d_from: int, d_to: int, model: str, source: str) -> int:
        with self._lock:
            cur = self._cx.execute("INSERT INTO backtests(created, kind, d_from, d_to, model, source, status, result, ended, error) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?)", (int(time.time()), kind, d_from, d_to, model, source, "en_cours", "", 0, ""))
            self._cx.commit()
            return int(cur.lastrowid)

    def bt_update(self, rid: int, status: str, result: str = "", error: str = "") -> None:
        self._exec("UPDATE backtests SET status=?, result=?, error=?, ended=? WHERE id=?", (status, result, error, int(time.time()), rid))

    def bt_get(self, rid: int) -> sqlite3.Row | None:
        r = self._all("SELECT * FROM backtests WHERE id=?", (rid,))
        return r[0] if r else None

    def bt_list(self, limit: int = 8) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM backtests ORDER BY id DESC LIMIT ?", (limit,))

    # ---- optimiseur
    def opt_add(self, grp: str, status: str, summary: str, applied: str, bt: int) -> int:
        with self._lock:
            cur = self._cx.execute("INSERT INTO opt_runs(ts, grp, status, summary, applied, bt, reverted) VALUES(?,?,?,?,?,?,0)",
                                   (int(time.time()), grp, status, summary, applied, bt))
            self._cx.commit()
            return int(cur.lastrowid)

    def opt_list(self, limit: int = 10) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM opt_runs ORDER BY id DESC LIMIT ?", (limit,))

    def opt_history(self) -> list[sqlite3.Row]:
        """Toutes les nuits, de la plus ancienne à la plus récente (reset : valeurs d'avant la 1re optimisation)."""
        return self._all("SELECT * FROM opt_runs ORDER BY id ASC")

    def opt_get(self, rid: int) -> sqlite3.Row | None:
        r = self._all("SELECT * FROM opt_runs WHERE id=?", (rid,))
        return r[0] if r else None

    def opt_mark_reverted(self, rid: int) -> None:
        self._exec("UPDATE opt_runs SET reverted=1 WHERE id=?", (rid,))

    def bt_interrupted(self) -> int:
        """Démarrage du bot : un backtest « en cours » ne l'est plus (suivi perdu)."""
        rows = self._all("SELECT id FROM backtests WHERE status='en_cours'")
        for r in rows:
            self.bt_update(int(r["id"]), "interrompu", "", "Bot redémarré pendant le test.")
        return len(rows)

    def add_closure500(self, iid: str, kind: str, final_balance: float, delta: float, ts: int | None = None) -> None:
        self._exec("INSERT INTO closures500 VALUES(?,?,?,?,?)", (iid, ts or int(time.time()), kind, final_balance, delta))

    def closures_since(self, since: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM closures500 WHERE ts>=? ORDER BY ts", (since,))

    def add_withdrawal(self, iid: str, amount: float, before: float, after: float, ts: int | None = None) -> None:
        self._exec("INSERT INTO withdrawals VALUES(?,?,?,?,?)", (iid, ts or int(time.time()), amount, before, after))

    def withdrawals_since(self, since: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM withdrawals WHERE ts>=? ORDER BY ts", (since,))

    def total_withdrawn(self, iid: str | None = None) -> float:
        if iid:
            r = self._all("SELECT COALESCE(SUM(amount),0) s FROM withdrawals WHERE iid=?", (iid,))
        else:
            r = self._all("SELECT COALESCE(SUM(amount),0) s FROM withdrawals")
        return float(r[0]["s"])

    def add_cycle(self, iid: str, cycle: int, started: int, ended: int, final_balance: float, withdrawn: float) -> None:
        self._exec("INSERT INTO cycles VALUES(?,?,?,?,?,?)", (iid, cycle, started, ended, final_balance, withdrawn))

    def cycles_since(self, since: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM cycles WHERE ended_ts>=? ORDER BY ended_ts", (since,))

    def add_incident(self, iid: str, kind: str, text: str) -> None:
        self._exec("INSERT INTO incidents VALUES(?,?,?,?)", (iid, int(time.time()), kind, text))

    def incidents_since(self, since: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM incidents WHERE ts>=? ORDER BY ts", (since,))

    # ---- journal des actions demandées depuis Telegram (30 jours conservés)
    def add_action(self, iid: str, text: str, ok: bool, result: str = "") -> None:
        now = int(time.time())
        self._exec("INSERT INTO actions VALUES(?,?,?,?,?)", (now, iid, 1 if ok else 0, text[:120], result[:200]))
        self._exec("DELETE FROM actions WHERE ts<?", (now - 30 * 86400,))

    def actions_recent(self, limit: int = 100) -> list[sqlite3.Row]:
        """Les plus récentes d'abord."""
        return self._all("SELECT * FROM actions ORDER BY ts DESC, rowid DESC LIMIT ?", (limit,))

    # ---- déploiements
    def start_deployment(self, from_v: str, to_v: str, targets: list[str]) -> int:
        cur = self._exec("INSERT INTO deployments(started_ts,from_version,to_version,status,targets,report,pending) "
                         "VALUES(?,?,?,?,?,?,?)", (int(time.time()), from_v, to_v, "EN_COURS", ",".join(targets), "", ",".join(targets)))
        return int(cur.lastrowid or 0)

    def update_deployment(self, dep_id: int, **fields: Any) -> None:
        if not fields:
            return
        keys = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE deployments SET {keys} WHERE id=?", (*fields.values(), dep_id))

    def open_deployment(self) -> sqlite3.Row | None:
        r = self._all("SELECT * FROM deployments WHERE status='EN_COURS' ORDER BY id DESC LIMIT 1")
        return r[0] if r else None

    def deployments(self, limit: int = 10) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM deployments ORDER BY id DESC LIMIT ?", (limit,))

    # ---- export CSV
    def export_csv(self, table: str, since: int = 0) -> str:
        """Export CSV d'une table d'historique (liste blanche, jamais un nom reçu tel quel)."""
        allowed = {"balances": "ts", "events": "ts", "closures500": "ts", "withdrawals": "ts", "cycles": "ended_ts"}
        if table not in allowed:
            raise ValueError("table inconnue")
        rows = self._all(f"SELECT * FROM {table} WHERE {allowed[table]}>=? ORDER BY {allowed[table]}", (since,))
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        if rows:
            w.writerow(rows[0].keys())
            for r in rows:
                w.writerow(list(r))
        return buf.getvalue()

    def prune(self, keep_days: int = KEEP_DAYS, full_days: int = FULL_DAYS, step: int = COMPACT_STEP_S,
              now: float | None = None) -> None:
        """Historique des soldes (1 point/min/instance) : détaillé pendant `full_days` jours (courbes 48 h → 90 j),
        puis réduit à 1 point par `step` s (dernier de chaque tranche) jusqu'à `keep_days` jours (rapport PDF),
        supprimé au-delà. La réduction ne repasse que sur la tranche de temps devenue « ancienne » depuis la
        dernière fois (repère en méta) : quelques secondes au plus, même avec beaucoup de comptes."""
        now = int(now if now is not None else time.time())
        self._exec("DELETE FROM balances WHERE ts<?", (now - keep_days * 86400,))
        self._exec("DELETE FROM labo WHERE ts<?", (now - FULL_DAYS * 86400,))      # mesures du labo : 120 j suffisent
        cutoff = (now - full_days * 86400) // step * step                 # tranche entière, jamais coupée en deux
        try:
            done = int(self.meta_get("balances_compact_upto") or 0)
        except ValueError:
            done = 0
        lo = max(0, done - step)
        if cutoff <= lo:
            return
        for r in self._all("SELECT DISTINCT iid FROM balances"):
            self._exec("DELETE FROM balances WHERE iid=? AND ts>=? AND ts<? AND rowid NOT IN ("
                       "SELECT MAX(rowid) FROM balances WHERE iid=? AND ts>=? AND ts<? GROUP BY ts / ?)",
                       (r["iid"], lo, cutoff, r["iid"], lo, cutoff, step))
        self.meta_set("balances_compact_upto", str(cutoff))
