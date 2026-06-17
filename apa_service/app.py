"""AIPA — AI Parliamentary Assistant. EP Open Data retrieval & analysis API.

A standalone, sovereign service over official EU Parliament Open Data
(data.europarl.europa.eu): MEPs, roll-call votes (per-MEP positions), plenary
speeches, and the full legislative-procedure store. Search and behaviour
analysis are two views over the same SQLite store; every result carries a stable
citation so an LLM (or a human) can verify it. No tracking, no cloud dependency.

It is self-contained — drop it next to any LLM/tool runtime and call it over HTTP
(OpenAPI at /openapi.json, docs at /docs).

Run:
  uvicorn apa_service.app:app --host 0.0.0.0 --port 8090
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from apa_service import db

app = FastAPI(
    title="AIPA · AI Parliamentary Assistant",
    version="1.0",
    description="Sovereign retrieval & analysis over official EU Parliament Open Data — "
                "MEPs, votes, speeches, legislative procedures. Every result is citeable.\n\n"
                "Built by **FrankHattings**.",
    contact={"name": "FrankHattings", "url": "https://github.com/FrankHattings"},
)

__author__ = "FrankHattings"
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

_POSITIONS = ("FOR", "AGAINST", "ABSTENTION", "DID_NOT_VOTE")
# EP political-group codes — excluded from committee aggregation because the
# legislative enrichment sometimes mixes group codes into committees_json.
_GROUP_CODES = {
    "PPE", "EPP", "S-D", "SD", "S&D", "RENEW", "ALDE", "ECR", "VERTS-ALE",
    "GREENS-EFA", "ID", "THE-LEFT", "GUE-NGL", "LEFT", "PFE", "ESN", "NI",
}


def _conn():
    return db.connect(os.getenv("APA_DB_PATH"))


def _fts_query(raw: str) -> str:
    """Turn free text into a safe FTS5 MATCH string (quote each token, OR-join)."""
    tokens = re.findall(r"[\wÀ-ÿ]{2,}", str(raw or ""), re.UNICODE)
    if not tokens:
        return ""
    return " OR ".join(f'"{t}"' for t in tokens[:12])


def _vote_dict(row) -> dict:
    return {
        "vote_id": row["id"],
        "citation": row["citation"],
        "path": row["path"],
        "date": row["date"],
        "title": row["title"],
        "reference": row["reference"],
        "description": row["description"],
        "result": row["result"],
        "procedure_type": row["procedure_type"],
        "procedure_reference": row["procedure_reference"],
        "is_main": bool(row["is_main"]),
        "totals": {
            "FOR": row["total_for"], "AGAINST": row["total_against"],
            "ABSTENTION": row["total_abstention"], "DID_NOT_VOTE": row["total_dnv"],
        },
        "source_url": row["source_url"],
    }


@app.get("/health")
def health():
    conn = _conn()
    try:
        counts = {}
        for t in ("meps", "votes", "vote_rows", "speeches", "speeches_fts"):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?",
                (t,),
            ).fetchone()
            if exists:
                counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        if "speeches" in counts:
            counts["speeches_with_text"] = conn.execute(
                "SELECT COUNT(*) FROM speeches WHERE length(coalesce(text, '')) > 0"
            ).fetchone()[0]
        last = conn.execute("SELECT value FROM ingest_state WHERE key='last_ingest'").fetchone()
    finally:
        conn.close()
    return {"ok": True, "service": "apa_mode", "counts": counts, "last_ingest": last[0] if last else None}


@app.get("/sync-runs")
def sync_runs(limit: int = Query(20, ge=1, le=200)):
    """Recent ingest/refresh jobs (for admin visibility): type, status, window, counts."""
    conn = _conn()
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='apa_sync_runs'").fetchone():
            return {"count": 0, "runs": []}
        runs = [
            {
                "id": r["id"], "job_type": r["job_type"], "status": r["status"],
                "started_at": r["started_at"], "completed_at": r["completed_at"],
                "from_date": r["from_date"], "to_date": r["to_date"],
                "counts": json.loads(r["counts_json"] or "{}"),
                "error": r["error"],
            }
            for r in conn.execute(
                "SELECT * FROM apa_sync_runs ORDER BY id DESC LIMIT ?", (limit,)
            )
        ]
    finally:
        conn.close()
    return {"count": len(runs), "runs": runs}


@app.get("/search")
def search(
    q: str | None = Query(None, description="Free-text query over vote title/description/snippet."),
    group: str | None = Query(None, description="Political group code, e.g. EPP, SD, RENEW."),
    country: str | None = Query(None, description="Country code, e.g. ITA, POL."),
    mep_id: str | None = Query(None, description="Restrict to votes this MEP participated in (adds their position)."),
    procedure: str | None = Query(None, description="Procedure type, e.g. RSP, COD."),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    main_only: bool = Query(False, description="Only main votes (exclude amendments)."),
    limit: int = Query(15, ge=1, le=100),
):
    conn = _conn()
    try:
        params: list = []
        where: list[str] = []
        join_rows = mep_id or group or country

        sql = "SELECT DISTINCT v.* FROM votes v"
        if q:
            fts = _fts_query(q)
            if fts:
                sql += " JOIN votes_fts f ON f.vote_id = v.id"
                where.append("votes_fts MATCH ?")
                params.append(fts)
        if join_rows:
            sql += " JOIN vote_rows r ON r.vote_id = v.id"
            if mep_id:
                where.append("r.mep_id = ?"); params.append(str(mep_id))
            if group:
                where.append("r.group_code = ?"); params.append(group.upper())
            if country:
                where.append("r.country_code = ?"); params.append(country.upper())
        if procedure:
            where.append("v.procedure_type = ?"); params.append(procedure.upper())
        if date_from:
            where.append("v.date >= ?"); params.append(date_from)
        if date_to:
            where.append("v.date <= ?"); params.append(date_to)
        if main_only:
            where.append("v.is_main = 1")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY v.date DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(sql, params).fetchall()
        results = [_vote_dict(r) for r in rows]

        # When filtering by a MEP, attach their actual position on each vote.
        if mep_id and results:
            ids = [r["vote_id"] for r in results]
            placeholders = ",".join("?" * len(ids))
            pos = {
                row["vote_id"]: row["position"]
                for row in conn.execute(
                    f"SELECT vote_id, position FROM vote_rows WHERE mep_id=? AND vote_id IN ({placeholders})",
                    [str(mep_id), *ids],
                )
            }
            for r in results:
                r["mep_position"] = pos.get(r["vote_id"])
    finally:
        conn.close()
    return {"count": len(results), "results": results}


@app.get("/meps/search")
def search_meps(
    q: str = Query(..., description="Free-text query over MEP names/country/group."),
    limit: int = Query(10, ge=1, le=50),
):
    conn = _conn()
    try:
        params: list = []
        sql = "SELECT m.* FROM meps m"
        fts = _fts_query(q)
        if fts:
            sql += " JOIN meps_fts f ON f.mep_id = m.id WHERE meps_fts MATCH ?"
            params.append(fts)
        else:
            sql += " WHERE m.full_name LIKE ?"
            params.append(f"%{q}%")
        sql += """
            ORDER BY
              CASE
                WHEN lower(m.full_name) = lower(?) THEN 0
                WHEN lower(m.full_name) LIKE lower(?) THEN 1
                ELSE 2
              END,
              m.full_name
            LIMIT ?
        """
        params.extend([q, f"%{q}%"])
        params.append(limit)
        results = [
            {
                "mep_id": r["id"],
                "citation": r["citation"],
                "full_name": r["full_name"],
                "country": r["country"],
                "group_label": r["group_label"],
            }
            for r in conn.execute(sql, params)
        ]
    finally:
        conn.close()
    return {"count": len(results), "results": results}


def _speech_dict(row) -> dict:
    return {
        "speech_id": row["id"],
        "citation": row["citation"],
        "meeting_id": row["meeting_id"],
        "date": row["date"],
        "mep_id": row["mep_id"],
        "title": row["title"],
        "text": row["text"],
    }


@app.get("/speeches/search")
def search_speeches(
    q: str | None = Query(None, description="Free-text query over speech title/text."),
    mep_id: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    limit: int = Query(15, ge=1, le=100),
):
    conn = _conn()
    try:
        params: list = []
        where: list[str] = []
        sql = "SELECT DISTINCT s.* FROM speeches s"
        if q:
            fts = _fts_query(q)
            if fts:
                sql += " JOIN speeches_fts f ON f.speech_id = s.id"
                where.append("speeches_fts MATCH ?")
                params.append(fts)
        if mep_id:
            where.append("s.mep_id = ?"); params.append(str(mep_id))
        if date_from:
            where.append("s.date >= ?"); params.append(date_from)
        if date_to:
            where.append("s.date <= ?"); params.append(date_to)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY s.date DESC, s.id DESC LIMIT ?"
        params.append(limit)
        results = [_speech_dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()
    return {"count": len(results), "results": results}


@app.get("/mep/{mep_id}/speeches")
def get_mep_speeches(
    mep_id: str,
    q: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    limit: int = Query(15, ge=1, le=100),
):
    return search_speeches(q=q, mep_id=mep_id, date_from=date_from, date_to=date_to, limit=limit)


@app.get("/vote/{vote_id}")
def get_vote(vote_id: str):
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM votes WHERE id=?", (vote_id,)).fetchone()
        if not row:
            raise HTTPException(404, "vote not found")
        out = _vote_dict(row)
        out["topics"] = json.loads(row["topics_json"] or "[]")
        out["oeil_subjects"] = json.loads(row["oeil_json"] or "[]")
        out["committees"] = json.loads(row["committees_json"] or "[]")
        out["group_stats"] = [
            {
                "group_code": g["group_code"], "group_label": g["group_label"],
                "FOR": g["for_count"], "AGAINST": g["against_count"],
                "ABSTENTION": g["abstention"], "DID_NOT_VOTE": g["did_not_vote"],
            }
            for g in conn.execute("SELECT * FROM vote_group_stats WHERE vote_id=? ORDER BY for_count DESC", (vote_id,))
        ]
    finally:
        conn.close()
    return out


@app.get("/mep/{mep_id}")
def get_mep(mep_id: str):
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM meps WHERE id=?", (str(mep_id),)).fetchone()
        if not row:
            raise HTTPException(404, "MEP not found")
        votes = conn.execute("SELECT COUNT(*) FROM vote_rows WHERE mep_id=?", (str(mep_id),)).fetchone()[0]
        out = {
            "mep_id": row["id"],
            "citation": row["citation"],
            "full_name": row["full_name"],
            "country": row["country"],
            "group_label": row["group_label"],
            "national_group": row["national_group"],
            "email": row["email"],
            "twitter": row["twitter"],
            "website": row["website"],
            "votes_recorded": votes,
        }
    finally:
        conn.close()
    return out


@app.get("/mep/{mep_id}/behaviour")
def mep_behaviour(
    mep_id: str,
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
):
    """Voting behaviour for one MEP: participation, position mix, and group loyalty
    (share of cast votes that match the MEP's own group's majority position).
    """
    conn = _conn()
    try:
        mep = conn.execute("SELECT id, full_name, group_label FROM meps WHERE id=?", (str(mep_id),)).fetchone()
        date_clause, dparams = "", []
        if date_from:
            date_clause += " AND v.date >= ?"; dparams.append(date_from)
        if date_to:
            date_clause += " AND v.date <= ?"; dparams.append(date_to)

        # Position breakdown
        breakdown = {p: 0 for p in _POSITIONS}
        for row in conn.execute(
            f"""SELECT r.position, COUNT(*) c
                FROM vote_rows r JOIN votes v ON v.id=r.vote_id
                WHERE r.mep_id=? {date_clause}
                GROUP BY r.position""",
            [str(mep_id), *dparams],
        ):
            if row["position"] in breakdown:
                breakdown[row["position"]] = row["c"]
        recorded = sum(breakdown.values())
        cast = breakdown["FOR"] + breakdown["AGAINST"] + breakdown["ABSTENTION"]

        # Group loyalty: compare the MEP's cast position to their group's majority.
        # The group is derived from meps.group_label (vote_rows carries no group in
        # the official Open Data ingest), so each voter's group comes from a join.
        group_label = mep["group_label"] if mep else None
        with_group = comparable = 0
        loyalty = None
        if group_label:
            loyalty_sql = f"""
                WITH mv AS (
                    SELECT r.vote_id, r.position
                    FROM vote_rows r JOIN votes v ON v.id=r.vote_id
                    WHERE r.mep_id=? AND r.position IN ('FOR','AGAINST','ABSTENTION') {date_clause}
                ),
                gc AS (
                    SELECT vr.vote_id, vr.position, COUNT(*) c
                    FROM vote_rows vr
                    JOIN meps m2 ON m2.id = vr.mep_id
                    JOIN mv ON mv.vote_id = vr.vote_id
                    WHERE m2.group_label = ? AND vr.position IN ('FOR','AGAINST','ABSTENTION')
                    GROUP BY vr.vote_id, vr.position
                ),
                maj AS (
                    SELECT vote_id, position AS maj_position,
                           ROW_NUMBER() OVER (PARTITION BY vote_id ORDER BY c DESC) rn
                    FROM gc
                )
                SELECT
                    SUM(CASE WHEN mv.position = maj.maj_position THEN 1 ELSE 0 END) AS with_group,
                    COUNT(*) AS comparable
                FROM mv JOIN maj ON maj.vote_id=mv.vote_id AND maj.rn=1
            """
            lr = conn.execute(loyalty_sql, [str(mep_id), *dparams, group_label]).fetchone()
            with_group = lr["with_group"] or 0
            comparable = lr["comparable"] or 0
            loyalty = round(with_group / comparable, 4) if comparable else None
    finally:
        conn.close()

    return {
        "mep_id": str(mep_id),
        "full_name": mep["full_name"] if mep else None,
        "group_label": mep["group_label"] if mep else None,
        "window": {"date_from": date_from, "date_to": date_to},
        "votes_recorded": recorded,
        "votes_cast": cast,
        "participation_rate": round(cast / recorded, 4) if recorded else None,
        "position_breakdown": breakdown,
        "group_loyalty": loyalty,
        "group_loyalty_basis": {"with_group": with_group, "comparable_votes": comparable},
        "note": "group_loyalty = share of the MEP's cast (FOR/AGAINST/ABSTENTION) votes matching their group's majority.",
    }


def _uri_tail(value) -> str:
    """Last path/fragment segment of a JSON-LD URI / ref, e.g. .../RAPPORTEUR or person/123 -> 123."""
    s = str(value or "")
    return s.rsplit("/", 1)[-1].rsplit("#", 1)[-1]


def _has_table(conn, name: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name=?", (name,)
    ).fetchone())


def _proc_citation(reference: str) -> str:
    pid = str(reference or "").replace("/", "-").replace("(", "-").replace(")", "")
    return f"data.europarl.europa.eu/procedures/{pid}#procedure:{reference}"


def _labels_from_json(raw, keys=None) -> list[str]:
    """Flatten committees_json / topics_json into human labels (handles str or dict items)."""
    try:
        data = json.loads(raw or "[]")
    except Exception:
        return []
    out: list[str] = []

    def add(x):
        if isinstance(x, str) and x.strip():
            out.append(x.strip())
        elif isinstance(x, dict):
            for k in ("label", "name", "title", "code"):
                if x.get(k):
                    out.append(str(x[k]).strip())
                    break

    if isinstance(data, list):
        for x in data:
            add(x)
    elif isinstance(data, dict):
        for k in (keys or list(data.keys())):
            v = data.get(k)
            if isinstance(v, list):
                for x in v:
                    add(x)
            elif v:
                add(v)
    return out


@app.get("/mep/{mep_id}/work")
def mep_work(
    mep_id: str,
    limit: int = Query(10, ge=1, le=40, description="Items per section (votes/speeches)."),
    max_votes: int = Query(500, ge=50, le=4000, description="How many recent enriched votes to aggregate over."),
):
    """What an MEP works on: committees and subjects aggregated from the legislative
    enrichment of their roll-call votes, recent notable votes (with their position),
    and recent speeches. Everything carries an official citation. Sections are empty
    where legislative enrichment has not yet covered this MEP's votes.
    """
    conn = _conn()
    try:
        mep = conn.execute("SELECT * FROM meps WHERE id=?", (str(mep_id),)).fetchone()
        if not mep:
            raise HTTPException(404, "MEP not found")

        rows = conn.execute(
            """SELECT v.id, v.date, v.title, v.reference, v.committees_json,
                      v.topics_json, v.oeil_json, v.citation, r.position
               FROM vote_rows r JOIN votes v ON v.id = r.vote_id
               WHERE r.mep_id = ? AND v.committees_json NOT IN ('', '[]', 'null')
               ORDER BY v.date DESC
               LIMIT ?""",
            (str(mep_id), max_votes),
        ).fetchall()

        committees: Counter = Counter()
        subjects: Counter = Counter()
        notable: list[dict] = []
        for r in rows:
            for c in _labels_from_json(r["committees_json"]):
                if c.upper() not in _GROUP_CODES:   # keep real committees, drop group codes
                    committees[c] += 1
            for s in _labels_from_json(r["topics_json"], keys=("subjects",)):  # skip opaque eurovoc ids
                subjects[s] += 1
            if len(notable) < limit:
                try:
                    oeil = json.loads(r["oeil_json"] or "{}")
                except Exception:
                    oeil = {}
                notable.append({
                    "vote_id": r["id"], "date": r["date"],
                    "title": r["title"], "reference": r["reference"],
                    "document_title": oeil.get("document_title") or oeil.get("document_label") or "",
                    "position": r["position"], "citation": r["citation"],
                })

        recent_speeches = [
            {"speech_id": s["id"], "date": s["date"], "title": s["title"], "citation": s["citation"]}
            for s in conn.execute(
                "SELECT id, date, title, citation FROM speeches WHERE mep_id=? ORDER BY date DESC, id DESC LIMIT ?",
                (str(mep_id), limit),
            )
        ]
        total_votes = conn.execute("SELECT COUNT(*) FROM vote_rows WHERE mep_id=?", (str(mep_id),)).fetchone()[0]
        total_speeches = conn.execute("SELECT COUNT(*) FROM speeches WHERE mep_id=?", (str(mep_id),)).fetchone()[0]

        # Procedure roles: legislative files where this MEP is rapporteur/shadow/etc.
        # (scanned from the procedures' official participation; the store may still
        # be backfilling, so this grows over time).
        procedure_roles: list[dict] = []
        if _has_table(conn, "procedures"):
            for pr in conn.execute(
                "SELECT reference, title, process_type, participation FROM procedures WHERE participation LIKE ?",
                (f"%person/{mep_id}%",),
            ):
                try:
                    part = json.loads(pr["participation"] or "[]")
                except Exception:
                    part = []
                roles = set()
                for it in part if isinstance(part, list) else []:
                    persons = it.get("had_participant_person") or []
                    if any(_uri_tail(x) == str(mep_id) for x in persons):
                        role = _uri_tail(it.get("participation_role"))
                        if role:
                            roles.add(role)
                if roles:
                    procedure_roles.append({
                        "reference": pr["reference"], "title": pr["title"],
                        "process_type": pr["process_type"], "roles": sorted(roles),
                        "citation": _proc_citation(pr["reference"]),
                    })
            procedure_roles = procedure_roles[: limit * 2]
    finally:
        conn.close()

    return {
        "mep_id": mep["id"],
        "full_name": mep["full_name"],
        "group_label": mep["group_label"],
        "country": mep["country"],
        "citation": mep["citation"],
        "committees": [{"name": n, "count": c} for n, c in committees.most_common(12)],
        "subjects": [{"name": n, "count": c} for n, c in subjects.most_common(15)],
        "procedure_roles": procedure_roles,
        "notable_votes": notable,
        "recent_speeches": recent_speeches,
        "counts": {
            "votes_recorded": total_votes,
            "speeches": total_speeches,
            "enriched_votes_considered": len(rows),
            "procedure_roles": len(procedure_roles),
        },
        "note": (
            "Work profile from official EP Open Data: committees/subjects come from the "
            "legislative enrichment of this MEP's roll-call votes; speeches are participation "
            "evidence. Empty committees/subjects mean enrichment has not yet covered these votes."
        ),
    }


# ── Legislative procedures (Observatory) API ──────────────────────────────────
def _parse_rapporteurs(conn, participation_raw) -> list[dict]:
    """Aggregate (mep_id -> roles) from a procedure's official participation, with names."""
    try:
        part = json.loads(participation_raw or "[]")
    except Exception:
        return []
    agg: dict[str, set] = {}
    for it in part if isinstance(part, list) else []:
        role = _uri_tail(it.get("participation_role"))
        group = _uri_tail(it.get("politicalGroup"))
        for x in it.get("had_participant_person") or []:
            mid = _uri_tail(x)
            if mid:
                agg.setdefault(mid, set())
                if role:
                    agg[mid].add(role)
    out = []
    for mid, roles in agg.items():
        name = conn.execute("SELECT full_name FROM meps WHERE id=?", (mid,)).fetchone()
        out.append({
            "mep_id": mid,
            "full_name": name["full_name"] if name else None,
            "roles": sorted(roles),
            "citation": f"data.europarl.europa.eu/meps/{mid}#mep",
        })
    # rapporteurs/shadows first
    out.sort(key=lambda r: (0 if any("RAPPORTEUR" in x for x in r["roles"]) else 1, r["mep_id"]))
    return out


def _procedure_row(conn, ref: str):
    row = conn.execute("SELECT * FROM procedures WHERE reference=?", (ref,)).fetchone()
    if not row:
        row = conn.execute("SELECT * FROM procedures WHERE process_id=?", (ref,)).fetchone()
    return row


def _procedure_votes(conn, reference: str, limit: int = 25) -> list[dict]:
    """Roll-call votes linked to a procedure via the official document id
    (vote.oeil_json.document_id == one of the procedure's document refs)."""
    rows = conn.execute(
        """SELECT v.id, v.date, v.title, v.result, v.total_for, v.total_against, v.total_abstention, v.citation
           FROM votes v
           JOIN procedure_documents pd ON pd.doc_id = json_extract(v.oeil_json, '$.document_id')
           WHERE pd.reference = ?
           ORDER BY v.date DESC, v.id DESC
           LIMIT ?""",
        (reference, limit),
    ).fetchall()
    return [
        {
            "vote_id": r["id"], "date": r["date"], "title": r["title"], "result": r["result"],
            "tally": {"FOR": r["total_for"], "AGAINST": r["total_against"], "ABSTENTION": r["total_abstention"]},
            "citation": r["citation"],
        }
        for r in rows
    ]


def _procedure_agenda_keys(conn, reference: str) -> list[str]:
    """Agenda keys (YYYY-MM-DD#item) of a procedure's plenary debates, from its events."""
    keys: set[str] = set()
    for e in conn.execute(
        "SELECT event_id FROM procedure_events WHERE reference=? AND activity_type LIKE '%DEBATE%'", (reference,)
    ):
        m = re.match(r"MTG-PL-(\d{4}-\d{2}-\d{2})-PVCRE-ITM-(\d+)", str(e["event_id"] or ""))
        if m:
            keys.add(f"{m.group(1)}#{int(m.group(2))}")
    return sorted(keys)


def _procedure_speeches(conn, reference: str, limit: int = 30) -> list[dict]:
    """Plenary speeches linked to a procedure via the shared agenda item (date + item).
    Requires speeches re-ingested with agenda_item populated."""
    keys = _procedure_agenda_keys(conn, reference)
    if not keys:
        return []
    placeholders = ",".join("?" * len(keys))
    rows = conn.execute(
        f"""SELECT id, date, mep_id, title, citation FROM speeches
            WHERE agenda_item IN ({placeholders}) AND agenda_item <> ''
            ORDER BY date DESC, id DESC LIMIT ?""",
        (*keys, limit),
    ).fetchall()
    out = []
    for r in rows:
        nm = conn.execute("SELECT full_name FROM meps WHERE id=?", (r["mep_id"],)).fetchone()
        out.append({
            "speech_id": r["id"], "date": r["date"], "mep_id": r["mep_id"],
            "speaker": nm["full_name"] if nm else None,
            "title": r["title"], "citation": r["citation"],
        })
    return out


@app.get("/procedures/search")
def search_procedures(
    q: str | None = Query(None, description="Free-text over procedure title."),
    process_type: str | None = Query(None, alias="type", description="COD/RSP/NLE/CNS/INI/BUD..."),
    stage: str | None = Query(None, description="Current stage code, e.g. RDG1."),
    limit: int = Query(15, ge=1, le=100),
):
    conn = _conn()
    try:
        if not _has_table(conn, "procedures"):
            return {"count": 0, "results": [], "note": "procedures store not built yet"}
        params: list = []
        where: list[str] = []
        sql = "SELECT DISTINCT p.* FROM procedures p"
        if q:
            fts = _fts_query(q)
            if fts:
                sql += " JOIN procedures_fts f ON f.reference = p.reference"
                where.append("procedures_fts MATCH ?"); params.append(fts)
        if process_type:
            where.append("p.process_type = ?"); params.append(process_type.upper())
        if stage:
            where.append("p.current_stage = ?"); params.append(stage.upper())
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY p.last_seen_at DESC LIMIT ?"
        params.append(limit)
        results = [
            {
                "reference": r["reference"], "title": r["title"],
                "process_type": r["process_type"], "current_stage": r["current_stage"],
                "n_events": r["n_events"], "citation": r["citation"] or _proc_citation(r["reference"]),
            }
            for r in conn.execute(sql, params)
        ]
    finally:
        conn.close()
    return {"count": len(results), "results": results}


@app.get("/procedure")
def get_procedure(ref: str = Query(..., description="Procedure reference 2024/0258(COD) or process_id 2024-0258.")):
    conn = _conn()
    try:
        if not _has_table(conn, "procedures"):
            raise HTTPException(404, "procedures store not built yet")
        row = _procedure_row(conn, ref)
        if not row:
            raise HTTPException(404, "procedure not found")
        out = {
            "reference": row["reference"], "process_id": row["process_id"],
            "title": row["title"], "process_type": row["process_type"],
            "current_stage": row["current_stage"], "n_events": row["n_events"],
            "citation": row["citation"] or _proc_citation(row["reference"]),
            "events": [
                {"date": e["date"], "type": e["activity_type"], "stage": e["stage"]}
                for e in conn.execute(
                    "SELECT date,activity_type,stage FROM procedure_events WHERE reference=? ORDER BY date",
                    (row["reference"],))
            ],
            "documents": [
                {"doc_id": d["doc_id"], "doc_type": d["doc_type"]}
                for d in conn.execute(
                    "SELECT doc_id,doc_type FROM procedure_documents WHERE reference=?", (row["reference"],))
            ],
            "rapporteurs": _parse_rapporteurs(conn, row["participation"]),
        }
    finally:
        conn.close()
    return out


@app.get("/procedure/tree")
def procedure_tree(ref: str = Query(..., description="Procedure reference or process_id.")):
    """Relationship tree for one dossier: root + branches (rapporteurs, documents, timeline)."""
    conn = _conn()
    try:
        if not _has_table(conn, "procedures"):
            raise HTTPException(404, "procedures store not built yet")
        row = _procedure_row(conn, ref)
        if not row:
            raise HTTPException(404, "procedure not found")
        rapporteurs = _parse_rapporteurs(conn, row["participation"])
        documents = [
            {"doc_id": d["doc_id"], "doc_type": d["doc_type"]}
            for d in conn.execute("SELECT doc_id,doc_type FROM procedure_documents WHERE reference=?", (row["reference"],))
        ]
        timeline = [
            {"date": e["date"], "type": e["activity_type"], "stage": e["stage"]}
            for e in conn.execute(
                "SELECT date,activity_type,stage FROM procedure_events WHERE reference=? ORDER BY date", (row["reference"],))
        ]
        votes = _procedure_votes(conn, row["reference"]) if _has_table(conn, "procedure_documents") else []
        speeches = _procedure_speeches(conn, row["reference"]) if _has_table(conn, "speeches") else []
    finally:
        conn.close()
    return {
        "root": {"type": "procedure", "reference": row["reference"], "label": row["title"],
                 "process_type": row["process_type"], "current_stage": row["current_stage"],
                 "citation": row["citation"] or _proc_citation(row["reference"])},
        "branches": {"rapporteurs": rapporteurs, "documents": documents,
                     "votes": votes, "speeches": speeches, "timeline": timeline},
        "indicators": {"rapporteurs": len(rapporteurs), "documents": len(documents),
                       "votes": len(votes), "speeches": len(speeches), "events": len(timeline)},
        "note": "Fully linked from official EP Open Data: votes via the document id "
                "(vote.document_id == a procedure document), speeches via the shared agenda item "
                "(debate date + item number). Speeches require a re-ingest with agenda_item populated.",
    }
