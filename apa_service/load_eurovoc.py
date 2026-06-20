"""Load EuroVoc concept labels into the APA store so the granular vote subjects
(the numeric `eurovoc` ids in topics_json) become human-readable.

Run ONCE on a networked machine; it is idempotent and resumable.

    python -m apa_service.load_eurovoc                 # English (default)
    EUROVOC_LANG=it python -m apa_service.load_eurovoc # another language
    EUROVOC_SPARQL=<url> python -m apa_service.load_eurovoc

Source: the official EU Publications Office SPARQL endpoint (the canonical EuroVoc
thesaurus). One query, paginated. Labels land in the `eurovoc_terms` table and are
joined at read time by `/mep/{id}/work` and `/mep/{id}/intel`.

If the SPARQL endpoint is unreachable from your network, set EUROVOC_SPARQL to a
mirror, or import a EuroVoc SKOS export instead (the table schema is trivial:
concept_id, label, lang).
"""
from __future__ import annotations

import os
import sys
import time

import requests

from .db import connect, init_db

SPARQL_URL = os.getenv("EUROVOC_SPARQL", "http://publications.europa.eu/webapi/rdf/sparql")
LANG = os.getenv("EUROVOC_LANG", "en").lower()
SCHEME = os.getenv("EUROVOC_SCHEME", "http://eurovoc.europa.eu/100141")  # EuroVoc concept scheme
PAGE = int(os.getenv("EUROVOC_PAGE", "2000"))
TIMEOUT = float(os.getenv("EUROVOC_TIMEOUT", "90"))

_QUERY = """
PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
SELECT ?c ?label WHERE {{
  ?c skos:inScheme <{scheme}> ;
     skos:prefLabel ?label .
  FILTER(lang(?label) = "{lang}")
}}
ORDER BY ?c
LIMIT {limit} OFFSET {offset}
"""


def _tail(uri: str) -> str:
    """http://eurovoc.europa.eu/4697 -> 4697 ; .../c_e78f03db -> c_e78f03db"""
    return str(uri or "").rstrip("/").rsplit("/", 1)[-1]


def _fetch_page(offset: int) -> list[tuple[str, str]]:
    query = _QUERY.format(scheme=SCHEME, lang=LANG, limit=PAGE, offset=offset)
    resp = requests.get(
        SPARQL_URL,
        params={"query": query, "format": "application/sparql-results+json"},
        headers={"Accept": "application/sparql-results+json"},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    bindings = (resp.json().get("results") or {}).get("bindings") or []
    out: list[tuple[str, str]] = []
    for b in bindings:
        cid = _tail((b.get("c") or {}).get("value"))
        label = ((b.get("label") or {}).get("value") or "").strip()
        if cid and label:
            out.append((cid, label))
    return out


def main() -> int:
    conn = connect()
    init_db(conn)  # ensures eurovoc_terms exists
    total = 0
    offset = 0
    print(f"[eurovoc] loading '{LANG}' labels from {SPARQL_URL}")
    while True:
        try:
            page = _fetch_page(offset)
        except Exception as exc:  # noqa: BLE001
            print(f"[eurovoc] fetch failed at offset {offset}: {exc}", file=sys.stderr)
            if total == 0:
                return 1
            break
        if not page:
            break
        conn.executemany(
            "INSERT OR REPLACE INTO eurovoc_terms(concept_id, label, lang, updated_at) "
            "VALUES (?, ?, ?, datetime('now'))",
            [(cid, label, LANG) for cid, label in page],
        )
        conn.commit()
        total += len(page)
        print(f"[eurovoc] {total} concepts loaded…")
        if len(page) < PAGE:
            break
        offset += PAGE
        time.sleep(0.2)
    n = conn.execute("SELECT COUNT(*) FROM eurovoc_terms WHERE lang=?", (LANG,)).fetchone()[0]
    conn.close()
    print(f"[eurovoc] done: {n} '{LANG}' labels in store.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
