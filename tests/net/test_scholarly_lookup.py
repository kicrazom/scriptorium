"""scholarly_lookup without the network: fetch is replaced by canned registry answers."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.net import scholarly_lookup as s

ROOT = Path(__file__).resolve().parents[2]
REC = {"DOI": "10.1000/ABC", "title": ["Holographic teaching of spirometry"],
       "author": [{"given": "Łucja", "family": "Żak"}], "volume": "Volume 7", "page": "11-19",
       "published-print": {"date-parts": [[2021, 1]]},
       "published-online": {"date-parts": [[2020, 12]]}}
GOOD = "Zak L. Holographic teaching of spirometry. J Test. 2021;7:11-19."


@pytest.fixture
def web(monkeypatch):
    """Route by URL fragment; an unexpected URL fails the test. Records every URL."""
    urls = []

    def install(routes):
        def fake(url):
            urls.append(url)
            for part, answer in routes.items():
                if part in url:
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
            raise AssertionError(f"unexpected URL {url}")
        monkeypatch.setattr(s, "fetch", fake)
        return urls
    return install


def check(ref):
    return s.run({"op": "verify_references", "references": [ref]})["results"][0]


def test_matching_reference(web):
    web({"works/10.1000": {"message": REC}})
    r = check(GOOD + " https://doi.org/10.1000/abc.")
    assert (r["status"], r["record"]["years"], r["record"]["retracted"]) == (
        "found", [2020, 2021], False)


def test_wrong_details_and_wrong_doi_are_separated(web):
    web({"works/10.1000": {"message": REC}})
    r = check(GOOD.replace("2021", "2015").replace("11-19", "99") + " doi:10.1000/abc")
    assert r["status"] == "found_with_differences"
    assert r["differs"] == ["year", "first_page"]
    assert check("Doe J. Asthma in elite swimmers revisited. 2021. doi:10.1000/abc"
                 )["status"] == "doi_points_to_different_title"


def test_unregistered_other_agency_and_failure_are_three_different_answers(web):
    web({"api.crossref": None, "doi.org/ra": [{"DOI": "x", "status": "DOI does not exist"}]})
    assert check("10.9999/none")["status"] == "doi_not_registered"
    web({"api.crossref": None, "doi.org/ra": [{"DOI": "x", "RA": "DataCite"}]})
    assert check("10.5281/zenodo.1")["agency"] == "DataCite"
    web({"api.crossref": RuntimeError("api.crossref.org: HTTP 503")})
    assert check("10.1000/abc")["status"] == "lookup_failed"


def test_retraction_is_reported(web):
    web({"works/": {"message": {**REC, "updated-by": [
        {"type": "retraction", "DOI": "10.1000/r", "source": "retraction-watch"}]}}})
    out = s.run({"op": "verify_references", "references": ["10.1000/abc"]})
    assert out["retracted"] == 1 and "retraction notice on 1" in out["finding"]["claim"]


def test_bibliographic_lookup(web):
    web({"query.bibliographic": {"message": {"items": [REC]}}})
    assert check(GOOD)["status"] == "found"
    assert check("Doe J. Asthma in swimmers. Chest 1999;1:1")["status"] == "no_match"


@pytest.mark.parametrize("text,doi", [
    ("(doi:10.1016/S0140-6736(97)11096-0).", "10.1016/s0140-6736(97)11096-0"),
    ("https://doi.org/10.1000/abc.", "10.1000/abc"), ("no doi", None),
    ("https://doi.org/10.1000/abc?token=DEMO#page", "10.1000/abc"),
    ("https://doi.org/10.1000/a%28b%29", "10.1000/a(b)"),
    ("10.1002/(SICI)1097-0142(19990101)85:1<1::AID-CNCR1>3.0.CO;2-A",
     "10.1002/(sici)1097-0142(19990101)85:1<1::aid-cncr1>3.0.co;2-a")])
def test_extract_doi(text, doi):
    assert s.split_doi(text)[0] == doi


WORK = {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1/a", "title": "T",
        "publication_year": 2024, "type": "review", "is_retracted": True, "cited_by_count": 3,
        "authorships": [], "primary_location": None,
        "abstract_inverted_index": {"b": [1], "a": [0, 2]}}


def test_search_builds_filter_and_cannot_be_injected(web, monkeypatch):
    monkeypatch.setenv("OPENALEX_API_KEY", "SECRET")
    urls = web({"openalex": {"meta": {"count": 1}, "results": [WORK]}})
    out = s.run({"op": "search", "query": "ar,is_retracted:false", "kind": "meta_analysis",
                 "year_from": 2020, "abstracts": True})
    assert "ar+is_retracted+false" in urls[0] and "publication_year%3A%3E2019" in urls[0]
    assert "SECRET" in urls[0] and "SECRET" not in json.dumps(out)
    assert out["results"][0]["abstract"] == "a b a" and out["results"][0]["retracted"]


def test_saturation_and_snowball(web):
    web({"group_by": {"meta": {"count": 9}, "group_by": [
        {"key": "2024", "count": 2}, {"key": None, "count": 1}, {"key": "2023", "count": 1}]}})
    out = s.run({"op": "saturation", "query": "x"})
    assert out["counts_by_year"] == {"2023": 1, "2024": 2}
    assert (out["total"], out["without_listed_year"]) == (9, 6)
    urls = web({"works/doi": {"id": "https://openalex.org/W9", "title": "Seed"},
                "cites": {"meta": {"count": 1}, "results": [WORK]}})
    assert s.run({"op": "snowball", "doi": "10.1000/a", "direction": "citations"})["total"] == 1
    assert re.search(r"cites%3AW9", urls[-1])


@pytest.mark.parametrize("req", [
    {"op": "search", "query": "x", "mode": "reviewer"}, {"op": "nope"},
    {"op": "search", "query": ""}, {"op": "search", "query": "x" * 301},
    {"op": "search", "query": "x", "limit": 51}, {"op": "search", "query": "x", "kind": "rct"},
    {"op": "verify_references", "references": []},
    {"op": "verify_references", "references": ["x" * 601]}, {"op": "snowball", "doi": "nope"}])
def test_bad_requests_never_reach_the_network(web, req):
    urls = web({})
    with pytest.raises(Exception):
        s.run(req)
    assert urls == []


def test_cli_error_envelope():
    p = subprocess.run([sys.executable, str(ROOT / "scripts/net/scholarly_lookup.py")],
                       input='{"op":"search","query":"x","mode":"reviewer"}',
                       capture_output=True, text=True)
    assert json.loads(p.stdout) == {"status": "error",
                                    "message": "reviewer-mode forbids network lookups"}


def test_offline_components_do_not_reference_the_networked_engine():
    for name in ("agents/peer-reviewer.md", "agents/statistician.md"):
        assert "scholarly_lookup" not in (ROOT / name).read_text()
    for path in (ROOT / "scripts" / "core").glob("*.py"):
        assert "scripts.net" not in path.read_text()


# --- regressions from the pre-release review of 1.4.0 -----------------------------------------

def test_title_free_citation_and_short_wrong_title(web):
    web({"works/": {"message": {**REC, "updated-by": [{"type": "retraction"}]}}})
    out = s.run({"op": "verify_references",
                 "references": ["Zak L et al. J Test. 2021;7:11-19. doi:10.1000/abc"]})
    assert out["results"][0]["status"] == "found_title_unconfirmed" and out["retracted"] == 1
    assert check("Cancer in children 10.1000/abc")["status"] == "doi_points_to_different_title"


def test_exact_title_beats_near_title_with_missing_metadata(web):
    near = {"DOI": "10.1/near", "title": ["Risk factors for adult asthma"]}
    exact = {"DOI": "10.1/exact", "title": ["Risk factors for childhood asthma"], "volume": "2",
             "issued": {"date-parts": [[2020]]}}
    web({"query.bibliographic": {"message": {"items": [near, exact]}}})
    r = check("A. Risk factors for childhood asthma. Med 2020;1:7.")
    assert (r["record"]["doi"], r["status"], r["differs"]) == (
        "10.1/exact", "found_with_differences", ["volume"])
    web({"query.bibliographic": {"message": {"items": [near]}}})
    assert check("A. Risk factors for childhood asthma. Med 2020;1:7.")["status"] == "possible_match"


@pytest.mark.parametrize("citation,rec,differs", [
    ("Doe J, " + GOOD, REC, ["first_author"]),
    (GOOD.replace("2021;7:11-19", "2021;11:7-9"), REC, ["volume", "first_page"]),
    (GOOD.replace("Zak L", "North Trial Group"),
     {**REC, "author": [{"name": "South Trial Group"}]}, ["first_author"]),
    (GOOD.replace("Zak L", "South Trial Group"),
     {**REC, "author": [{"name": "South Trial Group"}]}, None)])
def test_fields_are_compared_by_position(web, citation, rec, differs):
    web({"works/": {"message": rec}})
    r = check(citation + " doi:10.1000/abc")
    assert r["differs"] == (differs or [])
    assert r["status"] == ("found_with_differences" if differs else "found")


@pytest.mark.parametrize("routes,ref", [
    ({"api.crossref": None, "doi.org/ra": []}, "10.1000/abc"),
    ({"api.crossref": None, "doi.org/ra": [{"RA": "Crossref"}]}, "10.1000/abc"),
    ({"query.bibliographic": None}, GOOD)])
def test_unclear_registry_answer_is_not_a_negative_verdict(web, routes, ref):
    web(routes)
    out = s.run({"op": "verify_references", "references": [ref]})
    assert out["results"][0]["status"] == "lookup_failed"
    assert out["checked"] == 0 and out["finding"]["confidence"] == 0


def test_redirect_to_another_host_is_refused():
    h = s.SameHostRedirect()
    req = s.urllib.request.Request("https://api.openalex.org/works?api_key=DEMO")
    for target in ("https://mirror.invalid/works?api_key=DEMO", "http://api.openalex.org/works"):
        with pytest.raises(RuntimeError):
            h.redirect_request(req, None, 302, "", {}, target)
    assert h.redirect_request(req, None, 302, "", {}, "https://api.openalex.org/W1")


@pytest.mark.parametrize("req", [
    {"op": "verify_references", "references": ["10.1000/abc", "x" * 601]},
    {"op": "snowball", "doi": "10.1000/abc", "limit": 51},
    {"op": "snowball", "doi": "10.1000/" + "a" * 700},
    {"op": "search", "query": "x", "mode": "reviewer "},
    {"op": "search", "query": "x", "mode": "review"}])
def test_whole_request_is_validated_before_the_first_call(web, req):
    urls = web({"": {}})
    with pytest.raises(Exception):
        s.run(req)
    assert urls == []


@pytest.mark.parametrize("broken", [
    {"issued": {"date-parts": [[]]}}, {"issued": {"date-parts": None}}, {"DOI": None},
    {"author": [None]}, {"title": None}, {"title": [None]}, {"updated-by": None}])
def test_null_metadata_does_not_crash(web, broken):
    web({"query.bibliographic": {"message": {"items": [{**REC, **broken}, REC]}}})
    assert check(GOOD)["status"] == "found"
    web({"openalex": {"meta": {"count": 1},
                      "results": [{**WORK, "authorships": [{"author": {"id": "A1"}}, {}]}]}})
    assert s.run({"op": "search", "query": "x"})["results"][0]["first_author"] is None


def test_seed_id_cannot_inject_a_filter(web):
    urls = web({"works/doi": {"id": "https://openalex.org/W123,is_retracted:true"}})
    with pytest.raises(RuntimeError):
        s.run({"op": "snowball", "doi": "10.1000/a"})
    assert len(urls) == 1
