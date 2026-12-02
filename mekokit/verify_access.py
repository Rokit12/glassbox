"""Check that Meko itself (not just the app) enforces each agent's datapack access.

    python -m mekokit.verify_access glassbox

For every agent and every datapack the app uses, this bypasses the app's own
check and calls Meko directly as that agent. It passes when Meko allows exactly
the datapacks in the agent's roles and refuses the rest.
"""
from __future__ import annotations

import importlib
import sys

from .access import verify


def main(app_name: str) -> int:
    app = importlib.import_module(f"{app_name}.app").build()
    rows = verify(app.scopes)
    w = max(len(r["agent"]) for r in rows)
    for r in rows:
        print(f"{r['agent']:<{w}}  {r['datapack']:<22} role {r['role']:<12} Meko: {r['meko_says']:<8} "
              f"{'ok' if r['ok'] else 'NOT ENFORCED'}  ({r['enforced_by']})")
    bad = [r for r in rows if not r["ok"]]
    print(f"\n{len(rows) - len(bad)}/{len(rows)} checks enforced by {rows[0]['enforced_by']}" if not bad else
          f"\n{len(bad)} check(s) not enforced by Meko: give those agents their own key (see docs/ACCESS.md)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "glassbox"))
