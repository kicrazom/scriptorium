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
# Old Wiley (SICI) DOIs contain < and >; no other DOI in practice does.
DOI = re.compile(r"10\.\d{4,9}/(?:\(SICI\)\S+|[^\s\"<>]+)", re.I)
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


class SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within the same https host: the URL can hold the query and key."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (new.scheme, new.netloc) != ("https", old.netloc):
            raise RuntimeError(f"{old.hostname}: redirect to another host refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(SameHostRedirect)


def fetch(url):
    """GET JSON. Returns None on 404; raises RuntimeError on any other failure."""
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "scholarly-lookup/1.0"})
            with OPENER.open(req, timeout=20) as resp:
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


def split_doi(text):
    """(first DOI or None, text without it). Handles resolver URLs and trailing punctuation."""
    m = DOI.search(text) or DOI.search(urllib.parse.unquote(text))
    if not m:
        return None, text
    if m.group(0) not in text:
        text = urllib.parse.unquote(text)
    before, doi, after = text[:m.start()], m.group(0), text[m.end():]
    if re.search(r"doi\.org/$", before, re.I):      # a URL: drop query and fragment, decode once
        doi = urllib.parse.unquote(re.split(r"[?#]", doi)[0])
    while doi and (doi[-1] in ".,;:'" or (doi[-1] == ")" and doi.count(")") > doi.count("("))
                   or (doi[-1] == "]" and doi.count("]") > doi.count("["))):
        doi = doi[:-1]
    return doi.lower(), DOI_PREFIX.sub("", before) + " " + after


def _dicts(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _strings(value):
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _year(date):
    try:
        return int(date["date-parts"][0][0])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def record_from_crossref(msg):
    """Flatten a Crossref work. Every field is optional in practice, so none is assumed."""
    names = [{"family": a.get("family") or a.get("name"),
              "full": " ".join(filter(None, (a.get("given"), a.get("family")))) or a.get("name")}
             for a in _dicts(msg.get("author"))]
    notices = [{"type": u.get("type"), "doi": u.get("DOI"), "source": u.get("source")}
               for u in _dicts(msg.get("updated-by"))]
    main = " ".join(_strings(msg.get("title")))
    return {
        "doi": (msg.get("DOI") or "").lower() or None,
        "title": " ".join([main, *_strings(msg.get("subtitle"))]).strip(), "main_title": main,
        "authors": [n["full"] for n in names if n["full"]],
        "first_author_family": names[0]["family"] if names else None,
        "journal": next(iter(_strings(msg.get("container-title"))), None),
        "years": sorted({y for k in ("published-print", "published-online", "issued")
                         if (y := _year(msg.get(k)))}),
        "volume": msg.get("volume"), "issue": msg.get("issue"),
        "pages": msg.get("page") or msg.get("article-number"),
        "type": msg.get("type"), "notices": notices,
        "retracted": any(n["type"] in ("retraction", "removal", "withdrawal") for n in notices),
    }


# year;volume(issue):page | volume(issue), page-page | vol. 7 ... pp. 11
LOCATORS = [
    re.compile(r";\s*(\w+)\s*(?:\([^)]*\))?\s*(?:suppl[^:]*)?:\s*([a-z]*\d+)", re.I),
    re.compile(r",\s*(\d+)\s*(?:\([^)]*\))?,\s*(?:pp?\.?\s*)?([a-z]*\d+)\s*[-–]", re.I),
    re.compile(r"\bvol(?:ume)?\.?\s*(\d+).*?\bpp?\.?\s*([a-z]*\d+)", re.I),
]


def compare(citation, rec):
    """Compare a reference string with a record.

    Returns {overlap, differs, confirmed, unchecked}. Volume and first page are compared by
    position when the citation style can be parsed; a value that is only present somewhere in
    the text is "unchecked", not confirmed.
    """
    citation = re.sub(r"^\s*(?:\[\d+\]|\d+[.)])\s*", "", citation)
    words = tokens(citation)
    bag = set(words)
    out = {"overlap": 0.0, "differs": [], "confirmed": [], "unchecked": []}

    def overlap(title):
        want = tokens(re.sub(r"^\s*RETRACTED(?: ARTICLE)?:\s*", "", title, flags=re.I))
        return sum(w in bag for w in want) / len(want) if want else 0.0

    out["overlap"] = round(max(overlap(rec["title"]), overlap(rec["main_title"])), 2)

    family = tokens(rec["first_author_family"])
    if family:      # the first author must open the reference
        lead = tokens(re.split(r"[,;&]|\band\b|\bet al\b", citation, maxsplit=1)[0])
        ok = set(family) <= set(lead[:len(family) + 4])
        out["confirmed" if ok else "differs"].append("first_author")
    if rec["years"]:
        ok = bag & {str(y) for y in rec["years"]}
        out["confirmed" if ok else "differs"].append("year")

    hit = next((m for m in (p.search(citation) for p in LOCATORS) if m), None)
    volume = [w for w in tokens(str(rec["volume"] or "")) if w not in ("volume", "vol")]
    page = tokens(str(rec["pages"] or ""))[:1]
    for name, want, group in (("volume", volume, 1), ("first_page", page, 2)):
        if not want:
            continue
        if hit:
            ok = tokens(hit.group(group)) == want
            out["confirmed" if ok else "differs"].append(name)
        else:
            out["unchecked" if set(want) <= bag else "differs"].append(name)
    return out


def crossref(path):
    return fetch("https://api.crossref.org/works" + path)


def verdict(out, status, cmp, rec):
    rec = {k: v for k, v in rec.items() if k != "main_title"}
    if cmp is None:
        return {**out, "status": status, "record": rec}
    if status == "found" and cmp["differs"]:
        status = "found_with_differences"
    return {**out, "status": status, "title_overlap": cmp["overlap"], "differs": cmp["differs"],
            "unchecked": cmp["unchecked"], "record": rec}


def verify_doi(out, doi, rest):
    found = crossref("/" + urllib.parse.quote(doi, safe=""))
    if found is None:
        reply = _dicts(fetch("https://doi.org/ra/" + urllib.parse.quote(doi, safe="/")))
        reply = reply[0] if reply else {}
        if reply.get("RA") and reply["RA"] != "Crossref":
            return {**out, "status": "registered_elsewhere", "agency": reply["RA"]}
        if reply.get("status") in ("DOI does not exist", "Invalid DOI"):
            return {**out, "status": "doi_not_registered"}
        raise RuntimeError("Crossref has no record and doi.org gave no clear answer")
    if not isinstance(found.get("message"), dict):
        raise RuntimeError("api.crossref.org: unexpected answer")
    rec = record_from_crossref(found["message"])
    if not tokens(rest):      # a bare DOI: nothing to compare
        return verdict(out, "found", None, rec)
    cmp = compare(rest, rec)
    if cmp["overlap"] >= 0.6:
        if cmp["overlap"] < 0.9:
            cmp["differs"].insert(0, "title")
        return verdict(out, "found", cmp, rec)
    # Author and year agree but the title does not: a style without titles, or a wrong DOI
    # for the same group. A person has to look.
    agree = {"first_author", "year"} <= set(cmp["confirmed"])
    return verdict(out, "found_title_unconfirmed" if agree else "doi_points_to_different_title",
                   cmp, rec)


def verify_text(out, citation):
    q = urllib.parse.urlencode({"query.bibliographic": citation, "rows": 5})
    reply = crossref("?" + q)
    items = ((reply or {}).get("message") or {}).get("items")
    if not isinstance(items, list):
        raise RuntimeError("api.crossref.org: unexpected answer")
    scored = [(compare(citation, r), r) for r in map(record_from_crossref, _dicts(items))]
    if not scored:
        return {**out, "status": "no_match"}
    cmp, rec = max(scored, key=lambda s: (s[0]["overlap"], len(s[0]["confirmed"]),
                                          -len(s[0]["differs"]), len(tokens(s[1]["title"]))))
    if cmp["overlap"] >= 0.9 and cmp["confirmed"] and len(tokens(rec["title"])) >= 3:
        return verdict(out, "found", cmp, rec)
    return verdict(out, "possible_match" if cmp["overlap"] >= 0.5 else "no_match", cmp, rec)


def verify_references(req):
    refs = req["references"]
    if not isinstance(refs, list) or not 1 <= len(refs) <= MAX_BATCH:
        raise ValueError(f"references must be a list of 1 to {MAX_BATCH} strings")
    if not all(isinstance(r, str) and r.strip() and len(r) <= MAX_REFERENCE for r in refs):
        raise ValueError(f"each reference must be a string of 1 to {MAX_REFERENCE} characters")
    results = []
    for ref in (r.strip() for r in refs):      # all input is valid before the first request
        doi, rest = split_doi(ref)
        out = {"citation": ref, "lookup": "doi" if doi else "bibliographic"}
        try:
            results.append(verify_doi(out, doi, rest) if doi else verify_text(out, ref))
        except RuntimeError as exc:
            results.append({**out, "status": "lookup_failed", "reason": str(exc)})
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    failed = counts.get("lookup_failed", 0)
    checked = len(results) - failed
    # A resolved DOI counts whatever the title says: the citation does point to that paper.
    retracted = sum(r.get("record", {}).get("retracted", False)
                    and (r["lookup"] == "doi" or r["status"].startswith("found"))
                    for r in results)
    claim = (f"{checked} of {len(results)} reference(s) checked"
             + (f", {failed} lookup(s) failed" if failed else "") + ": "
             + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
             + f"; retraction notice on {retracted}")
    return ({"results": results, "counts": counts, "checked": checked, "retracted": retracted,
             "caveats": [
                 "An unmatched reference or unregistered DOI is a lead to check, "
                 "not proof of fabrication.",
                 "No retraction notice in Crossref is not proof that a paper is not retracted.",
                 "A match shows that the work exists, not that it supports the citing sentence.",
             ]}, claim, "corroborated_inference" if checked else "speculative_hypothesis",
            round(0.9 * checked / len(results), 2))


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
        "openalex_id": (w.get("id") or "").rsplit("/", 1)[-1] or None,
        "doi": (w.get("doi") or "").replace("https://doi.org/", "") or None,
        "title": w.get("title"), "year": w.get("publication_year"), "type": w.get("type"),
        "first_author": next(((a.get("author") or {}).get("display_name")
                              for a in _dicts(w.get("authorships"))), None),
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
    counts = {str(g["key"]): g["count"] for g in _dicts(resp["group_by"]) if g.get("key")}
    counts = dict(sorted(counts.items()))
    total = max(resp["meta"]["count"], sum(counts.values()))
    return {"counts_by_year": counts, "total": total,
            "without_listed_year": total - sum(counts.values()), "request_url": url, "caveats": [
        "Counts follow the query wording; compare two or three phrasings before you conclude.",
        "The current year is incomplete.",
    ]}, f"{total} original record(s) match the query", "working_hypothesis", 0.5


def snowball(req):
    direction = req.get("direction", "references")
    if direction not in ("references", "citations"):
        raise ValueError("direction must be references or citations")
    limit = limit_of(req)
    doi = split_doi(str(req["doi"]))[0]
    if not doi or len(doi) > MAX_QUERY:
        raise ValueError("doi is not a valid DOI")
    seed, _ = openalex({"select": "id,title"}, "/works/doi:" + urllib.parse.quote(doi, safe="/"))
    if seed is None:
        raise ValueError(f"{doi} is not in OpenAlex")
    wid = str(seed.get("id")).rsplit("/", 1)[-1]
    if not re.fullmatch(r"W\d+", wid):
        raise RuntimeError("api.openalex.org: unexpected work id")
    field = "cited_by" if direction == "references" else "cites"
    data = listing([f"{field}:{wid}"], limit, SORTS["cited"])
    data["seed"] = {"doi": doi, "title": seed.get("title")}
    data["caveats"] = ["Reference lists in OpenAlex can be incomplete."]
    return (data, f"{data['total']} {direction} of {doi} in OpenAlex", "working_hypothesis", 0.7)


OPS = {"verify_references": verify_references, "search": search,
       "saturation": saturation, "snowball": snowball}


def run(req):
    mode = str(req.get("mode", "author")).strip().lower()
    if mode == "reviewer":
        raise EgressViolation("reviewer-mode forbids network lookups")
    if mode != "author":
        raise ValueError("mode must be author or reviewer")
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
