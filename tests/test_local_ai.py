"""Optional local AI tests (Phase 10).

There is no Ollama in the test environment, and the tests must never need
one: the spec requires the core system to work without it. The model is a
scripted stand-in; the Ollama HTTP client is tested against a mock
transport shaped like Ollama's documented API.

What these hold the layer to:

* **off means off** - disabled by default, and disabled makes no call at all;
* **only the unsettled cases** - items the deterministic pipeline queued,
  never every article, and within the per-run budget;
* **the model proposes, the guards decide** - an answer outside the offered
  options, a quote not in the text, a figure no source states, a word a
  "shortened" headline did not have, a cause nobody claimed: all rejected;
* **nothing a source said is replaced** - summaries and shorter headlines
  are stored beside the originals and shown labelled;
* **every change is recorded and reversible**, and confirmation status is
  never touched.
"""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

from backend.database.repositories.events import EventRepository
from backend.database.repositories.securities import SecurityRepository
from backend.local_ai import guards
from backend.local_ai.client import ChatResult, LocalAiUnavailable, OllamaClient
from backend.local_ai.service import LocalAiService, ai_annotations
from backend.models.enums import ConfirmationStatus, Sentiment
from backend.utils.timeutils import IST, now_utc, to_db

AMBIGUOUS = "Promoter pledges shares; credit rating downgraded by CRISIL"


# --------------------------------------------------------------------------- #
# a scripted model
# --------------------------------------------------------------------------- #

class FakeModel:
    """Stands in for Ollama. ``answer(system, user)`` returns a dict or raises."""

    base_url = "http://localhost:11434"

    def __init__(self, answer=None, *, reachable=True, model_available=True):
        self.answer = answer or (lambda system, user: {})
        self.calls: list[tuple[str, str]] = []
        self.reachable = reachable
        self.model_available = model_available

    def status(self):
        return {
            "reachable": self.reachable,
            "model_available": self.model_available,
            "error": None if (self.reachable and self.model_available) else "connection refused",
            "models": ["fake"],
            "local": True,
        }

    def chat_json(self, system, user, *, max_tokens=300):
        self.calls.append((system, user))
        reply = self.answer(system, user)
        if isinstance(reply, Exception):
            raise reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        return ChatResult(text, parsed if isinstance(parsed, dict) else None, "fake", 3)


def ai_settings(settings, *, tasks=(), enabled=True, apply_changes=True, budget=50):
    cfg = settings.local_ai.model_copy(
        update={"enabled": enabled, "apply_changes": apply_changes, "max_calls_per_run": budget}
    )
    flags = {name: (name in tasks) for name in type(cfg.tasks).model_fields}
    cfg = cfg.model_copy(update={"tasks": cfg.tasks.model_copy(update=flags)})
    return settings.model_copy(update={"local_ai": cfg})


# --------------------------------------------------------------------------- #
# data builders
# --------------------------------------------------------------------------- #

class World:
    def __init__(self, db, registry):
        from backend.database.repositories.sources import SourceRepository
        from backend.models.enums import BackfillCapability, SourceTier

        registry.sync_to_database(db)
        self.db = db
        sources = SourceRepository(db)
        self.exchange = sources.register(
            name="nse_ai", adapter="nse_announcements", source_group="exchange",
            tier=SourceTier.OFFICIAL_EXCHANGE, backfill_capability=BackfillCapability.DATE_RANGE,
        )
        self.paper = sources.register(
            name="paper_ai", adapter="rss", source_group="news",
            tier=SourceTier.CREDIBLE_NEWS, backfill_capability=BackfillCapability.RECENT_ITEMS_ONLY,
        )
        self.securities = SecurityRepository(db)
        self.events = EventRepository(db)
        self._n = 0

    def article(self, headline, *, summary=None, source=None, event_type=None, sentiment=None):
        stamp = to_db(now_utc())
        return self.db.insert("articles", {
            "source_id": source or self.paper, "original_headline": headline,
            "summary": summary, "event_type": event_type, "sentiment": sentiment,
            "detected_at": stamp, "status": "REPORTED", "created_at": stamp, "updated_at": stamp,
        })

    def event(self, headline, *, articles=(), event_type=None, security=None,
              status=ConfirmationStatus.REPORTED, sentiment=None, summary=None):
        self._n += 1
        event_id = self.events.create(
            event_key=f"ai-{self._n}", canonical_headline=headline, canonical_summary=summary,
            confirmation_status=status, event_at=datetime(2026, 9, 24, 18, 0, tzinfo=IST),
            event_at_precision="exact", event_type=event_type, sentiment=sentiment,
        )
        for i, article in enumerate(articles):
            self.db.insert("article_events", {
                "article_id": article, "event_id": event_id,
                "role": "canonical" if i == 0 else "corroborating", "added_at": to_db(now_utc()),
            })
        self.events.update_by_id(event_id, {
            "primary_security_id": security, "source_count": max(1, len(articles)),
        })
        return event_id

    def queue(self, kind, *, article=None, event=None, payload=None):
        return self.db.insert("review_queue", {
            "kind": kind, "article_id": article, "event_id": event,
            "payload_json": json.dumps(payload or {}), "state": "open",
            "created_at": to_db(now_utc()),
        })

    def security(self, isin, symbol, name):
        return self.securities.upsert_from_exchange(isin=isin, nse_symbol=symbol, company_name=name)[0]


@pytest.fixture
def world(db, registry):
    return World(db, registry)


def service(db, settings, model, **kw):
    return LocalAiService(db, ai_settings(settings, **kw), client=model)


# --------------------------------------------------------------------------- #
# off means off
# --------------------------------------------------------------------------- #

def test_local_ai_is_off_by_default(settings):
    assert settings.local_ai.enabled is False


def test_disabled_calls_nothing(db, settings, world):
    article = world.article(AMBIGUOUS, event_type="credit_rating_change")
    world.queue("ambiguous_category", article=article)
    model = FakeModel()

    report = LocalAiService(db, settings, client=model).run()

    assert report.skipped and "enabled is false" in report.skipped
    assert model.calls == []
    assert db.scalar("SELECT COUNT(*) FROM ai_decisions") == 0


def test_an_unreachable_server_is_reported_and_nothing_breaks(db, settings, world):
    article = world.article(AMBIGUOUS, event_type="credit_rating_change")
    world.queue("ambiguous_category", article=article)
    model = FakeModel(reachable=False)

    report = service(db, settings, model, tasks=["ambiguous_categorization"]).run()

    assert "connection refused" in report.skipped
    assert model.calls == []


def test_no_task_switched_on_is_reported(db, settings):
    report = service(db, settings, FakeModel(), tasks=()).run()
    assert "no local-AI task" in report.skipped


# --------------------------------------------------------------------------- #
# only the unsettled cases, within budget
# --------------------------------------------------------------------------- #

def test_only_queued_items_are_sent_never_every_article(db, settings, world):
    """Spec section 25: "Do not send every article to an LLM"."""
    for n in range(20):
        world.article(f"Company {n} wins a Rs {n + 10} crore order", event_type="big_order")
    queued = [world.article(AMBIGUOUS, event_type="credit_rating_change") for _ in range(2)]
    for article in queued:
        world.queue("ambiguous_category", article=article)
    model = FakeModel(lambda s, u: {"event_type": "credit_rating_change", "reason": "x"})

    service(db, settings, model, tasks=["ambiguous_categorization"]).run()

    assert len(model.calls) == 2


def test_the_budget_is_shared_fairly(db, settings, world):
    for _ in range(10):
        world.queue("ambiguous_category", article=world.article(AMBIGUOUS, event_type="credit_rating_change"))
        world.queue("possible_duplicate", payload={"candidate_headline": "A", "article_headline": "B"})
    model = FakeModel(lambda s, u: {"event_type": "none", "same_event": "no"})

    report = service(
        db, settings, model, budget=6,
        tasks=["ambiguous_categorization", "similar_event_review"],
    ).run()

    assert report.calls == 6
    per_task = {t: sum(c.values()) for t, c in report.by_task.items()}
    assert per_task == {"ambiguous_categorization": 3, "similar_event_review": 3}


def test_a_decided_case_is_not_asked_again(db, settings, world):
    world.queue("possible_duplicate", payload={"candidate_headline": "A", "article_headline": "B"})
    model = FakeModel(lambda s, u: {"same_event": "no", "reason": "x"})
    svc = service(db, settings, model, tasks=["similar_event_review"])
    svc.run()
    svc.run()
    assert len(model.calls) == 1


def test_a_failing_case_is_retried_but_not_forever(db, settings, world):
    world.queue("possible_duplicate", payload={"candidate_headline": "A", "article_headline": "B"})
    model = FakeModel(lambda s, u: LocalAiUnavailable("timed out"))
    svc = service(db, settings, model, tasks=["similar_event_review"])
    for _ in range(5):
        svc.run()
    assert len(model.calls) == 3
    assert db.scalar("SELECT COUNT(*) FROM ai_decisions WHERE outcome = 'error'") == 3


# --------------------------------------------------------------------------- #
# ambiguous categorization
# --------------------------------------------------------------------------- #

def _categorization_case(world):
    article = world.article(AMBIGUOUS, event_type="credit_rating_change", sentiment="Negative")
    event = world.event(AMBIGUOUS, articles=[article], event_type="credit_rating_change",
                        sentiment=Sentiment.NEGATIVE)
    item = world.queue("ambiguous_category", article=article)
    return article, event, item


def test_a_tie_is_broken_among_the_classifiers_own_options(db, settings, world):
    article, event, item = _categorization_case(world)
    model = FakeModel(lambda s, u: {"event_type": "promoter_activity", "reason": "the pledge is the news"})

    service(db, settings, model, tasks=["ambiguous_categorization"]).run()

    # The model was offered only the tied options.
    prompt = model.calls[0][1]
    assert "- credit_rating_change:" in prompt and "- promoter_activity:" in prompt
    assert "- big_order:" not in prompt
    assert db.query_one("SELECT event_type FROM articles WHERE id = ?", [article])["event_type"] == "promoter_activity"
    assert db.query_one("SELECT event_type FROM events WHERE id = ?", [event])["event_type"] == "promoter_activity"
    queue = db.query_one("SELECT state, resolution FROM review_queue WHERE id = ?", [item])
    assert queue["state"] == "resolved" and "local model chose promoter_activity" in queue["resolution"]
    # Labelled for display.
    assert "event type chosen by the local model" in ai_annotations(db, [event])[event]["notes"]


def test_an_answer_outside_the_options_is_rejected(db, settings, world):
    article, event, _ = _categorization_case(world)
    model = FakeModel(lambda s, u: {"event_type": "big_order", "reason": "made up"})

    service(db, settings, model, tasks=["ambiguous_categorization"]).run()

    decision = db.query_one("SELECT outcome, reason FROM ai_decisions")
    assert decision["outcome"] == "reject"
    assert "not one of the offered options" in decision["reason"]
    assert db.query_one("SELECT event_type FROM articles WHERE id = ?", [article])["event_type"] == "credit_rating_change"


def test_a_reply_that_is_not_json_is_rejected(db, settings, world):
    _categorization_case(world)
    model = FakeModel(lambda s, u: "Sure! The answer is promoter_activity.")
    service(db, settings, model, tasks=["ambiguous_categorization"]).run()
    assert db.query_one("SELECT outcome, reason FROM ai_decisions")["reason"] == "the reply was not valid JSON"


def test_agreeing_with_the_classifier_changes_nothing_but_closes_the_item(db, settings, world):
    article, event, item = _categorization_case(world)
    model = FakeModel(lambda s, u: {"event_type": "credit_rating_change", "reason": "the rating is the news"})
    service(db, settings, model, tasks=["ambiguous_categorization"]).run()
    assert db.query_one("SELECT outcome FROM ai_decisions")["outcome"] == "no_change"
    assert db.query_one("SELECT state FROM review_queue WHERE id = ?", [item])["state"] == "resolved"


def test_a_stale_item_is_settled_without_the_model(db, settings, world):
    """Queued by an older classifier; today's finds no tie."""
    article = world.article("Company wins a Rs 500 crore order", event_type="big_order")
    item = world.queue("ambiguous_category", article=article)
    model = FakeModel()

    service(db, settings, model, tasks=["ambiguous_categorization"]).run()

    assert model.calls == []
    assert db.query_one("SELECT outcome FROM ai_decisions")["outcome"] == "resolved_without_model"
    assert "no longer ambiguous" in db.query_one("SELECT resolution FROM review_queue WHERE id = ?", [item])["resolution"]


def test_suggestions_only_changes_nothing(db, settings, world):
    article, event, item = _categorization_case(world)
    model = FakeModel(lambda s, u: {"event_type": "promoter_activity", "reason": "x"})

    service(db, settings, model, tasks=["ambiguous_categorization"], apply_changes=False).run()

    assert db.query_one("SELECT outcome FROM ai_decisions")["outcome"] == "suggested"
    assert db.query_one("SELECT event_type FROM articles WHERE id = ?", [article])["event_type"] == "credit_rating_change"
    assert db.query_one("SELECT state FROM review_queue WHERE id = ?", [item])["state"] == "open"


def test_an_applied_type_can_be_reverted(db, settings, world):
    article, event, item = _categorization_case(world)
    model = FakeModel(lambda s, u: {"event_type": "promoter_activity", "reason": "x"})
    svc = service(db, settings, model, tasks=["ambiguous_categorization"])
    svc.run()
    decision = db.query_one("SELECT id FROM ai_decisions")["id"]

    svc.revert(decision)

    assert db.query_one("SELECT event_type FROM articles WHERE id = ?", [article])["event_type"] == "credit_rating_change"
    assert db.query_one("SELECT event_type, sentiment FROM events WHERE id = ?", [event]) == {
        "event_type": "credit_rating_change", "sentiment": "Negative",
    }
    assert db.query_one("SELECT state FROM review_queue WHERE id = ?", [item])["state"] == "open"
    assert ai_annotations(db, [event]) == {}
    with pytest.raises(ValueError):
        svc.revert(decision)


# --------------------------------------------------------------------------- #
# entity normalization
# --------------------------------------------------------------------------- #

def _entity_case(world):
    kpil = world.security("INE220B01022", "KPIL", "Kalpataru Projects International Limited")
    kltd = world.security("INE227J01012", "KALPATARU", "Kalpataru Limited")
    event = world.event("Kalpataru Projects International bags orders worth Rs 2,000 crore")
    for sid in (kpil, kltd):
        world.db.insert("event_securities", {
            "event_id": event, "security_id": sid, "relation": "related", "confidence": 0.5,
        })
    return event, kpil, kltd


def test_a_subject_is_applied_only_with_a_distinguishing_quote(db, settings, world):
    event, kpil, _ = _entity_case(world)
    model = FakeModel(lambda s, u: {
        "security_id": kpil, "evidence": "Kalpataru Projects International bags", "reason": "named",
    })
    svc = service(db, settings, model, tasks=["entity_normalization"])
    svc.run()

    assert db.query_one("SELECT primary_security_id FROM events WHERE id = ?", [event])["primary_security_id"] == kpil
    relation = db.query_one(
        "SELECT relation FROM event_securities WHERE event_id = ? AND security_id = ?", [event, kpil]
    )["relation"]
    assert relation == "primary"

    svc.revert(db.query_one("SELECT id FROM ai_decisions")["id"])
    assert db.query_one("SELECT primary_security_id FROM events WHERE id = ?", [event])["primary_security_id"] is None


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        # A quote that is not in the item.
        ({"security_id": "KPIL", "evidence": "Kalpataru Projects wins a Rs 5,000 crore deal"}, "not in the item"),
        # A real quote that names only the shared word.
        ({"security_id": "KLTD", "evidence": "Kalpataru"}, "tells it apart"),
        # Not a candidate.
        ({"security_id": 999999, "evidence": "Kalpataru"}, "not one of the candidates"),
    ],
)
def test_an_unverifiable_subject_is_rejected(db, settings, world, answer, reason):
    event, kpil, kltd = _entity_case(world)
    answer = dict(answer)
    answer["security_id"] = {"KPIL": kpil, "KLTD": kltd}.get(answer["security_id"], answer["security_id"])
    model = FakeModel(lambda s, u: answer)

    service(db, settings, model, tasks=["entity_normalization"]).run()

    decision = db.query_one("SELECT outcome, reason FROM ai_decisions")
    assert decision["outcome"] == "reject" and reason in decision["reason"]
    assert db.query_one("SELECT primary_security_id FROM events WHERE id = ?", [event])["primary_security_id"] is None


def test_no_single_subject_is_a_valid_answer(db, settings, world):
    _entity_case(world)
    model = FakeModel(lambda s, u: {"security_id": None, "reason": "an ETF filing"})
    service(db, settings, model, tasks=["entity_normalization"]).run()
    assert db.query_one("SELECT outcome FROM ai_decisions")["outcome"] == "no_change"


# --------------------------------------------------------------------------- #
# summaries and shorter headlines
# --------------------------------------------------------------------------- #

def _multi_source(world, *, security=None):
    a = world.article("Tata Power bags Rs 1,500 crore order from NTPC",
                      summary="The order is for a 500 MW solar project.", source=world.exchange)
    b = world.article("Tata Power wins solar order worth Rs 1,500 crore",
                      summary="NTPC awarded the contract on Tuesday.", source=world.paper)
    return world.event("Tata Power bags Rs 1,500 crore order from NTPC", articles=[a, b],
                       event_type="big_order", security=security)


@pytest.mark.parametrize(
    ("summary", "reason"),
    [
        ("Tata Power won a Rs 2,500 crore solar order from NTPC.", "figures no report states"),
        ("Tata Power shares rose due to a Rs 1,500 crore NTPC order.", "claims a cause"),
        ("NTPC confirmed a Rs 1,500 crore order to Tata Power.", "'confirmed'"),
        ("", "empty"),
    ],
)
def test_a_summary_that_adds_anything_is_rejected(db, settings, world, summary, reason):
    event = _multi_source(world)
    model = FakeModel(lambda s, u: {"summary": summary})
    service(db, settings, model, tasks=["event_summarization"]).run()
    decision = db.query_one("SELECT outcome, reason FROM ai_decisions")
    assert decision["outcome"] == "reject" and reason in decision["reason"]
    assert db.scalar("SELECT COUNT(*) FROM event_ai_text") == 0


def test_a_faithful_summary_is_stored_beside_the_sources_and_labelled(db, settings, world, calendar):
    tata = world.security("INE245A01021", "TATAPOWER", "Tata Power Company Limited")
    event = _multi_source(world, security=tata)
    text = "NTPC awarded Tata Power a Rs 1,500 crore order for a 500 MW solar project."
    model = FakeModel(lambda s, u: {"summary": text})

    service(db, settings, model, tasks=["event_summarization"]).run()

    stored = db.query_one("SELECT text FROM event_ai_text WHERE event_id = ? AND kind = 'summary'", [event])
    assert stored["text"] == text
    # The event's own headline is untouched.
    assert db.query_one("SELECT canonical_headline FROM events WHERE id = ?", [event])["canonical_headline"] \
        == "Tata Power bags Rs 1,500 crore order from NTPC"
    # Shown in the Markdown report, marked as not a source.
    from backend.premarket.report import NewsItem
    from backend.rendering.markdown import _item_lines

    item = NewsItem(
        event_id=event, headline="h", summary=None, security_id=tata, company_name="Tata Power",
        nse_symbol="TATAPOWER", at=None, at_display="Thursday", status="REPORTED", sentiment=None,
        event_type="big_order", event_type_display="Big order", category=None, sources=["x"],
        source_count=2, official_source_count=1, financial_value=None, financial_value_text=None,
        importance=50, importance_detail={}, denied=False, watched=False,
        ai=ai_annotations(db, [event])[event],
    )
    lines = "\n".join(_item_lines(item))
    assert f"AI summary (local model, not a source): {text}" in lines


def test_status_is_never_changed_by_the_model(db, settings, world):
    event = _multi_source(world)
    model = FakeModel(lambda s, u: {"summary": "Tata Power bags Rs 1,500 crore order from NTPC."})
    service(db, settings, model, tasks=["event_summarization", "conflict_detection"]).run()
    assert db.query_one("SELECT confirmation_status FROM events WHERE id = ?", [event])["confirmation_status"] == "REPORTED"


def test_compliance_paperwork_is_not_summarised(db, settings, world):
    a = world.article("XYZ Ltd: Closure of Trading Window", source=world.exchange)
    b = world.article("XYZ Ltd: Closure of Trading Window", source=world.paper)
    event = world.event("XYZ Ltd: Closure of Trading Window", articles=[a, b])
    stamp = to_db(now_utc())
    db.insert("announcements", {
        "source_id": world.exchange, "exchange": "NSE", "external_id": "tw1",
        "subject": "has informed the Exchange regarding the Trading Window closure",
        "category": "Trading Window", "article_id": a, "detected_at": stamp, "created_at": stamp,
    })
    model = FakeModel(lambda s, u: {"summary": "x"})
    service(db, settings, model, tasks=["event_summarization"]).run()
    assert model.calls == []


LONG = (
    "Oil Country Tubular Limited has informed the Exchange regarding the receipt of an order "
    "worth Rs 120 crore from ONGC for the supply of drill pipes"
)


@pytest.mark.parametrize(
    ("headline", "reason"),
    [
        ("Oil Country Tubular wins Rs 120 crore ONGC order", "words the original does not"),
        ("Oil Country Tubular gets order worth Rs 150 crore from ONGC", "words the original does not"),
        (LONG, "not a shortening"),
    ],
)
def test_a_shortened_headline_may_only_remove(db, settings, world, headline, reason):
    sid = world.security("INE591A01010", "OILCOUNTUB", "Oil Country Tubular Limited")
    world.event(LONG, security=sid)
    model = FakeModel(lambda s, u: {"headline": headline})
    service(db, settings, model, tasks=["headline_shortening"]).run()
    decision = db.query_one("SELECT outcome, reason FROM ai_decisions")
    assert decision["outcome"] == "reject" and reason in decision["reason"]


def test_an_extractive_headline_is_shown_with_the_original_kept(db, settings, world):
    sid = world.security("INE591A01010", "OILCOUNTUB", "Oil Country Tubular Limited")
    event = world.event(LONG, security=sid)
    short = "Oil Country Tubular receipt of order worth Rs 120 crore from ONGC"
    model = FakeModel(lambda s, u: {"headline": short})

    service(db, settings, model, tasks=["headline_shortening"]).run()

    notes = ai_annotations(db, [event])[event]
    assert notes["display_headline"] == short
    assert db.query_one("SELECT canonical_headline FROM events WHERE id = ?", [event])["canonical_headline"] == LONG


# --------------------------------------------------------------------------- #
# conflicts and duplicates: flags, never changes
# --------------------------------------------------------------------------- #

def test_a_conflict_with_verified_quotes_is_flagged_for_review(db, settings, world):
    a = world.article("ABC Ltd wins Rs 500 crore order", source=world.exchange)
    b = world.article("ABC Ltd wins Rs 800 crore order", source=world.paper)
    event = world.event("ABC Ltd wins Rs 500 crore order", articles=[a, b])
    model = FakeModel(lambda s, u: {"conflict": True, "items": [{
        "fact": "order value", "report_a": 1, "quote_a": "Rs 500 crore",
        "report_b": 2, "quote_b": "Rs 800 crore",
    }]})

    service(db, settings, model, tasks=["conflict_detection"]).run()

    flag = db.query_one("SELECT * FROM review_queue WHERE kind = 'source_conflict'")
    assert flag is not None and flag["event_id"] == event and flag["state"] == "open"
    assert db.query_one("SELECT confirmation_status FROM events WHERE id = ?", [event])["confirmation_status"] == "REPORTED"


def test_a_conflict_whose_quotes_are_not_in_the_reports_is_rejected(db, settings, world):
    a = world.article("ABC Ltd wins Rs 500 crore order", source=world.exchange)
    b = world.article("ABC Ltd wins order from NHAI", source=world.paper)
    world.event("ABC Ltd wins Rs 500 crore order", articles=[a, b])
    model = FakeModel(lambda s, u: {"conflict": True, "items": [{
        "fact": "value", "report_a": 1, "quote_a": "Rs 500 crore", "report_b": 2, "quote_b": "Rs 900 crore",
    }]})
    service(db, settings, model, tasks=["conflict_detection"]).run()
    assert db.query_one("SELECT outcome FROM ai_decisions")["outcome"] == "reject"
    assert db.scalar("SELECT COUNT(*) FROM review_queue WHERE kind = 'source_conflict'") == 0


def test_a_duplicate_opinion_merges_nothing(db, settings, world):
    item = world.queue("possible_duplicate", payload={
        "candidate_headline": "JSW: AGM proceedings", "article_headline": "JSW: NCD listing approval",
    })
    model = FakeModel(lambda s, u: {"same_event": "no", "reason": "different announcements"})
    service(db, settings, model, tasks=["similar_event_review"]).run()
    assert db.query_one("SELECT outcome, reason FROM ai_decisions")["outcome"] == "suggested"
    assert db.query_one("SELECT state FROM review_queue WHERE id = ?", [item])["state"] == "open"


def test_an_invalid_duplicate_answer_is_rejected(db, settings, world):
    world.queue("possible_duplicate", payload={"candidate_headline": "A", "article_headline": "B"})
    model = FakeModel(lambda s, u: {"same_event": "probably"})
    service(db, settings, model, tasks=["similar_event_review"]).run()
    assert db.query_one("SELECT outcome FROM ai_decisions")["outcome"] == "reject"


# --------------------------------------------------------------------------- #
# the guards on their own
# --------------------------------------------------------------------------- #

def test_numbers_are_compared_as_values():
    assert guards.unsupported_numbers("Rs 2000 crore, 5.50%", ["Rs 2,000 crore; 5.5%"]) == set()
    assert guards.unsupported_numbers("Rs 2,500 crore", ["Rs 2,000 crore"]) == {"2500"}


def test_causal_phrases_already_in_the_sources_are_allowed():
    assert guards.introduced_causal_phrases("fell due to weak demand", ["fell due to weak demand"]) == []
    assert guards.introduced_causal_phrases("rose due to the order", ["rose after the order"]) == ["due to"]


def test_a_company_with_no_distinctive_word_cannot_be_verified():
    assert guards.distinctive_tokens(
        "Kalpataru Limited", "KALPATARU", [("Kalpataru Projects International Limited", "KPIL")]
    ) == set()


# --------------------------------------------------------------------------- #
# the Ollama client, against Ollama's documented API shape
# --------------------------------------------------------------------------- #

def _transport(handler):
    return httpx.MockTransport(handler)


def test_status_finds_the_model_including_the_latest_tag():
    def handler(request):
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": [{"name": "llama3.1:latest"}]})

    status = OllamaClient("http://localhost:11434", "llama3.1", transport=_transport(handler)).status()
    assert status["reachable"] and status["model_available"] and status["local"]


def test_status_says_how_to_get_a_missing_model():
    handler = lambda request: httpx.Response(200, json={"models": [{"name": "mistral:7b"}]})
    status = OllamaClient("http://localhost:11434", "llama3.1:8b", transport=_transport(handler)).status()
    assert status["reachable"] and not status["model_available"]
    assert "ollama pull llama3.1:8b" in status["error"]


def test_status_never_raises_when_the_server_is_down():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    status = OllamaClient("http://localhost:11434", "m", transport=_transport(handler)).status()
    assert status["reachable"] is False and "connection refused" in status["error"]


def test_chat_asks_for_deterministic_json_and_parses_it():
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={
            "model": "llama3.1:8b",
            "message": {"role": "assistant", "content": '{"event_type": "big_order"}'},
            "done": True,
        })

    result = OllamaClient("http://localhost:11434", "llama3.1:8b", transport=_transport(handler)).chat_json("sys", "user")
    assert result.parsed == {"event_type": "big_order"}
    assert seen["format"] == "json" and seen["stream"] is False
    assert seen["options"]["temperature"] == 0
    assert [m["role"] for m in seen["messages"]] == ["system", "user"]


def test_chat_errors_become_unavailable():
    handler = lambda request: httpx.Response(500, text="model crashed")
    with pytest.raises(LocalAiUnavailable):
        OllamaClient("http://localhost:11434", "m", transport=_transport(handler)).chat_json("s", "u")


def test_a_remote_server_is_not_called_local():
    assert OllamaClient("http://192.168.1.20:11434", "m").is_local is False
    assert OllamaClient("http://127.0.0.1:11434", "m").is_local is True


# --------------------------------------------------------------------------- #
# job and API
# --------------------------------------------------------------------------- #

def test_the_job_does_nothing_when_disabled(db, settings, calendar):
    import asyncio

    from backend.scheduler.jobs import JobContext, get_handler

    ctx = JobContext(db=db, settings=settings, calendar=calendar, job_name="local_ai_review")
    result = asyncio.run(get_handler("local_ai_review")(ctx))
    assert result.items == 0 and "enabled is false" in result.message


@pytest.fixture
def client(db, settings, calendar, registry):
    from fastapi.testclient import TestClient

    from backend.api.app import build_app
    from backend.api.state import AppState, set_state

    registry.sync_to_database(db)
    state = AppState(settings=settings, db=db, calendar=calendar, registry=registry,
                     run_startup_jobs=False)
    set_state(state)
    with TestClient(build_app(state), client=("127.0.0.1", 50000)) as test_client:
        yield test_client
    set_state(None)


def test_the_status_route_when_off(client):
    payload = client.get("/api/ai/status").json()
    assert payload["enabled"] is False and payload["server"] is None and payload["usable"] is False
    assert "deterministic" in payload["note"]
    assert set(payload["tasks"]) >= {"ambiguous_categorization", "similar_event_review"}


def test_the_run_route_when_off(client):
    payload = client.post("/api/ai/run").json()
    assert payload["skipped"] and payload["calls"] == 0


def test_revert_errors(client, db):
    assert client.post("/api/ai/decisions/999/revert").status_code == 404
    stamp = to_db(now_utc())
    decision = db.insert("ai_decisions", {
        "task": "similar_event_review", "subject_type": "review_item", "subject_id": 1,
        "input_hash": "x", "outcome": "reject", "created_at": stamp,
    })
    assert client.post(f"/api/ai/decisions/{decision}/revert").status_code == 409


def test_an_unknown_task_is_a_400(client):
    assert client.get("/api/ai/decisions?task=astrology").status_code == 400
    assert client.post("/api/ai/run?task=astrology").status_code == 400


def test_phase_ten_is_marked_complete(client):
    assert 10 in client.get("/api/sections").json()["completed_phases"]
