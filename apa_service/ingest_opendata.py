"""APA Mode — ingestion from the official EP Open Data API (10th term, 2024-07+).

Single official source (data.europarl.europa.eu). Pulls current-term MEPs and
plenary roll-call votes (per-MEP positions) and upserts them into the store by
stable id. Speeches are a later increment. Idempotent: safe to re-run / schedule.

Usage:
  python -m apa_service.ingest_opendata --rebuild            # MEPs + votes since 2024-07-16
  python -m apa_service.ingest_opendata --since 2026-06-01   # incremental window
  python -m apa_service.ingest_opendata --votes-only --limit 4
  python -m apa_service.ingest_opendata --speeches-only --since 2026-05-01 --limit 200
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import date, datetime, timezone

from apa_service import db, opendata

DEFAULT_SINCE = "2024-07-16"  # start of the 10th parliamentary term


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ingest_meps(conn, term: str = opendata.OPENDATA_TERM) -> int:
    ids = opendata.list_mep_ids(term)
    print(f"  [meps] {len(ids)} members in term {term}")
    count = 0
    for i, mid in enumerate(ids, 1):
        try:
            m = opendata.get_mep(mid)
        except Exception as exc:  # noqa: BLE001
            print(f"  [meps] skip {mid}: {exc}")
            continue
        if not m:
            continue
        conn.execute(
            """INSERT OR REPLACE INTO meps
               (id, full_name, first_name, last_name, country, country_code, group_label,
                group_code, national_group, email, twitter, website, birth_date, birth_place,
                term, metadata_json, path, citation, indexed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (m["id"], m["full_name"], m["given_name"], m["family_name"], m["country"], m["country"],
             m["group_label"], None, None, m["email"], None, None, None, None,
             m["term"], json.dumps(m["raw"], ensure_ascii=False), "data.europarl.europa.eu",
             m["citation"], _now()),
        )
        conn.execute("DELETE FROM meps_fts WHERE mep_id=?", (m["id"],))
        conn.execute(
            "INSERT INTO meps_fts (mep_id, full_name, country, group_label, national_group) VALUES (?,?,?,?,?)",
            (m["id"], m["full_name"], m["country"], m["group_label"], None),
        )
        count += 1
        if i % 100 == 0:
            conn.commit()
            print(f"  [meps] {i}/{len(ids)}")
    conn.commit()
    print(f"  [meps] ingested {count}")
    return count


def _ingest_decision(conn, dec: dict) -> int:
    if not dec.get("id"):
        return 0
    vid = dec["id"]
    conn.execute(
        """INSERT OR REPLACE INTO votes
           (id, is_main, timestamp, date, title, description, reference, result,
            procedure_type, procedure_reference, snippet, topics_json, oeil_json,
            committees_json, geo_json, total_for, total_against, total_abstention,
            total_dnv, source_url, path, citation, indexed_at,
            meeting_id, decision_method, is_rollcall, total_attendees)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (vid, 1, dec["date"], dec["date"], dec["title"], "", dec["reference"], dec["outcome"],
         "", "", "", "[]", "[]", "[]", "[]",
         dec["total_for"], dec["total_against"], dec["total_abstention"], None,
         "", dec["citation"], dec["citation"], _now(),
         dec["meeting_id"], dec["decision_method"], 1 if dec["is_rollcall"] else 0, dec["total_attendees"]),
    )
    conn.execute("DELETE FROM votes_fts WHERE vote_id=?", (vid,))
    conn.execute(
        "INSERT INTO votes_fts (vote_id, title, description, snippet, reference) VALUES (?,?,?,?,?)",
        (vid, dec["title"], "", "", dec["reference"]),
    )
    conn.execute("DELETE FROM vote_rows WHERE vote_id=?", (vid,))
    rows = [(vid, mep_id, pos, None, None) for (mep_id, pos) in dec.get("positions") or []]
    if rows:
        conn.executemany(
            "INSERT OR REPLACE INTO vote_rows (vote_id, mep_id, position, group_code, country_code) VALUES (?,?,?,?,?)",
            rows,
        )
    return 1


def ingest_votes(conn, since: str = DEFAULT_SINCE, *, limit: int | None = None) -> int:
    meeting_ids: list[str] = []
    for year in opendata.current_term_years(since):
        meeting_ids.extend(opendata.list_meeting_ids(year, since=since))
    meeting_ids = sorted(set(meeting_ids))
    if limit:
        meeting_ids = meeting_ids[:limit]
    print(f"  [votes] {len(meeting_ids)} plenary meetings since {since}")
    done = 0
    t0 = time.time()
    for i, mid in enumerate(meeting_ids, 1):
        try:
            decisions = opendata.get_decisions(mid)
        except Exception as exc:  # noqa: BLE001
            print(f"  [votes] skip {mid}: {exc}")
            continue
        for dec in decisions:
            done += _ingest_decision(conn, dec)
        conn.commit()
        print(f"  [votes] {i}/{len(meeting_ids)} {mid}: +{len(decisions)} decisions ({time.time()-t0:.0f}s)")
    print(f"  [votes] ingested {done} decisions")
    return done


def _update_vote_legislation(conn, info: dict) -> int:
    vote_id = str(info.get("vote_id") or "")
    if not vote_id:
        return 0
    row = conn.execute("SELECT title, reference FROM votes WHERE id=?", (vote_id,)).fetchone()
    if not row:
        return 0
    title = info.get("title") or row["title"] or ""
    doc_title = info.get("document_title") or ""
    doc_label = info.get("document_label") or info.get("document_id") or ""
    description = doc_title
    topics = {
        "subjects": info.get("subjects") or [],
        "eurovoc": info.get("eurovoc") or [],
    }
    committees = info.get("committees") or []
    oeil = {
        "vote_item_id": info.get("vote_item_id") or "",
        "document_id": info.get("document_id") or "",
        "document_label": doc_label,
        "document_date": info.get("document_date") or "",
        "work_type": info.get("work_type") or "",
        "rapporteurs": info.get("rapporteurs") or [],
        "source_url": info.get("source_url") or "",
    }
    conn.execute(
        """UPDATE votes
           SET title=?,
               description=?,
               procedure_reference=?,
               topics_json=?,
               oeil_json=?,
               committees_json=?,
               source_url=COALESCE(NULLIF(?, ''), source_url),
               indexed_at=?
           WHERE id=?""",
        (
            title,
            description,
            doc_label,
            json.dumps(topics, ensure_ascii=False),
            json.dumps(oeil, ensure_ascii=False),
            json.dumps(committees, ensure_ascii=False),
            info.get("source_url") or "",
            _now(),
            vote_id,
        ),
    )
    conn.execute("DELETE FROM votes_fts WHERE vote_id=?", (vote_id,))
    conn.execute(
        "INSERT INTO votes_fts (vote_id, title, description, snippet, reference) VALUES (?,?,?,?,?)",
        (vote_id, title, description, " ".join([doc_label, " ".join(committees)]), row["reference"] or ""),
    )
    return 1


def ingest_legislation(conn, since: str = DEFAULT_SINCE, *, limit: int | None = None) -> int:
    meeting_ids: list[str] = []
    for row in conn.execute(
        "SELECT DISTINCT meeting_id FROM votes WHERE meeting_id IS NOT NULL AND meeting_id <> '' AND date >= ? ORDER BY meeting_id",
        (since,),
    ):
        meeting_ids.append(row["meeting_id"])
    if limit:
        meeting_ids = meeting_ids[:limit]
    print(f"  [legislation] enrich votes for {len(meeting_ids)} plenary meetings since {since}")
    done = 0
    t0 = time.time()
    for i, mid in enumerate(meeting_ids, 1):
        try:
            decisions = opendata.get_decisions(mid)
        except Exception as exc:  # noqa: BLE001
            print(f"  [legislation] skip {mid}: {exc}")
            continue
        day_done = 0
        for dec in decisions:
            try:
                info = opendata.legislation_from_decision(dec)
            except Exception as exc:  # noqa: BLE001
                print(f"  [legislation] skip vote {dec.get('id')}: {exc}")
                continue
            if not (info.get("title") or info.get("document_title") or info.get("document_id")):
                continue
            day_done += _update_vote_legislation(conn, info)
        done += day_done
        conn.commit()
        print(f"  [legislation] {i}/{len(meeting_ids)} {mid}: +{day_done} enriched votes ({time.time()-t0:.0f}s)")
    print(f"  [legislation] enriched {done} votes")
    return done


def _ingest_speech(conn, sp: dict) -> int:
    if not sp.get("id"):
        return 0
    sid = sp["id"]
    conn.execute(
        """INSERT OR REPLACE INTO speeches
           (id, meeting_id, date, mep_id, title, text, agenda_item, citation, indexed_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            sid,
            sp.get("meeting_id") or "",
            sp.get("date") or "",
            sp.get("mep_id") or "",
            sp.get("title") or "",
            sp.get("text") or "",
            sp.get("agenda_item") or "",
            sp.get("citation") or "",
            _now(),
        ),
    )
    conn.execute("DELETE FROM speeches_fts WHERE speech_id=?", (sid,))
    conn.execute(
        "INSERT INTO speeches_fts (speech_id, title, text) VALUES (?,?,?)",
        (sid, sp.get("title") or "", sp.get("text") or ""),
    )
    return 1


def ingest_speeches(
    conn,
    since: str = DEFAULT_SINCE,
    *,
    until: str | None = None,
    limit: int | None = None,
    include_text: bool = True,
) -> int:
    if since and not until:
        until = date.today().isoformat()
    print(f"  [speeches] fetch since {since}{f' until {until}' if until else ''}")
    t0 = time.time()
    done = 0
    with_text = 0
    meeting_dates: list[str] = []
    try:
        for year in opendata.current_term_years(since):
            for mid in opendata.list_meeting_ids(year, since=since):
                day = mid.replace("MTG-PL-", "")[:10]
                if day and (not until or day <= until):
                    meeting_dates.append(day)
    except Exception as exc:  # noqa: BLE001
        print(f"  [speeches] failed to list plenary days: {exc}")
        return 0
    meeting_dates = sorted(set(meeting_dates))
    print(f"  [speeches] {len(meeting_dates)} plenary days in window")

    for day_i, day in enumerate(meeting_dates, 1):
        remaining = (limit - done) if limit else None
        if remaining is not None and remaining <= 0:
            break
        try:
            speeches = opendata.list_speeches(
                since=day,
                until=day,
                limit=remaining,
                include_text=include_text,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  [speeches] skip {day}: {exc}")
            continue
        day_done = 0
        day_text = 0
        for sp in speeches:
            done += _ingest_speech(conn, sp)
            day_done += 1
            if sp.get("text"):
                with_text += 1
                day_text += 1
        conn.commit()
        print(
            f"  [speeches] {day_i}/{len(meeting_dates)} {day}: "
            f"+{day_done} speeches ({day_text} with text, total {done}, {time.time()-t0:.0f}s)"
        )
    conn.commit()
    print(f"  [speeches] ingested {done} speeches ({with_text} with text, {time.time()-t0:.0f}s)")
    return done


_DOC_TYPE_TOKENS = ("TA", "RR", "PR", "AM", "AD", "PA", "AG", "OPI")


def _doc_type(doc_id: str) -> str:
    s = str(doc_id or "").upper()
    for t in _DOC_TYPE_TOKENS:
        if f"-{t}-" in s or s.startswith(f"{t}-") or s.endswith(f"-{t}"):
            return t
    return ""


def _ingest_procedure(conn, p: dict) -> int:
    ref = p.get("reference")
    if not ref:
        return 0
    now = _now()
    existing = conn.execute("SELECT first_seen_at FROM procedures WHERE reference=?", (ref,)).fetchone()
    first_seen = existing["first_seen_at"] if existing else now
    conn.execute(
        """INSERT OR REPLACE INTO procedures
           (reference, process_id, title, process_type, current_stage, n_events,
            document_refs, participation, citation, first_seen_at, last_seen_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (ref, p["process_id"], p["title"], p["process_type"], p["current_stage"], len(p["events"]),
         json.dumps([d["doc_id"] for d in p["documents"]], ensure_ascii=False),
         json.dumps(p["participation"], ensure_ascii=False)[:20000], p["citation"], first_seen, now),
    )
    conn.execute("DELETE FROM procedures_fts WHERE reference=?", (ref,))
    conn.execute("INSERT INTO procedures_fts (reference, title, process_type) VALUES (?,?,?)",
                 (ref, p["title"], p["process_type"]))
    conn.execute("DELETE FROM procedure_events WHERE reference=?", (ref,))
    ev = [(ref, e["event_id"], e["date"], e["activity_type"], e["stage"])
          for e in p["events"] if e.get("event_id")]
    if ev:
        conn.executemany(
            "INSERT OR REPLACE INTO procedure_events (reference,event_id,date,activity_type,stage) VALUES (?,?,?,?,?)", ev)
    conn.execute("DELETE FROM procedure_documents WHERE reference=?", (ref,))
    docs = [(ref, d["doc_id"], _doc_type(d["doc_id"]), "") for d in p["documents"] if d.get("doc_id")]
    if docs:
        conn.executemany(
            "INSERT OR REPLACE INTO procedure_documents (reference,doc_id,doc_type,title) VALUES (?,?,?,?)", docs)
    return 1


def ingest_procedures(conn, since: str = DEFAULT_SINCE, *, limit: int | None = None) -> int:
    years = list(opendata.current_term_years(since))
    pids: list[str] = []
    for y in years:
        try:
            pids.extend(opendata.list_procedure_ids(y))
        except Exception as exc:  # noqa: BLE001
            print(f"  [procedures] list {y} failed: {exc}")
    pids = sorted(set(pids))
    if limit:
        pids = pids[:limit]
    print(f"  [procedures] {len(pids)} procedures across years {years}")
    done = 0
    t0 = time.time()
    for i, pid in enumerate(pids, 1):
        try:
            p = opendata.get_procedure(pid)
        except Exception as exc:  # noqa: BLE001
            print(f"  [procedures] skip {pid}: {exc}")
            continue
        if p:
            done += _ingest_procedure(conn, p)
        if i % 50 == 0:
            conn.commit()
            print(f"  [procedures] {i}/{len(pids)} ({time.time()-t0:.0f}s)")
    conn.commit()
    print(f"  [procedures] ingested {done}/{len(pids)} ({time.time()-t0:.0f}s)")
    return done


def main() -> None:
    ap = argparse.ArgumentParser(description="Ingest official EP Open Data (MEPs + votes) into the APA store.")
    ap.add_argument("--db", default=None)
    ap.add_argument("--since", default=DEFAULT_SINCE)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="Limit number of meetings (sampling).")
    ap.add_argument("--meps-only", action="store_true")
    ap.add_argument("--votes-only", action="store_true")
    ap.add_argument("--speeches-only", action="store_true")
    ap.add_argument("--legislation-only", action="store_true")
    ap.add_argument("--procedures-only", action="store_true", help="Ingest the full legislative procedure store (Observatory).")
    ap.add_argument("--with-speeches", action="store_true", help="Also ingest plenary speeches after MEPs/votes.")
    ap.add_argument("--with-legislation", action="store_true", help="Also enrich votes with legislative/document context.")
    ap.add_argument("--with-procedures", action="store_true", help="Also ingest the full legislative procedure store.")
    ap.add_argument("--until", default=None, help="End date for speeches fetch (YYYY-MM-DD).")
    ap.add_argument("--speech-metadata-only", action="store_true", help="Do not request speech xml_fragment text.")
    args = ap.parse_args()

    conn = db.connect(args.db)
    db.init_db(conn, rebuild=args.rebuild)

    if args.meps_only:
        job_type = "meps"
    elif args.votes_only:
        job_type = "votes"
    elif args.speeches_only:
        job_type = "speeches"
    elif args.legislation_only:
        job_type = "legislation"
    elif args.procedures_only:
        job_type = "procedures"
    elif args.rebuild:
        job_type = "full_rebuild"
    else:
        job_type = "full"

    cur = conn.execute(
        "INSERT INTO apa_sync_runs (job_type, status, started_at, from_date, to_date) VALUES (?,?,?,?,?)",
        (job_type, "running", _now(), args.since, args.until),
    )
    run_id = cur.lastrowid
    conn.commit()
    counts: dict[str, int] = {}
    try:
        _only = args.votes_only or args.speeches_only or args.legislation_only or args.procedures_only
        if not _only:
            counts["meps"] = ingest_meps(conn)
        if not args.meps_only and not _only:
            counts["votes"] = ingest_votes(conn, since=args.since, limit=args.limit)
        if args.legislation_only or args.with_legislation:
            counts["legislation"] = ingest_legislation(conn, since=args.since, limit=args.limit)
        if args.procedures_only or args.with_procedures:
            counts["procedures"] = ingest_procedures(conn, since=args.since, limit=args.limit)
        if args.speeches_only or args.with_speeches:
            counts["speeches"] = ingest_speeches(
                conn,
                since=args.since,
                until=args.until,
                limit=args.limit,
                include_text=not args.speech_metadata_only,
            )
        conn.execute("INSERT OR REPLACE INTO ingest_state (key, value, updated_at) VALUES (?,?,?)",
                     ("last_ingest", _now(), _now()))
        conn.execute("INSERT OR REPLACE INTO ingest_state (key, value, updated_at) VALUES (?,?,?)",
                     ("source", "official_ep_opendata", _now()))
        conn.execute(
            "UPDATE apa_sync_runs SET status=?, completed_at=?, counts_json=? WHERE id=?",
            ("ok", _now(), json.dumps(counts, ensure_ascii=False), run_id),
        )
        conn.commit()
        print("Done.")
    except BaseException as exc:  # noqa: BLE001
        conn.execute(
            "UPDATE apa_sync_runs SET status=?, completed_at=?, counts_json=?, error=? WHERE id=?",
            ("error", _now(), json.dumps(counts, ensure_ascii=False), str(exc)[:500], run_id),
        )
        conn.commit()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
