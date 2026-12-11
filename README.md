# Glassbox: show your work

**Theme 7 · Best auditability.** A seven-agent personal-loan pre-screen (intake → identity/KYC → credit bureau → affordability → policy → decision → notice) makes 12 decisions. Anyone can answer "why did the agent do that?" from the trace in under two minutes.

**Key tools:** **OpenTelemetry** (exports every decision as standard traces for Jaeger, Grafana or Datadog).

**Live demo:** [rokit12.github.io/glassbox/](https://rokit12.github.io/glassbox/). It's a recorded run on hosted Meko with Claude: click the numbered steps to replay what the agents did, and open any item to see its Meko decision trace. To run it live, follow [Setup](#setup).

## Contents

1. [Overview](#overview)
2. [Architecture](#architecture)
3. [Retrieval quality and Meko self-learning](#retrieval-quality-and-meko-self-learning)
4. [Live with Claude on hosted Meko](#live-with-claude-on-hosted-meko)
5. [Demo video](#demo-video)
6. [Run](#run)
7. [Setup](#setup)
8. [OpenTelemetry export](#opentelemetry-export)
9. [How it's built](#how-its-built)
10. [Models](#models)
11. [What running on hosted Meko taught us](#what-running-on-hosted-meko-taught-us)
12. [Meko plan limits](#meko-plan-limits)
13. [Notes](#notes)

## Overview

![Glassbox](docs/screenshots/glassbox.png)

| Brief | Implementation |
|---|---|
| Trace end to end | every agent turn, tool call (KYC API, bureau API), retrieval (lending policy KB), memory write and checkpoint is in one Meko conversation per application |
| Make it readable | **Explain this decision**: one sentence, the policy rules quoted from the KB, each fact with the agent and tool it came from, then the step-by-step trace |
| Span several agents | the identity agent's flag reaches the decision agent through shared memory; the trace keeps who did what |
| Replay and resume | Meko's "Trace and resume" pattern. After every stage the orchestrator updates a checkpoint memory in Meko: `CHECKPOINT [A-107] status=failed completed=intake,identity next=credit_bureau trace=<conversation id>`. A-107's bureau call times out. **Resume** does what Meko's guide says ("retrieve your last checkpoint from Meko and resume from there"): it finds stopped workflows from their checkpoint memories, reads the finished stages' outputs from the trace conversation, and continues at the failed stage. It uses nothing from the app's own database; a test deletes that database and the local trace mirror first. **Replay** re-runs the decision on the checkpointed inputs |
| Meko's own trace view | every decision is one Meko conversation, so it appears in the Meko portal under Observe (Langfuse). With `MEKO_OBSERVE_URL` and `MEKO_LANGFUSE_PROJECT` set, each decision gets an **Open in Meko Observe** button and the explanation links to it (`?project=…&session=<conversation id>`). `MEKO_TRACE_MODE=step` writes one message per step so the portal shows a decision-trace card per step (the `reasoning` field); the default writes one message per decision to save Free-tier quota |
| Cost per turn | each agent's turn is a model call with its own role prompt, which writes the rationale in the trace. Tokens are recorded per step and sent to `track_token_usage`. Without a model key the deterministic agent writes the rationale and tokens are estimated from the exact prompt (about 2,900 per decision); the audit report totals them per agent |
| Audit report | built from trace data: outcomes, policy sections applied, per-agent timing, failures and recovery (artifact) |

**Live on hosted Meko, current version** (Standard tier, Nov 28, 2026, [log](docs/live/glassbox-live-2026-11-28.log)): 12 decisions traced, 5 approve / 3 refer / 4 decline, 184 trace steps, A-107 failed at the bureau and resumed from its checkpoint memory, and the audit report built from the traces, all as offline. Tokens per decision were 2,353 live against 2,895 offline. The policy agent's prompt includes the sections it retrieved, and hosted search returns fewer of them.

An earlier version (resume from the app's own record of the trace, no per-turn tokens) was verified on hosted Meko with results identical to offline, and its replays reproduced from the live traces. **Checkpoint-memory resume verified on hosted Meko** (Nov 25, 2026, [log](docs/live/glassbox-resume.log)): A-107 failed at the bureau, the app's database and local trace mirror were deleted, and Resume found the checkpoint memory in Meko (`completed=intake,identity next=credit_bureau`). It recovered both stages from the trace and finished (APPROVE) without re-running them, with per-turn tokens (195–534) on every agent turn. That run caught a real bug, now fixed: hosted Meko stores trace messages asynchronously, so resume now waits until every checkpointed stage is readable instead of redoing it. Observe links are not checked against the portal. The Observe base URL is undocumented; it's configurable and hasn't been checked against the portal.

Outcomes on the 12 applications: 5 approve / 3 refer / 4 decline, each citing LP-1…LP-6; every applicant gets a plain-language notice (LP-7, artifact).

## Architecture

```mermaid
flowchart LR
  APP[Loan application] --> I[Intake] --> ID[Identity] --> CB[Credit bureau] --> AF[Affordability]
  AF --> PO[Policy agent] --> DE[Decision agent] --> NO[Notice agent]
  PO -->|context_search| KB[(glassbox-lending<br/>policy KB)]
  I & ID & CB & AF & PO & DE & NO -->|checkpoint| CK[(Meko memories<br/>checkpoints)]
  CK -->|resume after failure| CB
  I & ID & CB & AF & PO & DE & NO -.->|trace| TR[(Meko conversations)]
  TR --> OT[OpenTelemetry spans<br/>OTLP export]
  TR --> AUD[Audit report]
  SL[Meko self-learning] -.->|weak searches → context notes| KB
```

Solid arrows are what agents read and write in Meko; dotted ones are traces and the self-learning loop.

## Retrieval quality and Meko self-learning

Every repo ships `mekokit/learning.py`, which uses Meko's self-learning tools on the hosted service. It runs in five steps:

1. `selflearning_query_log` lists the agents' searches that Meko rated low or mid.
2. For each one, Claude checks whether any stored memory or knowledge document answers it.
3. If one does, the loop adds a `CONTEXT NOTE` memory that pairs the question with that answer word for word.
4. `selflearning_verify` asks Meko to replay the original search and say whether its score went up.
5. Eight held-out probes (`glassbox/probes.py`) score retrieval before and after, with hit@1, hit@3 and MRR. If those probes get worse, the loop deletes its own notes.

Run on hosted Meko, 2026-12-04 ([json](docs/live/selflearning-cloud-2026-12-04.json)):

| Probes (held out) | hit@1 | hit@3 | MRR |
|---|---:|---:|---:|
| Before · as agents ask today | 38% | 100% | 0.69 |
| Before · as a plain question | 50% | 100% | 0.75 |
| After loop · as agents ask today | 38% | 100% | 0.69 |
| After loop · as a plain question | 50% | 100% | 0.75 |

| Datapack (Meko's replay of real agent searches) | Weak searches | Note added | Score up | Mean score gain | Band up | Reached high |
|---|---:|---:|---:|---:|---:|---:|
| glassbox-lending | 0 | 0 | 0 | – | 0 | 0 |

The app now searches through `context_search`, so Meko's self-learning can see its searches. No weak searches had been logged when this ran. The held-out probes find the right answer within the top 3 every time, but rank it first only 38–50% of the time.

Run it yourself: `MEKO_MODE=cloud python -m mekokit.learning glassbox`. Use `--seed` for the local stand-in.

## Live with Claude on hosted Meko

Nov 29, 2026: hosted Meko (Standard tier) plus `claude-sonnet-5-5`, every model call real (0 fallbacks), [log](docs/live/glassbox-live-claude-2026-11-29.log).

Same decisions (5 approve / 3 refer / 4 decline, 184 steps, A-107 resumed from its Meko checkpoint); replays still reproduce because the decision itself is deterministic. Each of the 7 agent turns per decision is now a real model call writing the rationale in the trace: **6,338 tokens per decision**, recorded per turn.

**Dec 1 rerun with OpenTelemetry** ([log](docs/live/glassbox-live-claude-2026-12-01.log), [spans](docs/live/otel-spans-2026-12-01.jsonl)): 12 decisions exported as 12 OTel traces and 196 spans (A-107's bureau timeout as the one ERROR span); the GenAI token attributes on the spans add up to 76,500 = 12 × 6,375, matching the token count in Meko's traces.

## Demo video
[docs/demo/glassbox.mp4](docs/demo/glassbox.mp4): narrated, captioned walk-through of every step (captions also in [glassbox.srt](docs/demo/glassbox.srt)). It is recorded from the dashboard on the local Meko stand-in, so anyone can regenerate it, and ends on the numbers from the live run on hosted Meko with Claude.
```bash
python scripts/demo_video.py          # add --live to record against hosted Meko and the model
```
Narration is in `docs/demo/narration.json`. The voice is Piper (`pip install piper-tts`, set `PIPER_VOICE` to an .onnx voice), or espeak-ng if Piper is not installed. Needs ffmpeg and playwright's Chromium.

Shot list for a longer hand-recorded version:
Run 12 → A-107 shows FAILED; its checkpoint memory says `next=credit_bureau` → Resume (trace shows "read checkpoint … from Meko; recovered 2 stages") → open A-109 → **Explain this decision** (read it aloud: 60 seconds) → Raw Meko trace → Audit report.

## Run
```bash
uvicorn glassbox.server:app --port 8007     # or: python -m glassbox.headless
```

To record a run as a static demo page (this is how the live demo was made):

```bash
MEKO_MODE=cloud python -m mekokit.snapshot glassbox policy run resume audit --out demo-site
```

## Setup

```bash
pip install -r requirements.txt
python -m pytest -q                              # no keys needed
uvicorn glassbox.server:app --port 8007         # dashboard at http://localhost:8007
python -m glassbox.headless                        # or headless, printing the metrics
```

Open the dashboard, press the numbered steps left to right, then click any item. The timeline shows every agent step (retrievals, memory writes, access denials, tool calls) with timing and tokens. **Replay from Meko trace** re-runs the decision from the trace stored in Meko, and **Raw Meko trace** shows `conversation_get`.

**Connect real Meko.** `cp .env.example .env` and set `MEKO_API_KEY` (from your Meko account → API keys). The app then uses hosted Meko and creates its datapacks on first use. `ANTHROPIC_API_KEY` is optional: with it, agents that write text use Claude and real token usage is recorded. `DATABASE_URL` (YugabyteDB/Postgres, see `docker-compose.yml`) is optional for the app's own tables; SQLite otherwise. On a Free-tier account that can't create more datapacks, map them onto an existing one: `MEKO_DATAPACK_MAP="*=meko_default_datapack"`.

## OpenTelemetry export

Every finished decision is also exported as an **OpenTelemetry trace** ([mekokit/otel.py](mekokit/otel.py)), so the same audit trail can be opened in any OTel backend: Jaeger, Grafana Tempo, Honeycomb, or Langfuse, which Meko's own portal uses. The decision is the root span; each step (agent turn, retrieval, memory write, tool call, checkpoint, failure) is a child span with its recorded timing. Model turns carry the GenAI semantic-convention attributes (`gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`), failures and access denials have ERROR status, and every span carries `meko.conversation_id`, which leads back to the trace in Meko.

Set `OTEL_EXPORTER_OTLP_ENDPOINT` (OTLP/HTTP) to send them to a backend. Without it, spans go to `<data dir>/otel_spans.jsonl`. Verified: a run produces 12 traces and 196 spans with A-107's bureau timeout as an ERROR span, and all 196 arrived as OTLP protobuf at a local receiver standing in for a backend. `GLASSBOX_OTEL=0` turns the export off.

## How it's built

```
glassbox/        the agents, data, app, dashboard server, headless runner, tests
mekokit/       the Meko layer: MCP client, typed Meko client, local stand-in with Meko's tool surface (tests and keyless
               runs), per-agent datapack scopes and roles, decision traces (one Meko conversation per decision),
               knowledge seeding, plain-English explanations, Postgres in the datapack (AMP), token accounting, dashboard
tests/         tests for mekokit
scripts/       screenshots.py: runs the dashboard and captures docs/screenshots/glassbox.png
```

Offline runs use `mekokit`'s local stand-in, which implements Meko's tool names and the response shapes verified on hosted Meko. Live runs use the same code against `https://mcp.mekodata.ai/mcp` (logs in [docs/live](docs/live)).

## Models

With `ANTHROPIC_API_KEY` set, agents call Claude (`claude-sonnet-5-5` by default; set `LLM_MODEL` to change it). Here the model writes each agent's rationale in the trace (one model turn per stage, with tokens recorded) and the applicant's notice. What stays deterministic, so results are auditable and replayable: the lending decision itself, which applies the policy's thresholds and codes, so replays reproduce exactly.

Without a key, each model call is replaced by deterministic text built from the same retrieved context, and tokens are estimated from the exact prompt. Every run with a key ends with a line like `llm: claude-sonnet-5-5 · 96 model calls · 0 fallbacks`. Any call that failed is counted as a fallback and its error is shown, never hidden. Extended thinking is off for these short, structured turns (`LLM_THINKING=1` turns it on).

## What running on hosted Meko taught us

All of these are handled in `mekokit` and pinned by tests against the local stand-in:

1. **Stored turns become memories.** Meko auto-extracts memories from conversation turns, and memory search spans every agent in a datapack. Traces therefore live in a separate `glassbox-traces` datapack, and evidence only counts if it carries our metadata `kind`, or comes from one of our agents and *starts with* our header (extracted text can quote headers).
2. **`context_search`'s knowledge bucket came back empty for promoted knowledge**, while `knowledgebase_search` found it; the client falls back automatically and labels it. Hosted KB search also trims results relative to the best match, so agents query per concern.
3. **Document upload never indexed** (S3 upload accepted, document stayed `awaiting_upload`), while `memory_promote` makes content searchable immediately, so knowledge is seeded via promote.
4. **Response shapes differ by tool**: `memory_add` takes metadata as a JSON string; `memory_get_all` returns `memories` / `promoted_memories` with `data` and no metadata; tool results can be JSON text inside `structuredContent`; `conversation_get` returns JSON already parsed.
5. **Eventual consistency**: new conversations can 404 for seconds; new memories take seconds to become searchable. Writes retry with backoff; agents keep a write-through view of their own recent writes.
6. **`memory_delete_all` removes ~1 row per call**, so reset deletes by id in parallel.
7. **`conversation_add_message` is accepted asynchronously**: a trace read right after writing can miss the last messages (an audit read 7 s after billing found 0 of 5 denials; re-read later, 5 of 5). `from_meko` now waits until Meko holds every step that was written.
8. **Resume has to wait for the trace too.** Resuming a failed workflow from a fresh process right after the failure read the trace before Meko had stored the failure message, so finished stages looked missing and were redone. Resume now waits until every stage its checkpoint memory lists is readable (Glassbox).
9. **Each API key is rate-limited.** Eight apps running at once got `PAT_RATE_LIMITED` ("retry after 60s"). The client now waits the time Meko asks for and retries.
10. **`context_search` only searches the current conversation.** Its conversation bucket came back empty for earlier sessions that were stored in the same datapack. Recalling past conversations now lists the datapack's conversations and reads them (`recall_conversations`). Meko does extract memories from those turns automatically, and memory search finds them.
11. **Long write runs meet gateway errors.** Writing about 3,600 customer-memory updates hit a `502 Bad Gateway` once and a dropped connection once. The client now retries those for calls that are safe to repeat (searches, reads, updates), but not for adds, where a retry could create a duplicate.

## Meko plan limits

The live runs of Nov 28, 2026 used the **Standard** tier (50 datapacks, 10,000 conversations, 30,000 memory adds; mekodata.ai/pricing). The notes below are from the Free tier, where development started.


Free accounts can create 10 datapacks **over the account's lifetime** (deleting datapacks does not free slots: measured) and get 1,000 lifetime calls each for `conversation_add_message`, `context_search`, `memory_search` and `knowledgebase_search` (Meko docs). Traces are therefore written as **one Meko message per decision** containing every step (set `MEKO_TRACE_MODE=step` for one message per step). One full live pass of all eight apps needs about 18 datapacks and ~460 trace messages, ~345 `context_search`, ~250 `memory_search` calls. Before recording all eight live, upgrade to Standard or ask Yugabyte (Discord) for hackathon credits; or use `MEKO_DATAPACK_MAP="*=<existing datapack>"` to run apps inside one existing datapack (at the cost of server-side separation and some retrieval quality).

## Notes

- All data is synthetic. Any ground-truth labels are used only for scoring; agents never see them.
- Without an LLM key, agents are deterministic: they build the real prompts, retrieve from Meko and follow its context, but generation is rule- or template-based, and tokens are estimated from the exact prompts. The effect of shared context is measured the same way with or without a model.
