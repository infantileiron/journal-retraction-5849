from collections import Counter

from .editorial import canonical, cite, normalize_doi, notice_chain, paper_key, phrase, weighted_terms, words


def evaluate(query, records, policy, context):
    text = phrase(query.get("text", ""))
    terms = set(words(text))
    if not terms:
        return {"items": [], "status": "enter_title_or_doi"}
    year = query.get("year")
    if year is not None and (type(year) is not int or not 1850 <= year <= policy["year_before"]):
        raise ValueError("invalid issue year")
    author = phrase(query["author"]) if "author" in query else None
    reference = query.get("citation")
    if reference is not None and (not isinstance(reference, str) or len(reference) > 80):
        raise ValueError("invalid editorial citation")
    doi = normalize_doi(text)
    by_id = {row["id"]: row for row in records}
    ranks, damaged = [], 0
    valid = []
    for row in records:
        if row.get("kind") != "article" or (year is not None and row.get("year") != year):
            continue
        try:
            authors = row["authors"]
            if not isinstance(authors, list) or author is not None and author not in {phrase(name) for name in authors}:
                continue
            terms_now = weighted_terms(row)
            notice = notice_chain(row, by_id)
            if row["state"] == "retracted" and (not notice or notice["notice_type"] != "retraction"):
                raise ValueError("retracted article has no notice")
        except (KeyError, ValueError, TypeError):
            damaged += 1
            continue
        valid.append((row, notice, terms_now))
    # Holding cards from branch libraries share the original DOI: one paper keeps
    # a single result entry and counts once toward term rarity, however many cards
    # were filed. Distinct DOIs are distinct papers and each takes its own entry.
    groups = {}
    for entry in valid:
        groups.setdefault(paper_key(entry[0]), []).append(entry)
    active = [canonical(entries) for entries in groups.values()]
    document_frequency = Counter()
    for row, notice, terms_now in active:
        document_frequency.update(terms_now.keys())
    for row, notice, terms_now in active:
        record_doi = row.get("doi")
        exact = text in (row["id"].casefold(), notice["id"].casefold() if notice else "") or (
            doi is not None and isinstance(record_doi, str) and record_doi.casefold() == doi.casefold())
        matched = terms & terms_now.keys()
        if not exact and (doi or len(matched) < policy["minimum_hits"]):
            continue
        output = cite(row, notice if row["state"] == "retracted" or notice and (text == notice["id"].casefold() or reference) else None)
        if reference and output.get("citation") != reference:
            continue
        score = sum((min(terms_now[term], 3) + len(active)) / (1 + document_frequency[term]) for term in matched)
        output["matches"] = sorted(matched)
        if notice and "citation" not in output:
            output["current_notice"] = notice["id"]
        ranks.append((not bool(exact), -score, row["id"], output))
    items = [entry[3] for entry in sorted(ranks)[:policy["max_results"]]]
    return {"items": items, "status": "found" if items else "no_current_reference", "quarantined": damaged}
