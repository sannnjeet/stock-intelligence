"""The six things the local model may help with (spec section 25).

Every task has the same shape:

1. **select** cases the deterministic pipeline could not settle - never every
   article. Most come straight from ``review_queue``, where the pipeline
   already parks what it was unsure of;
2. **re-check deterministically** where that can settle it without a model;
3. **ask**, with the answer constrained to options the pipeline produced;
4. **judge** the answer with :mod:`backend.local_ai.guards`;
5. **apply** only what passed, recording the previous values so it can be
   reverted - or record it as a suggestion.

The model never touches a confirmation status, a timestamp, a price or a
financial value, and never replaces a source's own text.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterator

from backend.categorization.keywords import KeywordClassifier
from backend.database.base import Database
from backend.local_ai import guards
from backend.ranking.importance import event_type_display
from backend.utils.timeutils import now_utc, to_db

#: Longest text of any one source passed to the model.
SOURCE_CHARS = 600


def _hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _trim(text: str | None, limit: int = SOURCE_CHARS) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(slots=True)
class Case:
    """One thing to ask about."""

    subject_type: str
    subject_id: int
    prompt: str
    data: dict[str, Any] = field(default_factory=dict)
    input_hash: str = ""


@dataclass(slots=True)
class Verdict:
    """What the guards made of an answer."""

    #: apply | suggest | reject | no_change | resolved_without_model
    outcome: str
    reason: str
    payload: dict[str, Any] = field(default_factory=dict)


class Task:
    """Base class. Subclasses fill in the five steps."""

    name = ""
    prompt_version = "1"
    system = ""
    max_tokens = 300

    def __init__(self, db: Database, settings) -> None:
        self.db = db
        self.settings = settings

    # 1 --------------------------------------------------------------------
    def cases(self) -> Iterator[Case]:
        raise NotImplementedError

    # 2 --------------------------------------------------------------------
    def precheck(self, case: Case) -> Verdict | None:
        """Settle ``case`` without the model, or return ``None``."""
        return None

    # 4 --------------------------------------------------------------------
    def judge(self, case: Case, answer: dict[str, Any]) -> Verdict:
        raise NotImplementedError

    # 5 --------------------------------------------------------------------
    def apply(self, case: Case, verdict: Verdict) -> tuple[dict, dict]:
        """Make the change. Returns ``(previous, applied)`` for the record."""
        return {}, {}

    def revert(self, decision: dict[str, Any]) -> None:
        """Undo :meth:`apply` from the recorded previous values."""

    # helpers --------------------------------------------------------------
    def _decided(self, subject_type: str, since_column: str | None = None) -> str:
        """SQL: this subject already has a non-error decision for this task.

        With ``since_column``, only a decision made after that column's time
        counts - so an event that has gained sources since is asked again.
        Three errors in a row also count, so a case that always fails does
        not use up every run's budget.
        """
        newer = f"AND d.created_at >= {since_column}" if since_column else ""
        return f"""
            (EXISTS (SELECT 1 FROM ai_decisions d
                     WHERE d.task = '{self.name}' AND d.subject_type = '{subject_type}'
                       AND d.subject_id = {{id}} AND d.outcome != 'error' {newer})
             OR (SELECT COUNT(*) FROM ai_decisions d
                 WHERE d.task = '{self.name}' AND d.subject_type = '{subject_type}'
                   AND d.subject_id = {{id}} AND d.outcome = 'error') >= 3)
        """

    def _resolve_review_item(self, item_id: int, resolution: str, state: str = "resolved") -> None:
        self.db.execute(
            "UPDATE review_queue SET state = ?, resolved_at = ?, resolution = ? WHERE id = ?",
            [state, to_db(now_utc()), resolution, item_id],
        )


# --------------------------------------------------------------------------- #
# 1. ambiguous categorization
# --------------------------------------------------------------------------- #

class AmbiguousCategorization(Task):
    """Break a tie the keyword classifier found - among its own options."""

    name = "ambiguous_categorization"
    system = (
        "You classify Indian stock-market news items. You are given one item and "
        "a closed list of event types. Choose the one that describes what the item "
        "reports, or \"none\" if none of them does. A citation of a regulation "
        "(\"under Regulation 30 of SEBI ...\") is not the event. Reply only with JSON: "
        "{\"event_type\": \"<one of the listed codes or none>\", \"reason\": \"<one short sentence>\"}."
    )

    def __init__(self, db, settings) -> None:
        super().__init__(db, settings)
        self.classifier = KeywordClassifier.from_database(db)

    def cases(self) -> Iterator[Case]:
        decided = self._decided("review_item").replace("{id}", "q.id")
        rows = self.db.query(
            f"""
            SELECT q.id, q.article_id, a.original_headline, a.summary, a.body,
                   a.event_type, a.category, a.sentiment, a.raw_metadata_json
            FROM review_queue q JOIN articles a ON a.id = q.article_id
            WHERE q.kind = 'ambiguous_category' AND q.state = 'open'
              AND NOT {decided}
            ORDER BY q.id DESC
            """
        )
        for row in rows:
            meta = {}
            try:
                meta = json.loads(row["raw_metadata_json"] or "{}") or {}
            except ValueError:
                pass
            announcement = meta.get("announcement") if isinstance(meta, dict) else None
            fresh = self.classifier.classify_item(
                row["original_headline"], row["summary"], row["body"],
                exchange_category=announcement.get("category") if isinstance(announcement, dict) else None,
                is_filing=isinstance(announcement, dict),
            )
            options: list[str] = []
            if fresh.event_type is not None:
                options.append(fresh.event_type.value)
            options += [code for code, _ in (fresh.alternatives or [])[:3] if code not in options]
            listed = "\n".join(
                f"- {code}: {event_type_display(code)}" for code in options
            )
            prompt = (
                f"Item:\n{_trim(row['original_headline'], 300)}\n"
                + (f"{_trim(row['summary'], 400)}\n" if row["summary"] else "")
                + f"\nEvent types:\n{listed}\n- none: none of these"
            )
            yield Case(
                subject_type="review_item",
                subject_id=int(row["id"]),
                prompt=prompt,
                data={
                    "article_id": int(row["article_id"]),
                    "options": options,
                    "ambiguous_now": bool(fresh.ambiguous),
                    "fresh_type": fresh.event_type.value if fresh.event_type else None,
                    "stored": {
                        "event_type": row["event_type"],
                        "category": row["category"],
                        "sentiment": row["sentiment"],
                    },
                    "headline": row["original_headline"],
                },
            )

    def precheck(self, case: Case) -> Verdict | None:
        # The queue item was written by an earlier classifier. If today's
        # classifier (citation stripping included) no longer finds a tie,
        # there is nothing for a model to break.
        if not case.data["ambiguous_now"] or len(case.data["options"]) < 2:
            return Verdict(
                "resolved_without_model",
                f"no longer ambiguous: the keyword classifier now gives "
                f"{case.data['fresh_type'] or 'no event type'}",
            )
        return None

    def judge(self, case: Case, answer: dict[str, Any]) -> Verdict:
        choice = str(answer.get("event_type") or "").strip().lower()
        reason = str(answer.get("reason") or "").strip()[:300]
        if choice not in case.data["options"] and choice != "none":
            return Verdict(
                "reject",
                f"answered {choice!r}, which is not one of the offered options "
                f"{case.data['options'] + ['none']}",
            )
        chosen = None if choice == "none" else choice
        if chosen == case.data["stored"]["event_type"]:
            return Verdict("no_change", f"agreed with the classifier's choice: {reason}", {"event_type": chosen})
        return Verdict("apply", reason or "no reason given", {"event_type": chosen})

    def apply(self, case: Case, verdict: Verdict) -> tuple[dict, dict]:
        chosen = verdict.payload["event_type"]
        article_id = case.data["article_id"]
        before = case.data["stored"]
        if chosen:
            stated = self.classifier.from_event_type(chosen, text=case.data["headline"] or "")
            category = stated.category.value if stated and stated.category else None
            sentiment = stated.sentiment.value if stated and stated.sentiment else before["sentiment"]
        else:
            category, sentiment = None, before["sentiment"]
        after = {"event_type": chosen, "category": category, "sentiment": sentiment}

        self.db.execute(
            "UPDATE articles SET event_type = ?, category = ?, sentiment = ? WHERE id = ?",
            [chosen, category, sentiment, article_id],
        )
        # The event follows its canonical article - while it still carries
        # that article's old type, so nothing set another way is overwritten.
        event = self.db.query_one(
            """
            SELECT e.id, e.event_type, e.category, e.sentiment
            FROM article_events ae JOIN events e ON e.id = ae.event_id
            WHERE ae.article_id = ? AND ae.role = 'canonical'
            """,
            [article_id],
        )
        previous = {"article": {"id": article_id, **before}}
        applied = {"article": {"id": article_id, **after}}
        if event is not None and event["event_type"] == before["event_type"]:
            previous["event"] = {
                "id": event["id"], "event_type": event["event_type"],
                "category": event["category"], "sentiment": event["sentiment"],
            }
            sentiment_after = sentiment if event["sentiment"] == before["sentiment"] else event["sentiment"]
            self.db.execute(
                "UPDATE events SET event_type = ?, category = ?, sentiment = ? WHERE id = ?",
                [chosen, category, sentiment_after, event["id"]],
            )
            applied["event"] = {
                "id": event["id"], "event_type": chosen, "category": category,
                "sentiment": sentiment_after,
            }
        return previous, applied

    def revert(self, decision: dict[str, Any]) -> None:
        previous = json.loads(decision.get("previous_json") or "{}")
        article = previous.get("article")
        if article:
            self.db.execute(
                "UPDATE articles SET event_type = ?, category = ?, sentiment = ? WHERE id = ?",
                [article["event_type"], article["category"], article["sentiment"], article["id"]],
            )
        event = previous.get("event")
        if event:
            self.db.execute(
                "UPDATE events SET event_type = ?, category = ?, sentiment = ? WHERE id = ?",
                [event["event_type"], event["category"], event["sentiment"], event["id"]],
            )
        self.db.execute(
            "UPDATE review_queue SET state = 'open', resolved_at = NULL, resolution = NULL WHERE id = ?",
            [decision["subject_id"]],
        )


# --------------------------------------------------------------------------- #
# 2. entity normalization
# --------------------------------------------------------------------------- #

class EntityNormalization(Task):
    """Pick the subject of an event that names several listed companies."""

    name = "entity_normalization"
    system = (
        "You identify which listed Indian company a news item is about - the company "
        "whose own shares the news concerns. You are given the item and a list of "
        "candidate companies. If the item is about a mutual fund, an ETF, an index, "
        "the exchange acting as the market operator, or concerns several candidates "
        "equally, answer null. Reply only with JSON: {\"security_id\": <candidate id or "
        "null>, \"evidence\": \"<exact words copied from the item that name the chosen "
        "company>\", \"reason\": \"<one short sentence>\"}."
    )

    def cases(self) -> Iterator[Case]:
        decided = self._decided("event", "e.updated_at").replace("{id}", "e.id")
        rows = self.db.query(
            f"""
            SELECT e.id, e.canonical_headline, e.canonical_summary
            FROM events e
            WHERE e.primary_security_id IS NULL
              AND (SELECT COUNT(*) FROM event_securities es
                   WHERE es.event_id = e.id AND es.relation = 'related') >= 2
              AND NOT {decided}
            ORDER BY e.id DESC
            """
        )
        for row in rows:
            candidates = [
                dict(c) for c in self.db.query(
                    """
                    SELECT s.id, s.company_name, s.nse_symbol
                    FROM event_securities es JOIN securities s ON s.id = es.security_id
                    WHERE es.event_id = ? AND es.relation = 'related'
                    ORDER BY s.id
                    """,
                    [row["id"]],
                )
            ]
            text = f"{row['canonical_headline'] or ''}\n{row['canonical_summary'] or ''}".strip()
            listed = "\n".join(
                f"- id {c['id']}: {c['company_name']} (NSE: {c['nse_symbol'] or 'n/a'})"
                for c in candidates
            )
            yield Case(
                subject_type="event",
                subject_id=int(row["id"]),
                prompt=f"Item:\n{_trim(text, 800)}\n\nCandidate companies:\n{listed}",
                data={"text": text, "candidates": candidates},
            )

    def judge(self, case: Case, answer: dict[str, Any]) -> Verdict:
        raw = answer.get("security_id")
        reason = str(answer.get("reason") or "").strip()[:300]
        if raw in (None, "", "null"):
            return Verdict("no_change", f"no single subject: {reason or 'none given'}")
        try:
            chosen_id = int(raw)
        except (TypeError, ValueError):
            return Verdict("reject", f"security_id {raw!r} is not a candidate id")
        by_id = {c["id"]: c for c in case.data["candidates"]}
        if chosen_id not in by_id:
            return Verdict("reject", f"id {chosen_id} was not one of the candidates")

        evidence = str(answer.get("evidence") or "")
        if not guards.quote_found(evidence, case.data["text"]):
            return Verdict("reject", f"the quoted evidence {evidence[:80]!r} is not in the item")
        chosen = by_id[chosen_id]
        others = [(c["company_name"], c["nse_symbol"]) for c in case.data["candidates"] if c["id"] != chosen_id]
        tokens = guards.distinctive_tokens(chosen["company_name"], chosen["nse_symbol"], others)
        if not guards.quote_names(evidence, tokens):
            return Verdict(
                "reject",
                f"the quote does not name {chosen['company_name']} in a way that tells it "
                "apart from the other candidates",
            )
        return Verdict(
            "apply",
            f"{reason} (evidence: \"{evidence[:120]}\")",
            {"security_id": chosen_id, "company_name": chosen["company_name"]},
        )

    def apply(self, case: Case, verdict: Verdict) -> tuple[dict, dict]:
        chosen = verdict.payload["security_id"]
        self.db.execute(
            "UPDATE events SET primary_security_id = ? WHERE id = ? AND primary_security_id IS NULL",
            [chosen, case.subject_id],
        )
        self.db.execute(
            "UPDATE event_securities SET relation = 'primary' "
            "WHERE event_id = ? AND security_id = ? AND relation = 'related'",
            [case.subject_id, chosen],
        )
        return (
            {"event_id": case.subject_id, "primary_security_id": None},
            {"event_id": case.subject_id, "primary_security_id": chosen},
        )

    def revert(self, decision: dict[str, Any]) -> None:
        applied = json.loads(decision.get("applied_json") or "{}")
        chosen = applied.get("primary_security_id")
        self.db.execute(
            "UPDATE events SET primary_security_id = NULL WHERE id = ? AND primary_security_id = ?",
            [decision["subject_id"], chosen],
        )
        self.db.execute(
            "UPDATE event_securities SET relation = 'related' "
            "WHERE event_id = ? AND security_id = ? AND relation = 'primary'",
            [decision["subject_id"], chosen],
        )


# --------------------------------------------------------------------------- #
# 3 and 4. text for display: summaries and shortened headlines
# --------------------------------------------------------------------------- #

def _paperwork(db: Database, rows) -> set[int]:
    """Events that are only compliance filings - not worth a model call."""
    from backend.sources.official import procedural_events

    untyped = [int(r["id"]) for r in rows if not r["event_type"]]
    return {event_id for event_id, yes in procedural_events(db, untyped).items() if yes}


def _event_sources(db: Database, event_id: int, limit: int = 6) -> list[dict[str, Any]]:
    return [
        dict(r) for r in db.query(
            """
            SELECT a.id, a.original_headline, a.summary, s.name AS source
            FROM article_events ae
            JOIN articles a ON a.id = ae.article_id
            LEFT JOIN sources s ON s.id = a.source_id
            WHERE ae.event_id = ?
            ORDER BY a.id LIMIT ?
            """,
            [event_id, limit],
        )
    ]


class _EventText(Task):
    kind = ""

    def _store(self, case: Case, text: str) -> tuple[dict, dict]:
        existing = self.db.query_one(
            "SELECT text FROM event_ai_text WHERE event_id = ? AND kind = ?",
            [case.subject_id, self.kind],
        )
        self.db.upsert(
            "event_ai_text",
            {
                "event_id": case.subject_id,
                "kind": self.kind,
                "text": text,
                "model": self.settings.local_ai.model,
                "created_at": to_db(now_utc()),
            },
            conflict_columns=["event_id", "kind"],
            update_columns=["text", "model", "created_at"],
        )
        return (
            {"event_id": case.subject_id, "kind": self.kind, "text": existing["text"] if existing else None},
            {"event_id": case.subject_id, "kind": self.kind, "text": text},
        )

    def revert(self, decision: dict[str, Any]) -> None:
        previous = json.loads(decision.get("previous_json") or "{}")
        if previous.get("text"):
            self.db.execute(
                "UPDATE event_ai_text SET text = ? WHERE event_id = ? AND kind = ?",
                [previous["text"], decision["subject_id"], self.kind],
            )
        else:
            self.db.execute(
                "DELETE FROM event_ai_text WHERE event_id = ? AND kind = ?",
                [decision["subject_id"], self.kind],
            )


class EventSummarization(_EventText):
    """One or two sentences summarising a multi-source event."""

    name = "event_summarization"
    kind = "summary"
    max_chars = 300
    system = (
        "You summarise Indian stock-market news. You are given several reports of one "
        "event. In at most two sentences and 280 characters, say what the reports say "
        "happened. Use only facts the reports state. Do not add numbers, dates, reasons, "
        "opinions or predictions, do not say why a share price moved, and do not call "
        "anything confirmed unless a report does. Reply only with JSON: "
        "{\"summary\": \"<the summary>\"}."
    )

    def cases(self) -> Iterator[Case]:
        decided = self._decided("event", "e.updated_at").replace("{id}", "e.id")
        rows = self.db.query(
            f"""
            SELECT e.id, e.event_type FROM events e
            WHERE e.source_count >= 2 AND NOT {decided}
            ORDER BY e.primary_security_id IS NULL,
                     COALESCE(e.event_at, e.first_seen_at) DESC
            """
        )
        paperwork = _paperwork(self.db, rows)
        for row in rows:
            if int(row["id"]) in paperwork:
                continue
            sources = _event_sources(self.db, int(row["id"]))
            if len(sources) < 2:
                continue
            texts = [f"{s['original_headline'] or ''}. {s['summary'] or ''}".strip() for s in sources]
            prompt = "\n\n".join(
                f"Report {i + 1} ({s['source'] or 'unknown source'}):\n{_trim(t)}"
                for i, (s, t) in enumerate(zip(sources, texts))
            )
            yield Case("event", int(row["id"]), prompt, {"texts": texts})

    def judge(self, case: Case, answer: dict[str, Any]) -> Verdict:
        summary = " ".join(str(answer.get("summary") or "").split())
        if not summary:
            return Verdict("reject", "empty summary")
        if len(summary) > self.max_chars:
            return Verdict("reject", f"{len(summary)} characters; the limit is {self.max_chars}")
        numbers = guards.unsupported_numbers(summary, case.data["texts"])
        if numbers:
            return Verdict("reject", f"contains figures no report states: {sorted(numbers)}")
        causal = guards.introduced_causal_phrases(summary, case.data["texts"])
        if causal:
            return Verdict("reject", f"claims a cause the reports do not: {causal}")
        for word in ("confirmed", "confirms", "denied", "denies", "officially"):
            if word in summary.lower() and word not in " ".join(case.data["texts"]).lower():
                return Verdict("reject", f"says {word!r}, which no report does")
        return Verdict("apply", "passed every check", {"text": summary})

    def apply(self, case: Case, verdict: Verdict) -> tuple[dict, dict]:
        return self._store(case, verdict.payload["text"])


class HeadlineShortening(_EventText):
    """A shorter display headline, made only of the original's words."""

    name = "headline_shortening"
    kind = "display_headline"
    min_length = 120
    max_chars = 100
    system = (
        "You shorten Indian stock-market headlines. Rewrite the headline in at most 90 "
        "characters, using only words that appear in it. Keep the company name and the "
        "key fact - what happened and any amount. Drop boilerplate such as \"has "
        "informed the Exchange regarding\". Reply only with JSON: {\"headline\": \"<the "
        "shortened headline>\"}."
    )

    def cases(self) -> Iterator[Case]:
        decided = self._decided("event", "e.updated_at").replace("{id}", "e.id")
        rows = self.db.query(
            f"""
            SELECT e.id, e.event_type, e.canonical_headline FROM events e
            WHERE LENGTH(e.canonical_headline) > {self.min_length}
              AND e.primary_security_id IS NOT NULL
              AND NOT {decided}
            ORDER BY COALESCE(e.event_at, e.first_seen_at) DESC
            """
        )
        paperwork = _paperwork(self.db, rows)
        for row in rows:
            if int(row["id"]) in paperwork:
                continue
            yield Case(
                "event", int(row["id"]),
                f"Headline:\n{row['canonical_headline']}",
                {"original": row["canonical_headline"]},
            )

    def judge(self, case: Case, answer: dict[str, Any]) -> Verdict:
        headline = " ".join(str(answer.get("headline") or "").split())
        original = case.data["original"]
        if not headline:
            return Verdict("reject", "empty headline")
        if len(headline) > self.max_chars or len(headline) >= len(original):
            return Verdict("reject", f"{len(headline)} characters is not a shortening to {self.max_chars}")
        words = guards.unsupported_words(headline, original)
        if words:
            return Verdict("reject", f"uses words the original does not: {sorted(words)}")
        numbers = guards.unsupported_numbers(headline, [original])
        if numbers:
            return Verdict("reject", f"contains figures the original does not: {sorted(numbers)}")
        return Verdict("apply", "passed every check", {"text": headline})

    def apply(self, case: Case, verdict: Verdict) -> tuple[dict, dict]:
        return self._store(case, verdict.payload["text"])


# --------------------------------------------------------------------------- #
# 5. conflict detection
# --------------------------------------------------------------------------- #

class ConflictDetection(Task):
    """Flag reports of one event that contradict each other - for review."""

    name = "conflict_detection"
    system = (
        "You check whether reports of the same Indian stock-market event contradict "
        "each other about a fact: an amount, a date, the counterparty, or whether it "
        "happened at all. Differences in wording or in how much detail is given are not "
        "contradictions. Reply only with JSON: {\"conflict\": true or false, \"items\": "
        "[{\"fact\": \"<what they disagree on>\", \"report_a\": <number>, \"quote_a\": "
        "\"<exact words from report_a>\", \"report_b\": <number>, \"quote_b\": \"<exact "
        "words from report_b>\"}]}."
    )

    def cases(self) -> Iterator[Case]:
        decided = self._decided("event", "e.updated_at").replace("{id}", "e.id")
        rows = self.db.query(
            f"""
            SELECT e.id, e.event_type FROM events e
            WHERE e.source_count >= 2 AND NOT {decided}
            ORDER BY e.primary_security_id IS NULL,
                     COALESCE(e.event_at, e.first_seen_at) DESC
            """
        )
        paperwork = _paperwork(self.db, rows)
        for row in rows:
            if int(row["id"]) in paperwork:
                continue
            sources = _event_sources(self.db, int(row["id"]))
            if len({s["source"] for s in sources}) < 2:
                continue
            texts = [f"{s['original_headline'] or ''}. {s['summary'] or ''}".strip() for s in sources]
            prompt = "\n\n".join(
                f"Report {i + 1} ({s['source'] or 'unknown source'}):\n{_trim(t)}"
                for i, (s, t) in enumerate(zip(sources, texts))
            )
            yield Case("event", int(row["id"]), prompt, {"texts": texts, "sources": [s["source"] for s in sources]})

    def judge(self, case: Case, answer: dict[str, Any]) -> Verdict:
        if not answer.get("conflict"):
            return Verdict("no_change", "no contradiction found")
        texts = case.data["texts"]
        verified = []
        for item in answer.get("items") or []:
            try:
                a, b = int(item.get("report_a")) - 1, int(item.get("report_b")) - 1
            except (TypeError, ValueError):
                continue
            if a == b or not (0 <= a < len(texts) and 0 <= b < len(texts)):
                continue
            if guards.quote_found(item.get("quote_a"), texts[a]) and guards.quote_found(item.get("quote_b"), texts[b]):
                verified.append({
                    "fact": str(item.get("fact") or "")[:200],
                    "report_a": case.data["sources"][a], "quote_a": item["quote_a"],
                    "report_b": case.data["sources"][b], "quote_b": item["quote_b"],
                })
        if not verified:
            return Verdict("reject", "a contradiction was claimed but no quote was found in the reports")
        return Verdict("suggest", f"{len(verified)} contradiction(s) with verified quotes", {"items": verified})

    def apply(self, case: Case, verdict: Verdict) -> tuple[dict, dict]:
        # A flag for a person, never a change to the event: its confirmation
        # status is decided by official evidence alone.
        item_id = self.db.insert(
            "review_queue",
            {
                "kind": "source_conflict",
                "event_id": case.subject_id,
                "payload_json": json.dumps(verdict.payload),
                "suggestion": "local model: reports disagree - " + "; ".join(
                    i["fact"] for i in verdict.payload["items"]
                )[:300],
                "state": "open",
                "created_at": to_db(now_utc()),
            },
        )
        return {}, {"review_item_id": item_id}

    def revert(self, decision: dict[str, Any]) -> None:
        applied = json.loads(decision.get("applied_json") or "{}")
        if applied.get("review_item_id"):
            self._resolve_review_item(applied["review_item_id"], "dismissed: AI flag reverted", "dismissed")


# --------------------------------------------------------------------------- #
# 6. similar-event review
# --------------------------------------------------------------------------- #

class SimilarEventReview(Task):
    """A second opinion on near-duplicates the clusterer queued. Never merges."""

    name = "similar_event_review"
    system = (
        "You decide whether two Indian stock-market news items report the same "
        "real-world event - the same announcement or occurrence, not merely the same "
        "company. Reply only with JSON: {\"same_event\": \"yes\" | \"no\" | \"unsure\", "
        "\"reason\": \"<one short sentence>\"}."
    )

    def cases(self) -> Iterator[Case]:
        decided = self._decided("review_item").replace("{id}", "q.id")
        rows = self.db.query(
            f"""
            SELECT q.id, q.payload_json FROM review_queue q
            WHERE q.kind = 'possible_duplicate' AND q.state = 'open' AND NOT {decided}
            ORDER BY q.id DESC
            """
        )
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except ValueError:
                continue
            a, b = payload.get("candidate_headline"), payload.get("article_headline")
            if not a or not b:
                continue
            yield Case(
                "review_item", int(row["id"]),
                f"Item A:\n{_trim(a, 400)}\n\nItem B:\n{_trim(b, 400)}",
                {"payload": payload},
            )

    def judge(self, case: Case, answer: dict[str, Any]) -> Verdict:
        value = str(answer.get("same_event") or "").strip().lower()
        if value not in {"yes", "no", "unsure"}:
            return Verdict("reject", f"answered {value!r}; expected yes, no or unsure")
        return Verdict(
            "suggest",
            f"same event: {value} - {str(answer.get('reason') or '')[:200]}",
            {"same_event": value},
        )


#: In the order each run visits them.
TASKS: tuple[type[Task], ...] = (
    AmbiguousCategorization,
    EntityNormalization,
    EventSummarization,
    HeadlineShortening,
    ConflictDetection,
    SimilarEventReview,
)

TASKS_BY_NAME = {task.name: task for task in TASKS}

__all__ = ["Case", "TASKS", "TASKS_BY_NAME", "Task", "Verdict"]
