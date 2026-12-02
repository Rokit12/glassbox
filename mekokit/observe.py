"""Links from a decision to Meko's own trace view (portal → Observe, backed by Langfuse).

Meko documents the deep-link form `?project=<langfuse_project_id>&session=<conversation_id>`;
every decision here is one Meko conversation, so its id is the session. The portal's base
path isn't documented, so set it from your portal's address bar:

    MEKO_OBSERVE_URL=https://<your Meko portal>/observe
    MEKO_LANGFUSE_PROJECT=<project id shown in that URL>
"""
from __future__ import annotations

import os
from urllib.parse import urlencode


def observe_url(conversation_id: str) -> str | None:
    base, project = os.getenv("MEKO_OBSERVE_URL"), os.getenv("MEKO_LANGFUSE_PROJECT")
    if not (base and project and conversation_id):
        return None
    return f"{base.rstrip('?')}?{urlencode({'project': project, 'session': conversation_id})}"
