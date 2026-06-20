# AIPA · AI Parliamentary Assistant

> **The European Parliament, no secrets.**

**Want to know what the politicians you voted for are actually working on?**
AIPA turns the European Parliament's *official* Open Data into a fast,
self-hosted API any LLM (or human) can query — and **every answer comes with a
citation back to the source**.

- How did *your* MEP vote on the AI Act? Did they follow their group or break ranks?
- Which MEPs are most active on Ukraine, defence, biofuels, digital regulation?
- Who is rapporteur on a dossier — and who actually spoke in the debate?
- What is the full timeline of a legislative file?

No tracking. No cloud. No scraping. **One official source, sovereign and local.**

---

## License & data

Code: MIT -> this has been thought of and created with the intent of making politics in the age of AI  more accountable. So please, share, reuse and suggest any moficiations. Alway happy to learn and make things better.

Data: European Parliament Open Data, © European Union — see
`data.europarl.europa.eu` terms. 
This project is independent and not affiliated with the European Parliament.

Built by **FrankHattings**.


## What it is

A standalone **FastAPI + SQLite** service over the official EU Parliament Open
Data API (`data.europarl.europa.eu`). It ingests and links, by stable IDs:

```
MEP ── votes (per-MEP roll-call) ── behaviour / group loyalty
   ├── speeches (verbatim text)
   ├── procedure roles (rapporteur / shadow)
   └── legislative procedures ── events (timeline) ── documents
                                └── linked votes & speeches per dossier
```

Search and analysis are two views over one rebuildable SQLite store. It is
**LLM-tool-ready**: OpenAPI at `/openapi.json`, interactive docs at `/docs` —
drop it next to OpenWebUI, a Claude tool, or any agent runtime and call it over HTTP.

## Why it's trustworthy

- **Official source only** — `data.europarl.europa.eu`. No HowTheyVote, no OEIL
  scraping, no third parties.
- **Every result is citeable** — each record returns a stable citation
  (`data.europarl.europa.eu/...#vote:NNNN`, `#mep`, `#procedure:REF`), so an LLM
  can ground its claims and a user can verify them.
- **Sovereign** — runs fully local; the SQLite index is disposable and rebuilds
  from the official API.

## Endpoints

| Endpoint | What it answers |
|---|---|
| `GET /health` | row counts + last ingest |
| `GET /search` | roll-call votes (FTS + filters: `q, group, country, mep_id, procedure, date_from/to`) |
| `GET /meps/search?q=` | resolve a name → `mep_id` |
| `GET /mep/{id}` | MEP profile |
| `GET /mep/{id}/behaviour` | participation, position mix, **group loyalty** |
| `GET /mep/{id}/alignment` | **cross-group alignment**: % of the MEP's votes matching each group's majority (MEP excluded from every majority) |
| `GET /mep/{id}/work` | committees, subjects (EuroVoc), **rapporteur/shadow roles**, notable votes, recent speeches |
| `GET /mep/{id}/intel` | consolidated **intel sheet**: identity, loyalty, own/closest/most-opposed group, files led, distinctive debate topics |
| `GET /speeches/search` / `GET /mep/{id}/speeches` | plenary speeches (verbatim text, FTS) |
| `GET /procedures/search?q=&type=&stage=` | legislative files |
| `GET /procedure?ref=2024/1689(COD)` | dossier detail: events, documents, rapporteurs |
| `GET /procedure/tree?ref=...` | **relationship tree**: rapporteurs + documents + linked votes + linked speeches + timeline |
| `GET /sync-runs` | ingest/refresh job log (admin visibility) |

## Quickstart

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Build the store from official Open Data (current term, from 2024-07-16).
# Idempotent + resumable. Speeches/procedures are large — see flags below.
python -m apa_service.ingest_opendata --rebuild            # MEPs + votes
python -m apa_service.ingest_opendata --speeches-only --since 2024-07-16
python -m apa_service.ingest_opendata --procedures-only --since 2024-07-16   # legislative Observatory

# Optional: load EuroVoc labels so granular vote subjects become human-readable
# (one-time, idempotent; needs network to the EU Publications Office SPARQL).
python -m apa_service.load_eurovoc

# Serve
uvicorn apa_service.app:app --host 0.0.0.0 --port 8090
#  -> http://localhost:8090/docs
```

Ingest flags: `--rebuild`, `--votes-only`, `--speeches-only`, `--procedures-only`,
`--legislation-only`, `--with-speeches/--with-legislation/--with-procedures`,
`--since YYYY-MM-DD`, `--limit N` (sampling), `--speech-metadata-only`.
Gentle on the API: prefix with `APA_OPENDATA_MIN_INTERVAL=0.25`.

## Docker

```sh
docker compose build
docker compose run --rm aipa python -m apa_service.ingest_opendata --rebuild
docker compose run --rm aipa python -m apa_service.ingest_opendata --speeches-only --since 2024-07-16
docker compose up -d            # API on :8090, store persisted in ./data
```

## Keep it fresh (auto-refresh)

```sh
./apa_service/install_refresh_timer.sh
```
Installs two user-level systemd timers (paths auto-derived, lock-guarded):
- **daily** — recent votes + legislation enrichment + speeches (`refresh.sh`)
- **every ~3 days** — legislative procedures (`observatory.sh`)

No systemd? Point cron at `apa_service/refresh.sh` and `apa_service/observatory.sh`.
Both are `flock`-guarded, so a refresh skips cleanly while a manual rebuild runs.

## Using it as an LLM skill

The model resolves a name with `/meps/search`, then composes an answer from
`/mep/{id}/work`, `/mep/{id}/behaviour`, `/search?mep_id=`, and `/procedure/tree`,
citing each `citation` field. Because the API is OpenAPI-described, most agent
runtimes can import it as a tool directly from `/openapi.json`.

## Coverage & honest limits

- Default coverage is the **10th parliamentary term (from 2024-07-16)**; change
  `--since` to widen.
- **Votes ↔ procedures** are linked via the official document id; **speeches ↔
  procedures** via the shared agenda item (debate date + item) — both deterministic,
  no fuzzy matching.
- Some decision titles are procedural (`§ 3/1`); legislative enrichment attaches
  dossier titles where available.
- The EP API rate-limits heavy bursts (occasional `403`); the ingest skips and
  the next refresh fills the gaps (idempotent).

