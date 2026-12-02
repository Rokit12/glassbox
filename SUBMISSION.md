# Glassbox · ContextCon submission

**Theme:** Theme 7 · Best auditability
**One line:** Anyone can answer 'why did the agent do that?' in two minutes.
**Repository:** https://github.com/<your-account>/glassbox
**Demo video:** [docs/demo/glassbox.mp4](docs/demo/glassbox.mp4)

## Problem
Multi-agent decisions are hard to explain after the fact, and failed workflows restart from scratch.

## Solution
Seven agents pre-screen loan applications. Every step records which agent acted, what context it retrieved and why. A workflow that fails mid-way resumes from its Meko checkpoint. Each decision is exported as OpenTelemetry spans with GenAI attributes, and the audit report is built from trace data.

## How it uses Meko
knowledge base for lending policy, checkpoint memories, conversations as traces, artifacts.

## Third-party tools
OpenTelemetry SDK + OTLP/HTTP exporter, Claude for per-stage rationales; Anthropic Claude (`claude-sonnet-5-5`), FastAPI dashboard, Playwright, Piper TTS + ffmpeg (demo video).

## Results
- Live with Claude: 12/12 decisions traced, 196 OTel spans, A-107 resumed from its checkpoint
- Span token attributes add up to Meko's trace totals (76,500 = 12 × 6,375)
- Replays reproduce every decision

Logs for every live run are in `docs/live/`. The dashboard and tests also run fully offline on a local Meko stand-in.

## Run it
```bash
pip install -r requirements.txt && cp .env.example .env   # add MEKO_API_KEY, ANTHROPIC_API_KEY
uvicorn glassbox.server:app --port 8000                      # or: python -m glassbox.headless
```

## Known limits
Synthetic applications.
