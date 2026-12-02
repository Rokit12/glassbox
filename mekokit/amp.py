"""Postgres inside the datapack: Meko's AMP databases and zero-copy branches.

A datapack can hold Postgres clusters next to its memory and knowledge. Each
cluster has a "main" branch, and `amp_branch_create` forks it copy-on-write,
so an agent can try changes on an isolated copy and throw it away.

    db = AmpDB(meko, "ledgerline-household", "household-ledger", conv_id)
    main = db.open()                    # mekokit.db.DB on the main branch
    with db.fork("whatif-job-loss") as b:
        b.db.execute("DELETE FROM tx WHERE ...")   # main is untouched

Cloud (hosted Meko) is opt-in because it reserves vCPU (free tier: 0.5 in total):
    MEKO_AMP=1                       create/use the cluster
    MEKO_AMP_CPU=250m                per endpoint, so main + one fork fit the free tier
    MEKO_AMP_CIDRS=203.0.113.4/32    this machine's public IP; the endpoint is public only to it
The cloud_admin password is returned once; it is kept in <data dir>/amp-<cluster>.json.
The stand-in implements the same tools with one SQLite file per branch.

Control plane verified against hosted Meko (Standard tier, 2026-12-01): cluster
create with a 250m writer 24 s, fork 2 s, fork endpoint 16 s, endpoint + branch
delete 8 s (docs/live/amp-probe.log). Response shapes used here: cluster {id,
default_branch: {branch_id}}, branch {branch_id}, compute {id, address
"host:port", login_user}. The SQL connection itself is untested from our build
machine, whose network cannot open database connections; scripts/amp_live.sh
runs it from yours.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .db import DB
from .meko import Meko, MekoError


def enabled(meko: Meko) -> bool:
    return meko.mode == "local" or os.getenv("MEKO_AMP", "") == "1"


@dataclass
class Branch:
    id: str
    name: str
    compute_id: str
    dsn: str
    db: DB


class AmpDB:
    def __init__(self, meko: Meko, datapack: str, name: str, conv: str, schema: str = ""):
        self.meko, self.dp_name, self.name, self.conv, self.schema = meko, datapack, name, conv, schema
        self.cpu = os.getenv("MEKO_AMP_CPU", "250m")
        self.cluster_id: str | None = None
        self.main_id: str | None = None
        self._main: DB | None = None
        self.secrets = Path(meko.s.data_dir) / f"amp-{name}.json"

    # -- calls -------------------------------------------------------------------
    def _call(self, tool: str, **args):
        return self.meko.call(tool, conversation_id=self.conv, datapack_id=self.meko.dp(self.dp_name), **args)

    def _endpoint_args(self) -> dict:
        cidrs = [c.strip() for c in os.getenv("MEKO_AMP_CIDRS", "").split(",") if c.strip()]
        args = {"cpu": self.cpu}
        if self.meko.mode == "cloud" and cidrs:
            args.update(connectivity_mode="ingress_external", allowed_cidrs=cidrs)
        return args

    def _password(self) -> str:
        if self.meko.mode == "local":
            return ""
        try:
            return json.loads(self.secrets.read_text())["cloud_admin_password"]
        except (OSError, KeyError, json.JSONDecodeError):
            raise MekoError("amp", f"no saved cloud_admin password for {self.name} ({self.secrets})")

    @staticmethod
    def _bid(b: dict) -> str:
        return b.get("branch_id") or b.get("id") or ""

    def _main_branch(self, cluster: dict) -> str:
        d = cluster.get("default_branch") or {}
        return (cluster.get("default_branch_id") or (d.get("branch_id") or d.get("id") if isinstance(d, dict) else "") or
                next(self._bid(b) for b in self._rows(self._call("amp_branch_list", cluster_id=self.cluster_id))
                     if b.get("name") == "main" or b.get("is_default")))

    def _dsn(self, comp: dict) -> str:
        addr = (comp.get("external_address") or comp.get("public_address") or comp.get("ingress_address") or
                comp.get("address") or comp.get("connection_string") or comp.get("host") or "")
        if addr.startswith(("sqlite:///", "postgres://", "postgresql://")):
            return addr
        host, _, port = str(addr).partition(":")
        port = port or str(comp.get("port") or 5432)
        user = os.getenv("MEKO_AMP_USER") or comp.get("login_user") or "cloud_admin"
        return f"postgresql://{user}:{self._password()}@{host}:{port}/postgres?sslmode=require"

    @staticmethod
    def _db(dsn: str, schema: str) -> DB:
        if dsn.startswith("sqlite:///"):
            return DB("", dsn[len("sqlite:///"):], schema)
        return DB(dsn, "", schema)

    @staticmethod
    def _rows(res) -> list[dict]:
        if isinstance(res, dict):
            for k in ("clusters", "branches", "computes", "items", "results"):
                if isinstance(res.get(k), list):
                    return res[k]
            return []
        return res or []

    # -- main branch -----------------------------------------------------------------
    def open(self) -> DB:
        if self._main:
            return self._main
        found = next((c for c in self._rows(self._call("amp_cluster_list")) if c.get("name") == self.name), None)
        if found:
            self.cluster_id = found.get("id") or found.get("cluster_id")
            self.main_id = self._main_branch(found)
            comps = self._rows(self._call("amp_compute_list", cluster_id=self.cluster_id, branch_id=self.main_id))
            comp = comps[0] if comps else self._call("amp_compute_create", cluster_id=self.cluster_id, branch_id=self.main_id,
                                                     **self._endpoint_args())
        else:
            res = self._call("amp_cluster_create", name=self.name, with_writer=True, **self._endpoint_args())
            self.cluster_id = res.get("id") or res.get("cluster_id")
            self.main_id = self._main_branch(res)
            if res.get("cloud_admin_password") and self.meko.mode == "cloud":
                self.secrets.parent.mkdir(parents=True, exist_ok=True)
                self.secrets.write_text(json.dumps({"cluster_id": self.cluster_id, "cloud_admin_password": res["cloud_admin_password"]}))
                os.chmod(self.secrets, 0o600)
            comp = res.get("compute") or self._rows(self._call("amp_compute_list", cluster_id=self.cluster_id, branch_id=self.main_id))[0]
        self._main = self._db(self._dsn(comp), self.schema)
        return self._main

    # -- forks -----------------------------------------------------------------------
    @contextmanager
    def fork(self, name: str) -> Iterator[Branch]:
        """A zero-copy branch of main with its own endpoint; deleted afterwards."""
        self.open()
        b = self._call("amp_branch_create", cluster_id=self.cluster_id, name=name, parent_branch_id=self.main_id)
        bid = self._bid(b)
        comp = None
        try:
            comp = self._call("amp_compute_create", cluster_id=self.cluster_id, branch_id=bid, **{k: v for k, v in self._endpoint_args().items()})
            dsn = self._dsn(comp)
            db = self._db(dsn, "")
            yield Branch(bid, name, comp.get("id", ""), dsn, db)
            db.conn.close()
        finally:
            if comp and comp.get("id"):
                self.meko.retry(lambda: self._call("amp_compute_delete", cluster_id=self.cluster_id, branch_id=bid, compute_id=comp["id"]))
            self.meko.retry(lambda: self._call("amp_branch_delete", cluster_id=self.cluster_id, branch_id=bid))
