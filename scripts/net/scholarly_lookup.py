"""Networked engine: ask the public scholarly record directly (Crossref, doi.org, OpenAlex).

Deliberately OUTSIDE scripts/core: the core stays offline. No third-party relay sees the query;
only the public registries do. Never run it on a manuscript under review (mode "reviewer" is
refused, and the length limits stop anyone pasting manuscript text into a query).

Input (stdin JSON), by "op":
  verify_references  {"references": ["<DOI or full reference string>", ...]}
  search             {"query": "...", "kind": "any|review|meta_analysis|trial",
                      "year_from": 2015, "year_to": 2026, "sort": "relevance|newest|cited",
                      "limit": 20, "abstracts": false}
  saturation         {"query": "...", "year_from": 2010}
  snowball           {"doi": "10....", "direction": "references|citations", "limit": 20}
Optional: "mode"; environment variable OPENALEX_API_KEY (larger daily budget, never echoed).

A failed request is reported as a failure, never as "not found".
"""
import datetime
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.guard.egress_guard import EgressViolation  # noqa: E402
from scripts.lib import epistemic, json_io, provenance  # noqa: E402

MAX_QUERY, MAX_REFERENCE, MAX_BATCH, MAX_LIMIT = 300, 600, 100, 50
DOI = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.I)
DOI_PREFIX = re.compile(r"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)$", re.I)
KINDS = {
    "any": [],
    "review": ['title.search:"systematic review"|"scoping review"|"umbrella review"'
               '|"meta-analysis"|"meta analysis"'],
    "meta_analysis": ['title.search:"meta-analysis"|"meta analysis"'],
    "trial": ["title_and_abstract.search:randomized|randomised"],
}
SORTS = {"relevance": None, "newest": "publication_date:desc", "cited": "cited_by_count:desc"}
SELECT = ("id,doi,title,publication_year,type,is_retracted,cited_by_count,"
          "authorships,primary_location")


def fetch(url):
    """GET JSON. Returns None on 404; raises RuntimeError on any other failure."""
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "scholarly-lookup/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - fixed https hosts
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            reason, retry = f"HTTP {exc.code}", exc.code in (429, 500, 502, 503, 504)
        except (OSError, ValueError) as exc:
            reason, retry = type(exc).__name__, True
        if not retry or attempt == 2:
            break
        time.sleep(1)
    raise RuntimeError(f"{urllib.parse.urlsplit(url).hostname}: {reason}")


# --- reference verification ------------------------------------------------------------------

def tokens(text):
    text = unicodedata.normalize("NFKD", text or "").replace("ł", "l").replace("Ł", "L")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.findall(r"[^\W_]+", re.sub(r"<[^>]+>", " ", text))


def extract_doi(text):
    """First DOI in text, without trailing punctuation or an unbalanced closing bracket."""
    m = DOI.search(text)
    if not m:
        return None
    doi = m.group(0)
    while doi and (doi[-1] in ".,;:'" or (doi[-1] == ")" and doi.count(")") > doi.count("("))
                   or (doi[-1] == "]" and doi.count("]") > doi.count("["))):
        doi = doi[:-1]
    return doi.lower()


def record_from_crossref(msg):
    years = sorted({msg[k]["date-parts"][0][0]
                    for k in ("published-print", "published-online", "issued")
                    if (msg.get(k) or {}).get("date-parts", [[None]])[0][0]})
    authors = msg.get("author") or []
    notices = [{"type": u.get("type"), "doi": u.get("DOI"), "source": u.get("source")}
               for u in msg.get("updated-by") or []]
    return {
        "doi": msg.get("DOI", "").lower(),
        "title": " ".join((msg.get("title") or []) + (msg.get("subtitle") or [])),
        "authors": [" ".join(filter(None, (a.get("given"), a.get("family")))) or a.get("name")
                    for a in authors],
        "first_author_family": authors[0].get("family") if authors else None,
        "journal": (msg.get("container-title") or [None])[0],
        "years": years, "volume": msg.get("volume"), "issue": msg.get("issue"),
        "pages": msg.get("page"), "type": msg.get("type"), "notices": notices,
        "retracted": any(n["type"] in ("retraction", "removal", "withdrawal") for n in notices),
    }


def compare(citation, rec):
    """Compare a reference string with a record: title overlap + record fields not in it."""
    have = tokens(citation)
    bag = set(have)
    title = tokens(rec["title"].split(": ", 1)[-1] if rec["title"].upper().startswith("RETRACTED")
                   else rec["title"])
    overlap = sum(t in bag for t in title) / len(title) if title else 0.0
    absent = []
    if rec["years"] and not bag & {str(y) for y in rec["years"]}:
        absent.append("year")
    if rec["volume"] and not set(tokens(rec["volume"])) - {"volume", "vol"} <= bag:
        absent.append("volume")
    if rec["pages"] and tokens(rec["pages"])[:1] and tokens(rec["pages"])[0] not in bag:
        absent.append("first_page")
    if rec["first_author_family"] and not set(tokens(rec["first_author_family"])) <= bag:
        absent.append("first_author")
    return round(overlap, 2), absent


def crossref(path):
    return fetch("https://api.crossref.org/works" + path)


def verify_one(citation):
    citation = citation.strip()
    if not citation or len(citation) > MAX_REFERENCE:
        raise ValueError(f"each reference must have 1 to {MAX_REFERENCE} characters")
    out = {"citation": citation}
    doi = extract_doi(citation)
    if doi:
        out["lookup"] = "doi"
        found = crossref("/" + urllib.parse.quote(doi, safe=""))
        if found is None:
            agency = (fetch("https://doi.org/ra/" + urllib.parse.quote(doi, safe="/")) or [{}])[0]
            if agency.get("RA"):
                return {**out, "status": "registered_elsewhere", "agency": agency["RA"]}
            return {**out, "status": "doi_not_registered"}
        rec = record_from_crossref(found["message"])
        start = DOI.search(citation).start()
        rest = DOI_PREFIX.sub("", citation[:start]) + " " + citation[start + len(doi):]
        if len(tokens(rest)) < 4:      # a bare DOI: nothing to compare
            return {**out, "status": "found", "record": rec}
        overlap, absent = compare(rest, rec)
        status = "found" if overlap >= 0.6 else "doi_points_to_different_title"
    else:
        out["lookup"] = "bibliographic"
        q = urllib.parse.urlencode({"query.bibliographic": citation, "rows": 5})
        items = ((crossref("?" + q) or {}).get("message") or {}).get("items") or []
        scored = [(compare(citation, r), r) for r in map(record_from_crossref, items)]
        if not scored:
            return {**out, "status": "no_match"}
        (overlap, absent), rec = max(scored, key=lambda s: (s[0][0] >= 0.8, -len(s[0][1]), s[0][0]))
        status = "found" if overlap >= 0.8 else "possible_match" if overlap >= 0.5 else "no_match"
    if status == "found" and absent:
        status = "found_with_differences"
    return {**out, "status": status, "title_overlap": overlap,
            "record_fields_not_in_citation": absent, "record": rec}


def verify_references(req):
    refs = req["references"]
    if not isinstance(refs, list) or not 1 <= len(refs) <= MAX_BATCH:
        raise ValueError(f"references must be a list of 1 to {MAX_BATCH} strings")
    results = []
    for ref in refs:
        try:
            results.append(verify_one(ref))
        except RuntimeError as exc:
            results.append({"citation": ref, "status": "lookup_failed", "reason": str(exc)})
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    retracted = sum(bool(r.get("record", {}).get("retracted")) and r["status"].startswith("found")
                    for r in results)
    claim = (f"{len(results)} reference(s) checked: "
             + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
             + f"; retraction notice on {retracted}")
    return {"results": results, "counts": counts, "retracted": retracted, "caveats": [
        "An unmatched reference or unregistered DOI is a lead to check, not proof of fabrication.",
        "No retraction notice in Crossref is not proof that a paper is not retracted.",
        "A match shows that the work exists, not that it supports the citing sentence.",
    ]}, claim, "corroborated_inference", 0.9


# --- OpenAlex discovery ----------------------------------------------------------------------

def openalex(params, path="/works"):
    """Returns (response, public_url). The key goes only into the request, never the output."""
    url = "https://api.openalex.org" + path + "?" + urllib.parse.urlencode(params)
    key = os.environ.get("OPENALEX_API_KEY")
    return fetch(url + ("&" + urllib.parse.urlencode({"api_key": key}) if key else "")), url


def topic_filter(req):
    query = " ".join(str(req["query"]).split())
    if not query or len(query) > MAX_QUERY:
        raise ValueError(f"query must have 1 to {MAX_QUERY} characters")
    # , | : ! are OpenAlex filter syntax; Boolean AND / OR / NOT, quotes and brackets are kept
    filters = ["title_and_abstract.search:" + re.sub(r"[,|:!]", " ", query)]
    for key, op in (("year_from", ">"), ("year_to", "<")):
        if req.get(key) is not None:
            year = int(req[key]) + (-1 if op == ">" else 1)
            filters.append(f"publication_year:{op}{year}")
    return filters


def limit_of(req):
    limit = int(req.get("limit", 20))
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}")
    return limit


def paper(w):
    out = {
        "openalex_id": w["id"].rsplit("/", 1)[-1],
        "doi": (w.get("doi") or "").replace("https://doi.org/", "") or None,
        "title": w.get("title"), "year": w.get("publication_year"), "type": w.get("type"),
        "first_author": next((a["author"]["display_name"] for a in w.get("authorships") or []
                              if a.get("author")), None),
        "venue": ((w.get("primary_location") or {}).get("source") or {}).get("display_name"),
        "cited_by_count": w.get("cited_by_count"), "retracted": bool(w.get("is_retracted")),
    }
    if w.get("abstract_inverted_index"):
        words = sorted((p, t) for t, ps in w["abstract_inverted_index"].items() for p in ps)
        out["abstract"] = " ".join(t for _, t in words)
    return out


def listing(filters, limit, sort=None, abstracts=False):
    params = {"filter": ",".join(filters), "per-page": limit,
              "select": SELECT + (",abstract_inverted_index" if abstracts else "")}
    if sort:
        params["sort"] = sort
    resp, url = openalex(params)
    if resp is None:
        raise RuntimeError("api.openalex.org: HTTP 404")
    return {"total": resp["meta"]["count"], "results": [paper(w) for w in resp["results"]],
            "request_url": url}


def search(req):
    kind, sort = req.get("kind", "any"), req.get("sort", "relevance")
    if kind not in KINDS or sort not in SORTS:
        raise ValueError(f"kind must be one of {sorted(KINDS)}, sort one of {sorted(SORTS)}")
    data = listing(topic_filter(req) + KINDS[kind], limit_of(req), SORTS[sort],
                   bool(req.get("abstracts")))
    data["caveats"] = [
        "Leads from one index (OpenAlex); zero hits is not proof that no such paper exists.",
        "Unpublished reviews are not covered: check PROSPERO before you register or start one.",
    ] + ([f"kind={kind} filters on words, not on verified study design."] if kind != "any" else [])
    return (data, f"{data['total']} OpenAlex record(s) match the query (kind={kind})",
            "working_hypothesis", 0.6)


def saturation(req):
    resp, url = openalex({"filter": ",".join(topic_filter(req) + ["type:article|preprint"]),
                          "group_by": "publication_year"})
    if resp is None:
        raise RuntimeError("api.openalex.org: HTTP 404")
    counts = {g["key"]: g["count"] for g in sorted(resp["group_by"], key=lambda g: g["key"])}
    total = sum(counts.values())
    return {"counts_by_year": counts, "total": total, "request_url": url, "caveats": [
        "Counts follow the query wording; compare two or three phrasings before you conclude.",
        "The current year is incomplete.",
    ]}, f"{total} original record(s) match the query", "working_hypothesis", 0.5


def snowball(req):
    direction = req.get("direction", "references")
    if direction not in ("references", "citations"):
        raise ValueError("direction must be references or citations")
    doi = extract_doi(str(req["doi"]))
    if not doi:
        raise ValueError("doi is not a valid DOI")
    seed, _ = openalex({"select": "id,title"}, "/works/doi:" + urllib.parse.quote(doi, safe="/"))
    if seed is None:
        raise ValueError(f"{doi} is not in OpenAlex")
    wid = seed["id"].rsplit("/", 1)[-1]
    field = "cited_by" if direction == "references" else "cites"
    data = listing([f"{field}:{wid}"], limit_of(req), SORTS["cited"])
    data["seed"] = {"doi": doi, "title": seed.get("title")}
    data["caveats"] = ["Reference lists in OpenAlex can be incomplete."]
    return (data, f"{data['total']} {direction} of {doi} in OpenAlex", "working_hypothesis", 0.7)


OPS = {"verify_references": verify_references, "search": search,
       "saturation": saturation, "snowball": snowball}


def run(req):
    if req.get("mode") == "reviewer":
        raise EgressViolation("reviewer-mode forbids network lookups")
    if req.get("op") not in OPS:
        raise ValueError(f"op must be one of {sorted(OPS)}")
    data, claim, status, confidence = OPS[req["op"]](req)
    today = datetime.date.today().isoformat()
    rid = provenance.run_id(json.dumps({"req": req, "date": today}, sort_keys=True))
    return {"op": req["op"], "retrieved": today, **data, "finding": epistemic.make_finding(
        claim=claim, status=status, confidence=confidence,
        source=f"scripts/net/scholarly_lookup.py#run={rid}:{req['op']}")}


def main():
    try:
        json_io.emit(json_io.ok(run(json_io.read_input())))
    except Exception as exc:
        json_io.emit(json_io.error(str(exc)))


if __name__ == "__main__":
    main()
