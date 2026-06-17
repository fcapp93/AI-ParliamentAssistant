"""APA Mode — official European Parliament Open Data client.

Source of truth: https://data.europarl.europa.eu/api/v2  (official EP Open Data,
machine-readable JSON-LD, no bot WAF). This is the ONLY external source for APA
Mode — no HowTheyVote, no scraping. Covers the current (10th) term from 2024-07.

Each helper returns plain dicts already mapped toward the store schema. Network
errors raise; callers decide whether to skip or retry.
"""
from __future__ import annotations

import logging
import os
import random
import re
import time
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any, Iterator

import requests

logger = logging.getLogger(__name__)

OPENDATA_BASE = os.getenv("APA_OPENDATA_BASE", "https://data.europarl.europa.eu/api/v2").rstrip("/")
OPENDATA_TIMEOUT = float(os.getenv("APA_OPENDATA_TIMEOUT", "30"))
OPENDATA_TERM = os.getenv("APA_OPENDATA_TERM", "10")
OPENDATA_MIN_INTERVAL = float(os.getenv("APA_OPENDATA_MIN_INTERVAL", "0.12"))
LDJSON = "application/ld+json"
_HEADERS = {"Accept": LDJSON, "User-Agent": "AIPA/1.0 (+local EP open-data retrieval)"}
_RETRYABLE_STATUS = {403, 429, 500, 502, 503, 504}
_SESSION = requests.Session()
_SESSION.headers.update(_HEADERS)
_LAST_REQUEST_AT = 0.0

# Map official roll-call buckets -> our canonical positions.
_VOTER_BUCKETS = {
    "had_voter_favor": "FOR",
    "had_voter_against": "AGAINST",
    "had_voter_abstention": "ABSTENTION",
}


def _rate_limit() -> None:
    global _LAST_REQUEST_AT
    if OPENDATA_MIN_INTERVAL <= 0:
        return
    now = time.monotonic()
    wait = OPENDATA_MIN_INTERVAL - (now - _LAST_REQUEST_AT)
    if wait > 0:
        time.sleep(wait)
    _LAST_REQUEST_AT = time.monotonic()


def _retry_delay(resp: requests.Response | None, attempt: int) -> float:
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(float(retry_after), 0.0)
            except ValueError:
                pass
    base = min(2.0 * (2 ** attempt), 30.0)
    return base + random.uniform(0.0, 0.5)


def _response_excerpt(resp: requests.Response | None) -> str:
    if resp is None:
        return ""
    text = (resp.text or "").strip().replace("\n", " ")
    return text[:500]


def _get(path: str, params: dict[str, Any] | None = None, *, retries: int = 6) -> dict[str, Any] | None:
    url = f"{OPENDATA_BASE}/{path.lstrip('/')}"
    p = {"format": LDJSON, **(params or {})}
    last_exc = None
    last_resp = None
    for attempt in range(retries):
        try:
            _rate_limit()
            resp = _SESSION.get(url, params=p, timeout=OPENDATA_TIMEOUT)
            last_resp = resp
            if resp.status_code in (204, 404):
                return None
            if resp.status_code in _RETRYABLE_STATUS and attempt < retries - 1:
                logger.info(
                    "Open Data retryable status: %s params=%s status=%s attempt=%s/%s",
                    url,
                    params,
                    resp.status_code,
                    attempt + 1,
                    retries,
                )
                time.sleep(_retry_delay(resp, attempt))
                continue
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(_retry_delay(last_resp, attempt))
                continue
    logger.warning(
        "Open Data GET failed: %s params=%s status=%s err=%s body=%r",
        url,
        params,
        last_resp.status_code if last_resp is not None else None,
        last_exc,
        _response_excerpt(last_resp),
    )
    raise last_exc  # type: ignore[misc]


def _person_id(ref: str) -> str:
    """'person/197516' -> '197516'."""
    return str(ref or "").rsplit("/", 1)[-1]


def _en_label(label: Any) -> str:
    """Pick the English (or multilingual/first) value from a JSON-LD label map."""
    if isinstance(label, dict):
        for key in ("en", "mul", "fr"):
            if label.get(key):
                return str(label[key])
        return str(next(iter(label.values()), ""))
    if isinstance(label, list) and label:
        return _en_label(label[0])
    return str(label or "")


def _strip_xml_text(xml_fragment: str) -> str:
    """Extract readable text from EP xml_fragment speech payloads."""
    raw = str(xml_fragment or "").strip()
    if not raw:
        return ""
    try:
        root = ET.fromstring(raw)
        chunks: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "recordedTime":
                continue
            if elem.text and elem.text.strip():
                chunks.append(elem.text.strip())
            if elem.tail and elem.tail.strip():
                chunks.append(elem.tail.strip())
        text = " ".join(chunks)
    except ET.ParseError:
        text = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", text).strip()


def _preferred_xml_text(xml_fragments: Any, original_languages: list[str] | None = None) -> str:
    if not isinstance(xml_fragments, dict) or not xml_fragments:
        return ""
    for lang in ("en", "mul"):
        if xml_fragments.get(lang):
            text = _strip_xml_text(xml_fragments[lang])
            if text:
                return text
    # Prefer original language where the API exposes a matching two-letter key.
    lang_map = {
        "ENG": "en", "FRA": "fr", "DEU": "de", "ITA": "it", "SPA": "es",
        "POL": "pl", "NLD": "nl", "POR": "pt", "ELL": "el", "CES": "cs",
        "DAN": "da", "EST": "et", "FIN": "fi", "GLE": "ga", "HRV": "hr",
        "HUN": "hu", "LIT": "lt", "LAV": "lv", "MLT": "mt", "RON": "ro",
        "SLK": "sk", "SLV": "sl", "SWE": "sv", "BUL": "bg",
    }
    for ref in original_languages or []:
        key = lang_map.get(str(ref).rsplit("/", 1)[-1])
        if key and xml_fragments.get(key):
            text = _strip_xml_text(xml_fragments[key])
            if text:
                return text
    for value in xml_fragments.values():
        text = _strip_xml_text(value)
        if text:
            return text
    return ""


# ── MEPs (current term) ───────────────────────────────────────────────────────
def list_mep_ids(term: str = OPENDATA_TERM) -> list[str]:
    data = _get("meps", {"parliamentary-term": term, "limit": 1000}) or {}
    return [_person_id(m.get("identifier") or m.get("id")) for m in (data.get("data") or []) if (m.get("identifier") or m.get("id"))]


_ORG_NAME_CACHE: dict[str, str] = {}
_EVENT_CACHE: dict[str, dict[str, Any] | None] = {}
_DOCUMENT_CACHE: dict[str, dict[str, Any] | None] = {}


def _resolve_org_name(org_ref: str) -> str:
    """org/7038 -> human-readable group name (cached)."""
    org_id = _person_id(org_ref)
    if not org_id:
        return ""
    if org_id in _ORG_NAME_CACHE:
        return _ORG_NAME_CACHE[org_id]
    name = ""
    try:
        data = _get(f"corporate-bodies/{org_id}") or {}
        rows = data.get("data") or []
        if rows:
            o = rows[0]
            name = _en_label(o.get("prefLabel")) or _en_label(o.get("label")) or _en_label(o.get("altLabel"))
    except Exception:
        name = ""
    _ORG_NAME_CACHE[org_id] = name
    return name


def _current_group(memberships: list[dict[str, Any]]) -> str:
    """Pick the EU_POLITICAL_GROUP membership that is current (no end date)."""
    candidates: list[tuple[str, str]] = []  # (start_date, org_ref)
    for ms in memberships:
        if ms.get("membershipClassification") != "def/ep-entities/EU_POLITICAL_GROUP":
            continue
        during = ms.get("memberDuring") or {}
        if during.get("endDate"):
            continue  # historical
        candidates.append((str(during.get("startDate") or ""), str(ms.get("organization") or "")))
    if not candidates:
        return ""
    candidates.sort(reverse=True)  # latest start first
    return _resolve_org_name(candidates[0][1])


def get_mep(mep_id: str) -> dict[str, Any] | None:
    data = _get(f"meps/{mep_id}") or {}
    rows = data.get("data") or []
    if not rows:
        return None
    m = rows[0]
    memberships = m.get("hasMembership") or []
    if isinstance(memberships, dict):
        memberships = [memberships]
    group = _current_group(memberships)
    citizenship = m.get("citizenship")
    if isinstance(citizenship, list):
        country = _person_id(citizenship[0]) if citizenship else ""
    elif citizenship:
        country = _person_id(citizenship)
    else:
        country = ""
    return {
        "id": _person_id(m.get("identifier") or m.get("id")),
        "full_name": _en_label(m.get("label")) or f"{m.get('givenName','')} {m.get('familyName','')}".strip(),
        "given_name": _en_label(m.get("givenName")),
        "family_name": _en_label(m.get("familyName")),
        "country": country,
        "group_label": group,
        "email": (m.get("hasEmail") or [""])[0] if isinstance(m.get("hasEmail"), list) else (m.get("hasEmail") or ""),
        "photo": m.get("img") or "",
        "term": OPENDATA_TERM,
        "raw": m,
        "citation": f"data.europarl.europa.eu/meps/{_person_id(m.get('identifier') or m.get('id'))}#mep",
    }


# ── Meetings (plenary days) ───────────────────────────────────────────────────
def list_meeting_ids(year: int, since: str | None = None) -> list[str]:
    data = _get("meetings", {"year": year, "limit": 1000}) or {}
    out = []
    for r in data.get("data") or []:
        mid = r.get("activity_id")
        date = str(r.get("activity_date") or "")
        if mid and (not since or date >= since):
            out.append(mid)
    return out


# ── Votes (decisions / roll-call) ─────────────────────────────────────────────
def get_decisions(meeting_id: str) -> list[dict[str, Any]]:
    data = _get(f"meetings/{meeting_id}/decisions", {"limit": 1000})
    if not data:
        return []
    out = []
    for dec in data.get("data") or []:
        method = str(dec.get("decision_method") or "")
        positions: list[tuple[str, str]] = []  # (mep_id, position)
        for bucket, pos in _VOTER_BUCKETS.items():
            for ref in dec.get(bucket) or []:
                positions.append((_person_id(ref), pos))
        out.append({
            "id": _person_id(dec.get("notation_votingId") or dec.get("activity_id")),
            "meeting_id": meeting_id,
            "date": str(dec.get("activity_date") or ""),
            "title": _en_label(dec.get("activity_label")),
            "reference": _en_label(dec.get("referenceText")) or "",
            "vote_item_refs": dec.get("inverse_consists_of") or [],
            "document_refs": dec.get("decided_on_a_realization_of") or [],
            "decision_method": method,
            "outcome": str(dec.get("decision_outcome") or ""),
            "is_rollcall": "ROLLCALL" in method.upper(),
            "total_for": dec.get("number_of_votes_favor"),
            "total_against": dec.get("number_of_votes_against"),
            "total_abstention": dec.get("number_of_votes_abstention"),
            "total_attendees": dec.get("number_of_attendees"),
            "positions": positions,
            "citation": f"data.europarl.europa.eu/meetings/{meeting_id}/decisions#vote:{_person_id(dec.get('notation_votingId') or dec.get('activity_id'))}",
        })
    return out


def _document_id(ref: str) -> str:
    doc = str(ref or "").rsplit("/", 1)[-1]
    # Amendment realizations are usually A-10-2026-0069-AM-58; the dossier-level
    # document is A-10-2026-0069.
    doc = re.sub(r"-AM-\d+(?:-\d+)?$", "", doc)
    return doc


def _activity_id(ref: str) -> str:
    return str(ref or "").rsplit("/", 1)[-1]


def get_event(activity_id: str) -> dict[str, Any] | None:
    aid = _activity_id(activity_id)
    if aid in _EVENT_CACHE:
        return _EVENT_CACHE[aid]
    data = _get(f"events/{aid}") or {}
    rows = data.get("data") or []
    event = rows[0] if rows else None
    _EVENT_CACHE[aid] = event
    return event


def get_document(document_ref: str) -> dict[str, Any] | None:
    doc_id = _document_id(document_ref)
    if not doc_id:
        return None
    if doc_id in _DOCUMENT_CACHE:
        return _DOCUMENT_CACHE[doc_id]
    data = _get(f"documents/{doc_id}") or {}
    rows = data.get("data") or []
    doc = rows[0] if rows else None
    _DOCUMENT_CACHE[doc_id] = doc
    return doc


def legislation_from_decision(decision: dict[str, Any]) -> dict[str, Any]:
    """Resolve a vote decision to its legislative/document context when present."""
    vote_items = decision.get("vote_item_refs") or []
    if isinstance(vote_items, str):
        vote_items = [vote_items]
    direct_docs = decision.get("document_refs") or []
    if isinstance(direct_docs, str):
        direct_docs = [direct_docs]

    item: dict[str, Any] | None = None
    item_doc_refs: list[str] = []
    # Most amendment decisions already expose the document realization directly.
    # Only traverse the vote item event when that direct document pointer is absent.
    if not direct_docs:
        for ref in vote_items[:2]:
            try:
                item = get_event(ref)
            except Exception:
                logger.debug("Open Data vote item fetch failed for %s", ref, exc_info=True)
                item = None
            if item:
                refs = item.get("based_on_a_realization_of") or []
                item_doc_refs = refs if isinstance(refs, list) else [refs]
                break

    doc_refs = [*direct_docs, *item_doc_refs]
    doc: dict[str, Any] | None = None
    document_id = ""
    for ref in doc_refs:
        document_id = _document_id(ref)
        if not document_id:
            continue
        try:
            doc = get_document(document_id)
        except Exception:
            logger.debug("Open Data document fetch failed for %s", document_id, exc_info=True)
            doc = None
        if doc:
            break

    creators = (doc or {}).get("creator") or []
    if isinstance(creators, str):
        creators = [creators]
    committees = [str(c).rsplit("/", 1)[-1] for c in creators if str(c).startswith("org/")]
    rapporteurs = [_person_id(str(c)) for c in creators if str(c).startswith("person/")]

    title = _en_label((item or {}).get("activity_label"))
    doc_title = _en_label((doc or {}).get("title_dcterms")) or _en_label((doc or {}).get("label"))
    subjects = (doc or {}).get("isAboutSubjectMatter") or []
    if isinstance(subjects, str):
        subjects = [subjects]
    eurovoc = (doc or {}).get("is_about") or []
    if isinstance(eurovoc, str):
        eurovoc = [eurovoc]

    return {
        "vote_id": decision.get("id"),
        "vote_item_id": _activity_id(vote_items[0]) if vote_items else "",
        "title": title,
        "document_id": document_id or str((doc or {}).get("identifier") or ""),
        "document_label": str((doc or {}).get("label") or ""),
        "document_title": doc_title,
        "document_date": str((doc or {}).get("document_date") or ""),
        "work_type": str((doc or {}).get("work_type") or ""),
        "subjects": [str(v).rsplit("/", 1)[-1] for v in subjects],
        "eurovoc": [str(v).rsplit("/", 1)[-1] for v in eurovoc],
        "committees": committees,
        "rapporteurs": rapporteurs,
        "source_url": f"https://data.europarl.europa.eu/api/v2/documents/{document_id}" if document_id else "",
        "raw": {"vote_item": item or {}, "document": doc or {}},
    }


# ── Speeches ──────────────────────────────────────────────────────────────────
def _speech_row(sp: dict[str, Any]) -> dict[str, Any]:
    speaker = ""
    part = sp.get("had_participation")
    parts = part if isinstance(part, list) else [part] if part else []
    for pp in parts:
        persons = (pp or {}).get("had_participant_person") or []
        if persons:
            speaker = _person_id(persons[0])
            break

    realizations = sp.get("recorded_in_a_realization_of") or []
    if isinstance(realizations, dict):
        realizations = [realizations]
    original_languages: list[str] = []
    text = ""
    agenda_item = ""
    for real in realizations:
        langs = real.get("originalLanguage") or []
        if isinstance(langs, str):
            langs = [langs]
        original_languages.extend(str(v) for v in langs)
        text = text or _preferred_xml_text(real.get("api:xmlFragment"), original_languages)
        if not agenda_item:
            # is_part_of: .../CRE-10-2025-07-08-ITM-005  ->  agenda key "2025-07-08#5"
            ip = str(real.get("is_part_of") or "")
            m = re.search(r"-(\d{4}-\d{2}-\d{2})-ITM-0*(\d+)", ip)
            if m:
                agenda_item = f"{m.group(1)}#{int(m.group(2))}"

    activity_id = str(sp.get("activity_id") or _person_id(sp.get("id")))
    meeting_match = re.match(r"^(MTG-PL-\d{4}-\d{2}-\d{2})", activity_id)
    return {
        "id": activity_id,
        "meeting_id": meeting_match.group(1) if meeting_match else "",
        "date": str(sp.get("activity_date") or ""),
        "mep_id": speaker,
        "title": _en_label(sp.get("activity_label")),
        "text": text,
        "agenda_item": agenda_item,
        "citation": f"data.europarl.europa.eu/speeches/{activity_id}#speech",
    }


def list_speeches(
    *,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    include_text: bool = True,
    person_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return plenary debate speeches from the official global /speeches endpoint."""
    if since and not until:
        until = date.today().isoformat()
    out: list[dict[str, Any]] = []
    offset = 0
    page_size = 50
    while True:
        params: dict[str, Any] = {
            "parliamentary-term": OPENDATA_TERM,
            "activity-type": "PLENARY_DEBATE_SPEECH",
            "limit": page_size,
            "offset": offset,
            "sort-by": "sitting-date:asc",
        }
        if include_text:
            params["include-output"] = "xml_fragment"
        if since:
            params["sitting-date"] = since
        if until:
            params["sitting-date-end"] = until
        if person_id:
            params["person-id"] = person_id
        data = _get("speeches", params) or {}
        rows = data.get("data") or []
        if not rows:
            break
        for sp in rows:
            out.append(_speech_row(sp))
            if limit and len(out) >= limit:
                return out
        if len(rows) < page_size:
            break
        offset += page_size
    return out


def get_speeches(meeting_id: str) -> list[dict[str, Any]]:
    data = _get(f"meetings/{meeting_id}/speeches", {"limit": 2000})
    if not data:
        # Fallback: global speeches endpoint filtered by date is paginated; the
        # per-meeting path is preferred when available.
        return []
    out = []
    for sp in data.get("data") or []:
        speaker = ""
        part = sp.get("had_participation")
        parts = part if isinstance(part, list) else [part] if part else []
        for pp in parts:
            persons = (pp or {}).get("had_participant_person") or []
            if persons:
                speaker = _person_id(persons[0])
                break
        out.append({
            "id": sp.get("activity_id"),
            "meeting_id": meeting_id,
            "date": str(sp.get("activity_date") or ""),
            "mep_id": speaker,
            "title": _en_label(sp.get("activity_label")),
            "citation": f"data.europarl.europa.eu/meetings/{meeting_id}/speeches#speech:{sp.get('activity_id')}",
        })
    return out


def current_term_years(since: str = "2024-07-16") -> Iterator[int]:
    from datetime import date
    start = int(since[:4])
    end = date.today().year
    for y in range(start, end + 1):
        yield y


# ── Legislative procedures (Observatory / OEIL equivalent) ────────────────────
def _uri_tail(value: Any) -> str:
    """Last path/fragment segment of a JSON-LD URI, e.g. .../COD -> COD."""
    s = str(value or "")
    return s.rsplit("/", 1)[-1].rsplit("#", 1)[-1]


def list_procedure_ids(year: int) -> list[str]:
    """All procedure process_ids opened in a given year (paginated)."""
    out: list[str] = []
    offset, page = 0, 200
    while True:
        data = _get("procedures", {"year": year, "limit": page, "offset": offset}) or {}
        rows = data.get("data") or []
        if not rows:
            break
        for r in rows:
            pid = r.get("process_id") or _person_id(r.get("id"))
            if pid:
                out.append(pid)
        if len(rows) < page:
            break
        offset += page
    return out


def get_procedure(process_id: str) -> dict[str, Any] | None:
    """One legislative procedure mapped to the store: metadata + events + document refs."""
    data = _get(f"procedures/{process_id}") or {}
    rows = data.get("data") or []
    if not rows:
        return None
    p = rows[0]
    label = p.get("label")
    reference = label if isinstance(label, str) else process_id

    events = []
    for e in p.get("consists_of") or []:
        events.append({
            "event_id": e.get("activity_id") or _person_id(e.get("id")),
            "date": str(e.get("activity_date") or ""),
            "activity_type": _uri_tail(e.get("had_activity_type")),
            "stage": _uri_tail(e.get("occured_at_stage")),
        })

    realized = p.get("created_a_realization_of") or []
    if isinstance(realized, str):
        realized = [realized]
    documents = []
    for dref in realized:
        did = _uri_tail(dref)
        if did:
            # Infer a coarse doc type from the id prefix (TA=adopted text, PR=report,
            # AD/PA=opinion, AM=amendments, RR=report) — full titles are a later pass.
            documents.append({"doc_id": did})

    return {
        "reference": reference,
        "process_id": process_id,
        "title": _en_label(p.get("process_title")),
        "process_type": _uri_tail(p.get("process_type")),
        "current_stage": _uri_tail(p.get("current_stage")),
        "events": events,
        "documents": documents,
        "participation": p.get("had_participation") or [],
        "citation": f"data.europarl.europa.eu/procedures/{process_id}#procedure:{reference}",
    }
