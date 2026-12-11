"""The two BEAM-100K fixes of 11 Dec 2026, and the guards that keep them general.

1. The reader's answer takes the shape the question asks for (`shaped`
   contract + the shipped skill's guidance), instead of one sentence.
2. Knowledge updates carry dates (`as_of` stamped from the source session) and
   can be linked to the value they replace even within one long session.

Everything here is hermetic except the last test, which writes to the test
database with a fake embedder (no model download, no LLM).
"""

from __future__ import annotations

import hashlib
import math

import psycopg
import pytest

from bench.core.answer import (
    READER_CONTRACTS,
    READER_DEFAULT_CONTRACT,
    READER_MAX_TOKENS,
    Reader,
    _output_contract,
    build_reader_system,
    split_reply,
)
from bench.core.corpus import Haystack, Question, Session, Turn
from bench.core.extract import (
    ExtractResult,
    ExtractWindow,
    NodeDraft,
    _drafts_from_payload,
    _render_window,
    session_date_iso,
    stamp_as_of,
)
from bench.core.ingest import ingest_haystack
from bench.core.llm import LLMResponse
from bench.core.retrieve import Retrieval


# ------------------------------------------------------------------- reader
class FakeClient:
    def __init__(self, text: str):
        self.text = text
        self.calls: list = []

    def complete(self, system, user, **kw):
        self.calls.append((system, user, kw))
        return LLMResponse(text=self.text, data=None, model="fake", seconds=0.1)


def _q() -> Question:
    return Question(question_id="c:q0", haystack_id="c", text="In what order did it go?",
                    category="any", gold_answer="x", abstain_expected=False)


def test_shaped_is_the_default_and_keeps_the_old_contracts():
    assert READER_DEFAULT_CONTRACT == "shaped"
    assert set(READER_CONTRACTS) == {"shaped", "verify", "direct"}
    # The old contracts still cap at one sentence, so old runs reproduce.
    assert "one concise sentence" in _output_contract("grounded", "verify")
    assert "one concise sentence" in _output_contract("grounded", "direct")


@pytest.mark.parametrize("stance", ["strict", "grounded", "facts"])
def test_shaped_contract_lifts_the_one_sentence_cap(stance):
    text = _output_contract(stance, "shaped")
    assert "one concise sentence" not in text
    assert "one item per line" in text and "start and the end" in text
    assert "`CHECK:`" in text and "`ANSWER:`" in text and "several" in text
    assert "INSUFFICIENT" in text


def test_shaped_contract_never_declines_a_task_for_lack_of_memory():
    for stance in ("strict", "grounded"):
        assert "A request to do something is never declined" in _output_contract(stance, "shaped")


def test_the_shipped_skill_carries_the_shape_and_date_guidance():
    """The guidance lives in the skill, which deployed agents load, so the fix
    is not a benchmark-only prompt."""
    system, manifest = build_reader_system("grounded")
    assert "Give the answer the shape the question asks for" in system
    assert "When memories disagree, dates decide and conflicts are named" in system
    assert "When the question asks you to do something" in system
    assert manifest["output_format"] == "shaped"


def test_skill_guidance_names_no_benchmark_or_category():
    from bench.core.answer import SKILLS_DIR, READER_SKILL
    text = (SKILLS_DIR / READER_SKILL).read_text(encoding="utf-8").lower()
    for word in ("beam", "locomo", "longmemeval", "event_ordering", "knowledge_update",
                 "contradiction_resolution", "rubric"):
        assert word not in text


@pytest.mark.parametrize(("raw", "expected"), [
    ("CHECK: project; launch order; 'Launch plan'\nANSWER: Beta\nPricing page\nGA",
     ("project; launch order; 'Launch plan'", "Beta\nPricing page\nGA")),
    ("**CHECK:** none\n**ANSWER:** INSUFFICIENT", ("none", "INSUFFICIENT")),
    # Code that contains the marker later on is kept whole.
    ("CHECK: x\nANSWER:\n```py\nprint('ANSWER: 42')\n```",
     ("x", "```py\nprint('ANSWER: 42')\n```")),
    ("Paris", ("", "Paris")),
])
def test_split_reply_shaped(raw, expected):
    assert split_reply(raw, "shaped") == expected


def test_reader_keeps_a_multi_line_answer_and_has_room_for_it():
    client = FakeClient("CHECK: c; order; 'Plan'\nANSWER: 1. Draft\n2. Review\n3. Ship")
    reader = Reader(client)
    ans = reader.read(_q(), Retrieval(envelope={"results": []}, strategy="search_only"))
    assert ans.text == "1. Draft\n2. Review\n3. Ship" and not ans.abstained
    assert client.calls[0][2]["max_tokens"] == READER_MAX_TOKENS["shaped"] == 4000
    assert Reader(None, contract="verify").max_tokens == 1000


# ------------------------------------------------------------------- dates
@pytest.mark.parametrize(("ts", "iso"), [
    ("March-15-2024", "2024-03-15"),                 # BEAM time_anchor
    ("1:56 pm on 8 May, 2023", "2023-05-08"),        # LoCoMo
    ("2023/05/20 (Sat) 02:21", "2023-05-20"),        # LongMemEval
    ("2024-03-15T10:00:00Z", "2024-03-15"),
    ("Sept 3rd, 2024", "2024-09-03"),
    ("sometime last spring", None),
    ("February-30-2024", None),
    (None, None),
])
def test_session_date_iso(ts, iso):
    assert session_date_iso(ts) == iso


FACT = {"attrs": {"optional": {"as_of": {"type": "date"}}, "closed": True}}
PREF = {"attrs": {"optional": {"strength": {"enum": ["hard", "soft"]}}, "closed": True}}


def test_stamp_fills_a_missing_as_of_from_the_session():
    assert stamp_as_of({}, FACT, "2024-03-15") == {"as_of": "2024-03-15"}


def test_stamp_keeps_a_valid_date_the_extractor_gave_including_partials():
    assert stamp_as_of({"as_of": "2024-01-02"}, FACT, "2024-03-15") == {"as_of": "2024-01-02"}
    assert stamp_as_of({"as_of": "2023-06"}, FACT, "2024-03-15") == {"as_of": "2023-06"}


def test_stamp_replaces_an_invalid_date_or_drops_it_without_a_session_date():
    assert stamp_as_of({"as_of": "last Tuesday"}, FACT, "2024-03-15") == {"as_of": "2024-03-15"}
    assert stamp_as_of({"as_of": "last Tuesday"}, FACT, None) == {}
    assert stamp_as_of({}, FACT, None) == {}


def test_stamp_removes_as_of_from_a_type_that_does_not_declare_it():
    """A closed spec rejects the key, and the whole memory was lost with it."""
    assert stamp_as_of({"as_of": "2024-03-15", "strength": "soft"}, PREF, "2024-03-15") == {
        "strength": "soft"}


TURNS = (Turn(speaker="user", text="The launch moved to April 5.", turn_id="t1"),)
DATED = ExtractWindow(haystack_id="h", session=Session("s2", TURNS, timestamp="March-15-2024"),
                      turns=TURNS, window_index=0)
TYPES = {"fact": FACT, "preference": PREF, "event": {"attrs": {}}}
PAYLOAD = {"memories": [
    {"local_id": "a", "node_type": "fact", "title": "Launch date", "body": "Launch is April 5.",
     "attrs": {}, "supersedes_title": "Launch date (old)"},
    {"local_id": "b", "node_type": "preference", "title": "Prefers dark mode",
     "body": "Likes dark mode.", "attrs": {"as_of": "2024-03-15"}},
], "edges": []}


def test_drafts_are_stamped_only_when_asked():
    stamped, _ = _drafts_from_payload(PAYLOAD, DATED, TYPES, stamp_dates=True)
    assert stamped[0].attrs == {"as_of": "2024-03-15"}
    assert stamped[0].supersedes_local_id == "Launch date (old)"
    assert stamped[1].attrs == {}
    plain, _ = _drafts_from_payload(PAYLOAD, DATED, TYPES)
    assert plain[0].attrs == {} and plain[1].attrs == {"as_of": "2024-03-15"}


def test_window_heading_says_earlier_in_this_conversation():
    text = _render_window(DATED, TYPES, ())
    assert "# Memories already stored from earlier in this conversation" in text
    assert "Session timestamp: March-15-2024" in text


# --------------------------------------------- updates within one session
def _fake_embed(text: str) -> list[float]:
    """Deterministic, near-orthogonal vectors: distinct texts never band as
    duplicates, so the test exercises supersede, not dedup."""
    out = []
    for i in range(384):
        h = hashlib.sha256(f"{i}:{text}".encode()).digest()
        out.append(int.from_bytes(h[:4], "big") / 2**32 - 0.5)
    n = math.sqrt(sum(x * x for x in out))
    return [x / n for x in out]


class _UpdateLaterInSession:
    """Window 0 states a value; window 1 replaces it by title. Records the
    prior titles each window was shown."""

    name = "fake"
    emits_edges = False

    def __init__(self):
        self.seen: list[tuple[str, ...]] = []

    def extract(self, window):
        self.seen.append(tuple(window.prior_titles))
        if window.window_index == 0:
            return ExtractResult(nodes=(NodeDraft(
                local_id="w0", node_type="note", title="Launch date is April 1",
                body="The launch is planned for April 1.", attrs={}),))
        if window.window_index == 1:
            return ExtractResult(nodes=(NodeDraft(
                local_id="w1", node_type="note", title="Launch date is April 5",
                body="The launch moved from April 1 to April 5.", attrs={},
                supersedes_local_id="Launch date is April 1"),))
        return ExtractResult()


async def test_an_update_later_in_the_same_session_links_to_the_value_it_replaces(
        pool, bench_space):
    rs = bench_space(["conv-u"])
    turns = tuple(Turn(speaker="user", text=f"turn {i}", turn_id=f"s1:{i}") for i in range(6))
    h = Haystack(haystack_id="conv-u", sessions=(Session("s1", turns),))
    extractor = _UpdateLaterInSession()

    stats = await ingest_haystack(pool, rs, h, extractor, max_turns_per_window=3,
                                  window_overlap=1, embed_document=_fake_embed)

    # Window 1 was shown the title window 0 wrote, in the same session.
    assert "Launch date is April 1" in extractor.seen[1]
    assert stats.supersede_attempted == 1 and stats.supersede_target_unresolved == 0
    assert stats.write_errors == {}
    with psycopg.connect(rs_url()) as c:
        rows = dict(c.execute(
            "SELECT title, status FROM nodes WHERE space_id = %s", (rs.space_id,)).fetchall())
    assert rows["Launch date is April 1"] == "superseded"
    assert rows["Launch date is April 5"] == "active"


def rs_url() -> str:
    from bench.tests.conftest import DATABASE_URL
    return DATABASE_URL
