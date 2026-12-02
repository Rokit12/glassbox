"""Per-agent access scopes over datapacks.

Each agent gets a Scope listing the datapacks it may read and write. Every
call is checked before it reaches Meko, and every attempt (allowed or
denied) lands in the case trace, which is the audit trail.

Two layers of enforcement:
  1. app: every call is checked against the Scope before it is sent.
  2. Meko: after `provision()`, each agent calls Meko as its own user
     (its own API key, invited to each datapack as Viewer or Contributor),
     so Meko refuses anything outside that agent's roles even if the app
     check is bypassed. Offline, the local stand-in enforces the same roles.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import os

from .meko import Meko, MekoError

if TYPE_CHECKING:
    from .trace import Case


class AccessDenied(PermissionError):
    pass


@dataclass
class Scope:
    meko: Meko
    agent_id: str
    read: set[str]
    write: set[str] = field(default_factory=set)
    denials: list[dict] = field(default_factory=list)
    principal: Meko | None = None   # this agent's own Meko identity, if provisioned
    enforced_by: str = "app"

    @property
    def client(self) -> Meko:
        return self.principal or self.meko

    def _check(self, dp: str, mode: str, case: "Case | None", what: str) -> None:
        allowed = dp in (self.read if mode == "read" else self.write)
        if not allowed:
            rec = {"agent": self.agent_id, "datapack": dp, "mode": mode, "what": what}
            self.denials.append(rec)
            if case is not None:
                case.step(self.agent_id.split(":")[-1], f"ACCESS DENIED · {mode} {dp}",
                          {"requested": what, "datapack": dp}, {"allowed": sorted(self.read if mode == 'read' else self.write)},
                          f"{self.agent_id} is not allowed to {mode} datapack '{dp}' (enforced by {self.enforced_by})",
                          kind="denied")
            raise AccessDenied(f"{self.agent_id} may not {mode} '{dp}'")

    # -- reads -------------------------------------------------------------------
    def context_search(self, query: str, dp: str, case: "Case", limit: int = 10, **kw: Any) -> dict:
        self._check(dp, "read", case, f"context_search: {query[:80]}")
        return self.client.context_search(query, case.id, self.agent_id, dp, limit, **kw)

    def recall_conversations(self, query: str, dp: str, case: "Case", **kw: Any) -> list[dict]:
        self._check(dp, "read", case, f"recall conversations: {query[:80]}")
        return self.client.recall_conversations(query, case.id, self.agent_id, dp, **kw)

    def memory_search(self, query: str, dp: str, case: "Case", limit: int = 10) -> list[dict]:
        self._check(dp, "read", case, f"memory_search: {query[:80]}")
        return self.client.memory_search(query, case.id, self.agent_id, dp, limit)

    def knowledge_search(self, query: str, dp: str, case: "Case", limit: int = 5) -> list[dict]:
        self._check(dp, "read", case, f"knowledgebase_search: {query[:80]}")
        return self.client.knowledge_search(query, case.id, self.agent_id, dp, limit)

    def memory_get_all(self, dp: str, case: "Case | None" = None) -> list[dict]:
        self._check(dp, "read", case, "memory_get_all")
        return self.client.memory_get_all(dp, conv=case.id if case else None)

    # -- writes ------------------------------------------------------------------
    def remember(self, text: str, dp: str, case: "Case", metadata: dict | None = None) -> str:
        self._check(dp, "write", case, f"memory_add: {text[:80]}")
        return self.client.memory_add(text, case.id, self.agent_id, dp, metadata)

    def update(self, memory_id: str, text: str, dp: str, case: "Case") -> None:
        self._check(dp, "write", case, f"memory_update {memory_id}")
        self.client.memory_update(memory_id, text, case.id, self.agent_id, dp)


def role_for(scope: Scope, dp: str) -> str | None:
    if dp in scope.write:
        return "contributor"
    if dp in scope.read:
        return "viewer"
    return None


def provision(meko: Meko, scopes: dict[str, Scope]) -> list[dict]:
    """Give each agent its own Meko identity with only the roles its scope needs.

    Local: grants roles on the stand-in and routes the agent through it.
    Cloud: uses MEKO_API_KEY_<AGENT> if set (a Meko user invited with these roles);
    otherwise the agent stays on the shared key and only the app layer enforces.
    Set MEKO_ENFORCE=app to skip this."""
    plan = []
    if os.getenv("MEKO_ENFORCE", "meko") == "app":
        return plan
    dps = sorted({d for sc in scopes.values() for d in sc.read | sc.write})
    for sc in scopes.values():
        p = meko.for_principal(sc.agent_id)
        if p is None:
            sc.enforced_by = "app (shared key; set MEKO_API_KEY_" + sc.agent_id.upper().replace(":", "_").replace("-", "_") + ")"
        else:
            if meko.mode == "local":
                for d in dps:
                    if (r := role_for(sc, d)):
                        meko.local.grant(sc.agent_id, meko.dp(d), r)
            sc.principal = p
            sc.enforced_by = "Meko roles" if meko.mode == "cloud" else "Meko stand-in roles"
        plan += [{"agent": sc.agent_id, "datapack": d, "role": role_for(sc, d) or "no access", "enforced_by": sc.enforced_by}
                 for d in dps]
    return plan


def verify(scopes: dict[str, Scope]) -> list[dict]:
    """Bypass the app check and ask Meko directly, as each agent, to read every datapack.
    Meko-side separation holds when exactly the datapacks in the agent's roles succeed."""
    out = []
    dps = sorted({d for sc in scopes.values() for d in sc.read | sc.write})
    for sc in scopes.values():
        for d in dps:
            try:
                sc.client.memory_search("access check", sc.meko.read_id(), sc.agent_id, d, 1)
                got = "allowed"
            except MekoError as e:
                got = "denied" if "PERMISSION" in str(e).upper() or "FORBIDDEN" in str(e).upper() or "ACCESS" in str(e).upper() else f"error: {e}"
            want = "allowed" if role_for(sc, d) else "denied"
            out.append({"agent": sc.agent_id, "datapack": d, "role": role_for(sc, d) or "none", "meko_says": got,
                        "ok": got == want, "enforced_by": sc.enforced_by})
    return out
