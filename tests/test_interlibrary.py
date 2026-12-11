from math import ceil
from threading import Event, Lock, Thread
from time import perf_counter
from unittest import TestCase

from app.domain.contracts import POLICY
from app.domain.engine import evaluate
from app.domain.workflow import apply
from tests.support import CatalogCase, VIEWER

ACTOR = {"actor": "interlibrary-cataloger", "role": "publisher", "generation": 1}

FEN_DOI = "10.8811/ib.100"
PAGES = "18.1:R7"


def paper(pid, doi, title):
    return {"kind": "article", "revision": 1, "state": "active", "year": 2026, "issue": "18.1",
            "id": pid, "doi": doi, "title": title, "keywords": [], "authors": ["Ilda"], "notices": []}


# One paper titled with fen, two titled with marl; each term occurs once per title.
FEN = paper("FEN-100", FEN_DOI, "Fen transects of the upper marsh")
MARLS = [paper("MARL-110", "10.8811/ib.110", "Marl benches of the lower marsh"),
         paper("MARL-120", "10.8811/ib.120", "Marl pools of the lower marsh")]
ISSUE = [FEN, *MARLS]
SUBJECT = {"text": "fen marl"}
BY_DOI = {"text": f"doi:{FEN_DOI}"}


def card(number):
    # A branch holding card: own card number, title/authors/DOI copied from the original.
    return {**FEN, "id": f"CARD-{number:03d}"}


def retracted(records, notice_id="NT-900"):
    release = apply("publish_editorial_notice",
                    {"article": "FEN-100", "revision": 1, "notice_id": notice_id,
                     "notice_type": "retraction", "location": PAGES,
                     "explanation": "Withdrawn after data review"}, records, POLICY, ACTOR)
    merged = {row["id"]: row for row in records}
    merged.update({row["id"]: row for row in release["changes"]})
    return list(merged.values())


class InterlibraryTests(TestCase):
    def test_rarer_term_leads_subject_results(self):
        items = evaluate(SUBJECT, ISSUE, POLICY, ACTOR)["items"]
        self.assertEqual([row["id"] for row in items], ["FEN-100", "MARL-110", "MARL-120"])

    def test_holding_cards_leave_first_result_and_entry_count_unchanged(self):
        items = evaluate(SUBJECT, [*ISSUE, *[card(number) for number in range(4)]], POLICY, ACTOR)["items"]
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["id"], "FEN-100")
        self.assertEqual(sum(row["doi"] == FEN_DOI for row in items), 1)

    def test_same_title_with_distinct_dois_counts_as_distinct_papers(self):
        twins = [paper(f"FEN-{200 + number}", f"10.8811/ib.{200 + number}", FEN["title"])
                 for number in range(4)]
        items = evaluate(SUBJECT, [*ISSUE, *twins], POLICY, ACTOR)["items"]
        self.assertEqual(len(items), 7)
        self.assertEqual(items[0]["id"], "MARL-110")

    def test_doi_query_collapses_cards_to_one_citable_entry(self):
        items = evaluate(BY_DOI, [*ISSUE, *[card(number) for number in range(4)]], POLICY, ACTOR)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["doi"], FEN_DOI)
        self.assertEqual(items[0]["editorial_status"], "active")

    def test_doi_query_after_retraction_returns_only_current_notice(self):
        records = retracted([*ISSUE, *[card(number) for number in range(4)]])
        items = evaluate(BY_DOI, records, POLICY, ACTOR)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "NT-900")
        self.assertEqual(items[0]["location"], PAGES)
        self.assertEqual(items[0]["editorial_status"], "retracted")
        self.assertEqual(items[0]["doi"], FEN_DOI)

    def test_both_groups_read_the_same_first_result_with_explicit_status(self):
        records = retracted([*ISSUE, *[card(number) for number in range(4)]])
        checking = evaluate(SUBJECT, records, POLICY, {**ACTOR, "actor": "checking-group"})
        selecting = evaluate(SUBJECT, records, POLICY, {**ACTOR, "actor": "selection-group"})
        first = checking["items"][0]
        self.assertEqual(first, selecting["items"][0])
        self.assertEqual(first["id"], "NT-900")
        self.assertEqual(first["editorial_status"], "retracted")
        self.assertEqual(first["location"], PAGES)
        self.assertEqual([row["editorial_status"] for row in checking["items"][1:]], ["active", "active"])

    def test_late_branch_card_after_retraction_stays_uncitable(self):
        records = retracted(ISSUE)
        late = card(999)  # resynced old card: still active, revision 1
        items = evaluate(SUBJECT, [*records, late], POLICY, ACTOR)["items"]
        self.assertEqual(items[0]["id"], "NT-900")
        self.assertFalse([row for row in items
                          if row.get("doi") == FEN_DOI and row["editorial_status"] == "active"])
        doi_items = evaluate(BY_DOI, [*records, late], POLICY, ACTOR)["items"]
        self.assertEqual(len(doi_items), 1)
        self.assertEqual(doi_items[0]["editorial_status"], "retracted")


class InterlibraryLoadTests(CatalogCase):
    def test_mixed_queries_stay_consistent_while_retraction_publishes(self):
        self.seed()
        cards = [card(number) for number in range(256)]
        self.edit("ingest", {"events": [{"id": row["id"], "sequence": 1, "record": row}
                                        for row in [*ISSUE, *cards]]}, "issue-cards")
        generation = self.edit("publish", {"expected_generation": 1, "revision": 1}, "issue")["generation"]

        queries = [SUBJECT, BY_DOI]
        lock = Lock()
        timings, outcomes = [], []
        ready, go = [Event() for _ in range(4)], Event()

        def cataloger(number):
            local = []
            for turn in range(10):
                if turn == 5:
                    ready[number].set()
                    go.wait(5)
                started = perf_counter()
                result = self.catalog.search(VIEWER, queries[turn % 2])
                local.append((perf_counter() - started, result))
            with lock:
                timings.extend(elapsed for elapsed, _ in local)
                outcomes.extend(result for _, result in local)

        threads = [Thread(target=cataloger, args=(number,)) for number in range(4)]
        for thread in threads:
            thread.start()
        for event in ready:
            self.assertTrue(event.wait(5))
        retraction = self.edit("operate", {
            "command": "publish_editorial_notice",
            "payload": {"article": "FEN-100", "revision": 1, "notice_id": "NT-900",
                        "notice_type": "retraction", "location": PAGES,
                        "explanation": "Withdrawn after data review"},
            "expected_generation": generation}, "retract-fen")
        go.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(outcomes), 40)

        ordered = sorted(timings)
        p95 = ordered[ceil(0.95 * len(ordered)) - 1]
        self.assertLess(p95, 0.120, f"p95 lookup latency {p95 * 1000:.1f} ms exceeds 120 ms")

        generations = set()
        for result in outcomes:
            generations.add(result["generation"])
            fen_entries = [row for row in result["items"] if row.get("doi") == FEN_DOI]
            self.assertEqual(len(fen_entries), 1)
            if result["generation"] < retraction["generation"]:
                self.assertEqual(fen_entries[0]["editorial_status"], "active")
            else:
                self.assertEqual(fen_entries[0]["id"], "NT-900")
                self.assertEqual(fen_entries[0]["editorial_status"], "retracted")
                self.assertEqual(fen_entries[0]["location"], PAGES)
        self.assertEqual(generations, {generation, retraction["generation"]})
