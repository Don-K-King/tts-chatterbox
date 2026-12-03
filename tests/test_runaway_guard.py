"""The guard against speech that runs on after its text (app/core/runaway_guard.py).

Most cases drive the real scheduler and guard with a fake model whose t3 runs
away as often as told. The last section holds the guard to the pinned upstream
source: the real generate() and T3.inference() on tiny random weights.
"""

from __future__ import annotations

import asyncio
import http.client
import importlib
import importlib.util
import itertools
import json
import logging
import os
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
BENCHMARK = REPO / "tools" / "runaway-benchmark" / "runaway_benchmark.py"
MANIFEST = REPO / "tools" / "artifact-store" / "manifest.json"

sys.path.insert(0, str(REPO / "tests"))
try:
    from torchless_imports import stubbed_missing_model_dependencies
finally:
    sys.path.remove(str(REPO / "tests"))

with stubbed_missing_model_dependencies():
    speech = importlib.import_module("app.api.endpoints.speech")
    app_main = importlib.import_module("app.main")
    guard = importlib.import_module("app.core.runaway_guard")
    scheduler = importlib.import_module("app.core.inference_scheduler")
    tts_cache = importlib.import_module("app.core.tts_cache")
    app_status = importlib.import_module("app.core.status")
    Config = importlib.import_module("app.config").Config

_spec = importlib.util.spec_from_file_location("runaway_benchmark_for_guard", BENCHMARK)
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)
TEXTS = {
    entry["id"]: (language, entry["text"])
    for corpus in (bench.CORPUS, bench.CORPUS.with_name("corpus-languages.json"))
    for language, entries in bench.load_corpus(corpus).items()
    for entry in entries
}

START, STOP = 6561, 6562
FULL_LIMIT = 1000
TEXT = "כן, אני מבין."
BUDGET = round(guard.budget_seconds(TEXT, "he") * guard.TOKENS_PER_SECOND)
NORMAL = 60
# Between the two bounds: ended by itself, but doubtful.
DOUBTFUL = BUDGET - 10


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: these cases need no server."""
    yield


# A plan is what one attempt samples, token by token.


def _changing():
    return itertools.cycle(range(100, 200))


def ends(length):
    """Ends by itself after this many tokens, the end token included."""
    return [*itertools.islice(_changing(), length - 1), STOP]


def pauses(after, pause, length):
    """Ends by itself after this many tokens, with one long pause on the way."""
    return [*itertools.islice(_changing(), after), *[4137] * pause, *ends(length - after - pause)]


def freezes(after):
    """Speech of this length, then one token without an end."""
    return [*itertools.islice(_changing(), after), *[4137] * FULL_LIMIT]


RUNS_ON = list(itertools.islice(_changing(), FULL_LIMIT))


def frozen_length(after):
    """The tokens a frozen attempt costs, and those it gives away when nothing is better."""
    return after + guard.FROZEN_TOKENS, after + 1 + guard.KEPT_REPETITIONS


class Tokens:
    """As much of a (1, n) token tensor as the guard uses."""

    def __init__(self, values) -> None:
        self.values = list(values)
        self.shape = (1, len(self.values))

    def __getitem__(self, index):
        if isinstance(index[1], slice):
            return Tokens(self.values[index[1]])
        assert index == (0, -1)
        return self.values[-1]

    def new_tensor(self, rows):
        (row,) = rows
        return Tokens(row)


class FakeT3:
    """inference() embeds its start token and every sampled one, as upstream's loop does.

    Per attempt one plan; a number is a normal end after so many tokens."""

    def __init__(self, plans, before_attempt=lambda: None) -> None:
        self.hp = SimpleNamespace(start_speech_token=START, stop_speech_token=STOP)
        self.plans = list(plans)
        self.limits = []
        self.temperatures = []
        self.lengths = []
        self.before_attempt = before_attempt

    def speech_emb(self, tokens):
        return tokens

    def inference(self, *, max_new_tokens, temperature):
        self.patched_model = "what upstream stores on self"
        self.before_attempt()
        self.limits.append(max_new_tokens)
        self.temperatures.append(temperature)
        plan = self.plans.pop(0)
        plan = ends(plan) if isinstance(plan, int) else plan
        self.speech_emb(Tokens([START]))
        sampled = []
        self.lengths.append(0)
        for token in itertools.islice(plan, max_new_tokens):
            sampled.append(token)
            self.lengths[-1] += 1
            if token == STOP:
                break
            self.speech_emb(Tokens([token]))
        return Tokens(sampled)


class FakeModel:
    """generate() as upstream does it: one inference with a fixed limit, then the vocoder."""

    sr = 24000
    device = "cuda"

    def __init__(self, *plans, **kwargs) -> None:
        self.t3 = FakeT3(plans, **kwargs)
        self.vocoded = []

    def generate(self, *, text, language_id=None, temperature=0.3, audio_prompt_path=None, **_kwargs):
        assert self.t3.hp.stop_speech_token == STOP
        self.conds = audio_prompt_path
        tokens = self.t3.inference(max_new_tokens=FULL_LIMIT, temperature=temperature)
        self.vocoded.append(tokens.shape[-1])
        return SimpleNamespace(shape=(1, tokens.shape[-1] * 960))


@pytest.fixture(autouse=True)
def three_retries(monkeypatch):
    monkeypatch.setattr(Config, "RUNAWAY_SPEECH_RETRIES", 3)


def speak(model, text=TEXT, language="he", report=None, **kwargs):
    """One generation through the scheduler; returns the tokens that reached the vocoder."""
    asyncio.run(scheduler.run_model_generate(model, report=report, text=text, language_id=language, **kwargs))
    (tokens,) = model.vocoded
    return tokens


# --- the attempts ---------------------------------------------------------------


def test_the_shipped_setting_is_three_new_attempts():
    """What the cases below use; the fixture would hide another default."""
    done = subprocess.run(
        [sys.executable, "-B", "-c", "from app.config import Config; print(Config.RUNAWAY_SPEECH_RETRIES)"],
        cwd=REPO, env={k: v for k, v in os.environ.items() if k != "RUNAWAY_SPEECH_RETRIES"},
        capture_output=True, text=True, check=True, timeout=120,
    )  # fmt: skip
    assert done.stdout.splitlines()[-1] == "3"


def test_normal_speech_takes_one_attempt():
    model, report = FakeModel(NORMAL), guard.SpeechReport()
    assert speak(model, report=report) == NORMAL
    assert model.t3.limits == [BUDGET]
    assert report == guard.SpeechReport(regenerations=0, unresolved=0)


@pytest.mark.parametrize("runaways", [1, 2, 3])
def test_a_runaway_is_stopped_at_its_budget_and_spoken_again(runaways):
    model, report = FakeModel(*[RUNS_ON] * runaways, NORMAL), guard.SpeechReport()
    assert speak(model, report=report) == NORMAL
    assert model.t3.limits == [BUDGET, BUDGET, BUDGET, FULL_LIMIT - 3 * BUDGET][: runaways + 1]
    assert report == guard.SpeechReport(regenerations=runaways, unresolved=0)


@pytest.mark.parametrize("after", [0, 20, BUDGET - guard.FROZEN_TOKENS - 1])
def test_a_frozen_attempt_is_stopped_before_its_budget(after):
    """One token over and over - silence or a held noise - never finds back to the text."""
    model, report = FakeModel(freezes(after), NORMAL), guard.SpeechReport()
    assert speak(model, report=report) == NORMAL
    assert model.t3.lengths == [after + guard.FROZEN_TOKENS, NORMAL]
    assert report == guard.SpeechReport(regenerations=1, unresolved=0)


def test_a_long_text_that_freezes_is_stopped_after_the_freeze():
    """Its budget alone would let it run for 30 s."""
    language, text = TEXTS["he-long-2"]
    model, report = FakeModel(freezes(200), 420), guard.SpeechReport()
    assert speak(model, text, language, report) == 420
    assert model.t3.lengths == [200 + guard.FROZEN_TOKENS, 420]


def test_a_pause_between_two_sentences_is_not_a_freeze():
    """Normal Italian clips pause for up to 2.5 s (63 tokens) and then finish their text."""
    assert guard.FROZEN_TOKENS > 1.15 * 63
    language, text = TEXTS["it-long-1"]
    model, report = FakeModel(pauses(after=180, pause=guard.FROZEN_TOKENS - 1, length=390)), guard.SpeechReport()
    assert speak(model, text, language, report) == 390
    assert report == guard.SpeechReport()


@pytest.mark.parametrize(("requested", "again"), [(0.3, 0.6), (0.6, 0.6), (0.8, 0.8)])
def test_a_new_attempt_is_sampled_warmer_the_first_one_as_requested(requested, again):
    model = FakeModel(freezes(10), RUNS_ON, DOUBTFUL, NORMAL)
    assert speak(model, temperature=requested) == NORMAL
    assert model.t3.temperatures == [requested, again, again, again]


@pytest.mark.parametrize("text_id", ["he-01", "he-09", "he-36", "he-long-2", "ja-11", "fr-long-1", "he-dates-1"])
def test_all_attempts_together_never_take_longer_than_one_runaway(text_id):
    """The wait of a client grows with the tokens: 1000 of them were the worst case without the guard."""
    language, text = TEXTS[text_id]
    for plans in itertools.product([RUNS_ON, freezes(0), freezes(100), freezes(300), 700], repeat=4):
        model, report = FakeModel(*plans), guard.SpeechReport()
        speak(model, text, language, report)
        assert sum(model.t3.lengths) <= FULL_LIMIT
        assert report.regenerations == len(model.t3.lengths) - 1


def test_no_attempt_starts_that_could_not_finish_the_text():
    language, text = TEXTS["he-long-2"]
    expected = guard.expected_seconds(text, language) * guard.TOKENS_PER_SECOND
    for first, attempts in ((FULL_LIMIT - expected - 1, 2), (FULL_LIMIT - expected + 1, 1)):
        model = FakeModel(freezes(round(first) - guard.FROZEN_TOKENS), RUNS_ON)
        speak(model, text, language)
        assert len(model.t3.limits) == attempts


@pytest.mark.parametrize("text_id", sorted(TEXTS))
def test_speech_that_is_really_slow_is_not_cut(text_id):
    """A voice that takes twice the budget of its text, which is itself twice the normal time."""
    language, text = TEXTS[text_id]
    budget = round(guard.budget_seconds(text, language) * guard.TOKENS_PER_SECOND)
    slow = min(2 * budget, FULL_LIMIT)
    model, report = FakeModel(slow, slow, slow, slow), guard.SpeechReport()
    assert speak(model, text, language, report) == slow
    # The guard cannot tell it from a runaway that ends late, so it stays in doubt.
    assert report.unresolved == (slow > budget)


def test_without_any_end_the_attempt_that_got_furthest_is_returned():
    cost, given = frozen_length(40)
    model, report = FakeModel(freezes(5), freezes(40), freezes(0), freezes(20)), guard.SpeechReport()
    assert speak(model, report=report) == given < cost
    assert report == guard.SpeechReport(regenerations=3, unresolved=1)


def test_rambling_beyond_the_budget_is_not_getting_further():
    model, report = FakeModel(RUNS_ON, freezes(40), RUNS_ON, RUNS_ON), guard.SpeechReport()
    assert speak(model, report=report) == BUDGET
    assert model.t3.lengths[-1] > BUDGET
    assert report == guard.SpeechReport(regenerations=3, unresolved=1)


def test_an_attempt_that_is_silent_from_the_start_still_gives_audio():
    model = FakeModel(*[freezes(0)] * 4)
    assert speak(model) == 1 + guard.KEPT_REPETITIONS


def test_a_doubtful_clip_that_ended_by_itself_is_tried_again():
    model, report = FakeModel(DOUBTFUL, NORMAL), guard.SpeechReport()
    assert speak(model, report=report) == NORMAL
    assert report == guard.SpeechReport(regenerations=1, unresolved=0)


def test_a_doubtful_clip_is_better_than_one_without_an_end():
    """It ended by itself, so no later attempt needs more than the budget."""
    model, report = FakeModel(DOUBTFUL, RUNS_ON, freezes(30), DOUBTFUL - 5), guard.SpeechReport()
    assert speak(model, report=report) == DOUBTFUL - 5
    assert model.t3.limits == [BUDGET] * 4
    assert report == guard.SpeechReport(regenerations=3, unresolved=0)


def test_the_guard_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(Config, "RUNAWAY_SPEECH_RETRIES", 0)
    model = FakeModel(freezes(20))
    assert speak(model) == FULL_LIMIT
    assert model.t3.limits == [FULL_LIMIT]


def test_the_number_of_attempts_follows_the_setting(monkeypatch):
    monkeypatch.setattr(Config, "RUNAWAY_SPEECH_RETRIES", 1)
    model = FakeModel(RUNS_ON, RUNS_ON)
    assert speak(model) == BUDGET
    assert model.t3.limits == [BUDGET, FULL_LIMIT - BUDGET]


def test_more_attempts_than_the_limit_holds_end_with_it(monkeypatch):
    monkeypatch.setattr(Config, "RUNAWAY_SPEECH_RETRIES", 100)
    for text in (TEXT, "..."):
        model = FakeModel(*[freezes(0)] * 101)
        speak(model, text)
        assert FULL_LIMIT - 2 * guard.FROZEN_TOKENS <= sum(model.t3.lengths) <= FULL_LIMIT


def test_a_negative_setting_stops_the_service(monkeypatch):
    monkeypatch.setattr(Config, "RUNAWAY_SPEECH_RETRIES", -1)
    with pytest.raises(ValueError, match="RUNAWAY_SPEECH_RETRIES"):
        Config.validate()


def test_a_long_chunk_with_dates_is_guarded_though_its_budget_exceeds_the_full_limit():
    language, text = TEXTS["he-dates-1"]
    assert len(text) <= Config.MAX_CHUNK_LENGTH
    assert guard.budget_seconds(text, language) * guard.TOKENS_PER_SECOND > FULL_LIMIT
    model, report = FakeModel(freezes(150), 690), guard.SpeechReport()
    assert speak(model, text, language, report) == 690
    assert report == guard.SpeechReport(regenerations=1, unresolved=0)

    model, report = FakeModel(RUNS_ON), guard.SpeechReport()
    assert speak(model, text, language, report) == FULL_LIMIT
    assert report == guard.SpeechReport(regenerations=0, unresolved=1)


def test_a_text_that_normally_fills_the_full_limit_may_reach_it():
    """Reaching the limit is no sign of a runaway there. Freezing is one at any length."""
    seconds_at_the_limit = FULL_LIMIT / guard.TOKENS_PER_SECOND
    letters = round(seconds_at_the_limit / guard.SECONDS_PER_LETTER["he"])
    for count, unresolved in ((letters - 1, 1), (letters + 1, 0)):
        model, report = FakeModel(RUNS_ON), guard.SpeechReport()
        assert speak(model, text="א" * count, report=report) == FULL_LIMIT
        assert report == guard.SpeechReport(regenerations=0, unresolved=unresolved)

    model, report = FakeModel(freezes(100), RUNS_ON), guard.SpeechReport()
    assert speak(model, text="א" * (letters + 1), report=report) == FULL_LIMIT - 100 - guard.FROZEN_TOKENS
    assert report == guard.SpeechReport(regenerations=1, unresolved=1)


def test_the_shared_model_stays_untouched():
    model = FakeModel(RUNS_ON, freezes(5), NORMAL)
    model.conds = "built-in voice"
    original = model.t3
    asyncio.run(scheduler.run_model_generate(model, text=TEXT, language_id="he", audio_prompt_path="voice.wav"))
    assert model.t3 is original
    assert not {"inference", "speech_emb", "patched_model"} & set(vars(original))
    assert model.conds == "built-in voice"


def test_every_intervention_logs_one_line_without_the_text(caplog):
    with caplog.at_level(logging.INFO, logger=guard.logger.name):
        speak(FakeModel(NORMAL))
        assert caplog.messages == []
        speak(FakeModel(RUNS_ON, DOUBTFUL, freezes(5), RUNS_ON))
        speak(FakeModel(*[freezes(5)] * 4))
        speak(FakeModel(freezes(5), freezes(5), freezes(5), 600))
    again = f"Runaway speech, generating again: language=he characters={len(TEXT)}"
    keeping = f"Runaway speech, keeping the best attempt: language=he characters={len(TEXT)}"
    cost, given = (f"{length / 25:.1f}" for length in frozen_length(5))
    doubtful = f"{DOUBTFUL / 25:.1f}"
    frozen = [f"{again} attempt={number}/4 seconds={cost} reason=frozen" for number in (1, 2, 3)]
    assert caplog.messages == [
        f"{again} attempt=1/4 seconds={BUDGET / 25:.1f} reason=no end",
        f"{again} attempt=2/4 seconds={doubtful} reason=unusually long",
        f"{again} attempt=3/4 seconds={cost} reason=frozen",
        f"{keeping} attempts=4 seconds={doubtful} reason=unusually long",
        *frozen,
        f"{keeping} attempts=4 seconds={given} reason=no end",
        *frozen,
        f"{keeping} attempts=4 seconds=24.0 reason=unusually long",
    ]
    assert {record.levelno for record in caplog.records} == {logging.WARNING}


# --- the bounds -----------------------------------------------------------------

# Longest normal clips of the two measurements of 2026-12-03 (1356 clips): per language
# the one closest to its budget, for Hebrew also one-word texts.
MEASURED = [
    ("ar-01", 2.32), ("ar-10", 4.12), ("de-02", 1.68), ("de-long-2", 17.6), ("de-long-3", 16.72),
    ("he-09", 3.04), ("he-11", 3.4), ("he-05", 2.8), ("he-15", 3.2), ("he-long-1", 20.36), ("he-long-3", 19.56),
    ("ja-07", 2.72), ("ja-11", 3.16), ("ko-08", 2.88), ("ko-09", 3.04), ("ms-08", 3.8), ("ms-11", 4.72),
    ("no-01", 1.64), ("no-11", 3.32),
    ("da-long-1", 14.96), ("el-long-2", 11.92), ("en-long-1", 11.72), ("es-long-2", 11.12), ("fi-long-1", 16.36),
    ("fr-long-2", 12.12), ("hi-long-1", 16.4), ("it-long-1", 15.48), ("nl-long-2", 12.6), ("pl-long-1", 13.28),
    ("pl-long-2", 13.48), ("pt-long-2", 15.52), ("ru-long-1", 13.72), ("sv-long-2", 16.8), ("tr-long-1", 14.24),
    ("he-dates-1", 27.16),
]  # fmt: skip


@pytest.mark.parametrize(("text_id", "seconds"), MEASURED)
def test_the_slowest_normal_clips_stay_far_below_their_budget(text_id, seconds):
    language, text = TEXTS[text_id]
    assert seconds < guard.longest_normal_seconds(text, language)
    assert seconds < 0.75 * guard.budget_seconds(text, language)


@pytest.mark.parametrize(
    ("language", "text", "seconds"),
    [
        ("de", "1984, 1997, 2003, 2026.", 6.56),
        ("de", "Am 24.11.2026 um 17:45 Uhr, Betrag EUR 1520.30, Auftrag 4711-2026-88.", 14.24),
        ("de", "BMW, KTM, DNA, USB, ABS.", 5.68),
        ("he", "1984, 1997, 2026.", 7.76),
        ("ja", "東京都港区六本木七丁目郵便局長殿", 4.2),
    ],
)
def test_digits_spelled_letters_and_kanji_get_the_time_they_take(language, text, seconds):
    """Counted as plain letters, the first four would be runaways at their normal length."""
    assert seconds < guard.longest_normal_seconds(text, language)
    assert seconds < 0.75 * guard.budget_seconds(text, language)


@pytest.mark.parametrize(
    ("text_id", "seconds"),
    [("he-18", 20.32), ("he-09", 20.32), ("he-37", 30.28), ("he-long-2", 30.28), ("he-14", 5.96),
     ("fr-long-1", 39.96), ("pl-long-1", 30.0)],
)
def test_measured_runaways_that_end_by_themselves_are_over_budget(text_id, seconds):
    language, text = TEXTS[text_id]
    assert seconds > guard.budget_seconds(text, language)


def test_a_one_word_answer_and_an_empty_text_have_a_floor():
    assert guard.budget_seconds("כן.", "he") > guard.BUDGET_PAUSE_SECONDS
    assert guard.budget_seconds("...", "he") == guard.BUDGET_PAUSE_SECONDS


def test_an_unmeasured_language_is_given_more_time_than_any_measured_one():
    for language in (None, "", "sw", "zh"):
        assert all(
            guard.budget_seconds("abc", language) > guard.budget_seconds("abc", measured)
            for measured in guard.SECONDS_PER_LETTER
        )
    assert guard.budget_seconds("abc", "HE") == guard.budget_seconds("abc", "he")


def test_guard_and_benchmark_use_the_same_rule():
    assert guard.SECONDS_PER_LETTER == bench.SECONDS_PER_CHARACTER
    mixed = ("de", "Am 24.11.2026 um 17:45 Uhr, BMW, USB."), ("ja", "東京都港区六本木七丁目12番、NHK。"), ("hi", "क़रीब ८ बजे।")
    for language, text in (*TEXTS.values(), *mixed):
        assert guard.expected_seconds(text, language) == pytest.approx(bench.expected_seconds(language, text))
        assert guard.longest_normal_seconds(text, language) == pytest.approx(bench.runaway_limit(language, text))


# --- scheduler: observer, cancellation, concurrency ---------------------------------


class Observer:
    def __init__(self) -> None:
        self.calls = []

    def inference_started(self):
        self.calls.append("started")
        return len(self.calls)

    def inference_finished(self, token, model, result, seconds):
        self.calls.append(("finished", token, model, result and result.shape))


def test_the_observer_sees_one_call_with_the_kept_audio():
    model, observer = FakeModel(RUNS_ON, RUNS_ON, NORMAL), Observer()
    own = scheduler.InferenceScheduler()
    own.set_observer(observer)
    asyncio.run(own.run_generate(model, guard.RunawayGuard(2), text=TEXT, language_id="he"))
    assert observer.calls == ["started", ("finished", 1, model, (1, NORMAL * 960))]


def test_a_cancelled_caller_gets_no_further_attempt():
    """The slot is free after the running attempt, not after two more."""
    release, running = threading.Event(), threading.Event()

    def before_attempt():
        running.set()
        assert release.wait(10)

    model = FakeModel(RUNS_ON, RUNS_ON, before_attempt=before_attempt)

    async def scenario():
        task = asyncio.create_task(scheduler.run_model_generate(model, text=TEXT, language_id="he"))
        await asyncio.to_thread(running.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done(), "the slot must stay taken while the thread still runs"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert model.t3.limits == [BUDGET]
    assert scheduler.get_inference_queue_stats()["active"] == 0


def test_an_error_of_the_model_reaches_the_caller_and_frees_the_slot():
    def before_attempt():
        raise RuntimeError("CUDA out of memory")

    with pytest.raises(RuntimeError, match="out of memory"):
        speak(FakeModel(NORMAL, before_attempt=before_attempt))
    assert scheduler.get_inference_queue_stats()["active"] == 0


class ParallelT3:
    """Freezes until every text was tried once, so all calls overlap in their attempts, token by token."""

    def __init__(self, calls: int) -> None:
        self.hp = SimpleNamespace(start_speech_token=START, stop_speech_token=STOP)
        self.barrier = threading.Barrier(calls, timeout=10)
        self.sampled = {}
        self.embedded = {}

    def speech_emb(self, tokens):
        self.embedded.setdefault(threading.get_ident(), []).append(tokens[0, -1])

    def inference(self, *, max_new_tokens, temperature, text):
        attempts = self.sampled.setdefault(text, [])
        # Every text repeats a token of its own.
        attempts.append([1000 + len(text)] * max_new_tokens if not attempts else ends(len(text)))
        self.speech_emb(Tokens([START]))
        for token in attempts[-1]:
            self.barrier.wait()
            if token != STOP:
                self.speech_emb(Tokens([token]))
        return Tokens(attempts[-1])


def test_guarded_calls_on_one_model_do_not_see_each_other():
    """Without the scheduler's single slot: the guard itself shares nothing between calls."""
    text = TEXTS["he-long-1"][1]
    # Equally long, so that the attempts of all threads run side by side to their end.
    texts = [chr(0x5D0 + number) + text[1:80] for number in range(4)]

    class Model:
        def __init__(self):
            self.t3 = ParallelT3(len(texts))

        def generate(self, *, text, language_id):
            return self.t3.inference(max_new_tokens=FULL_LIMIT, temperature=0.3, text=text)

    model = Model()
    reports = [guard.SpeechReport() for _ in texts]
    results = {}

    def call(text, report):
        results[text] = guard.RunawayGuard(2, report).generate(model, {"text": text, "language_id": "he"})

    threads = [threading.Thread(target=call, args=arguments) for arguments in zip(texts, reports)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert {text: result.values for text, result in results.items()} == dict.fromkeys(texts, ends(80))
    assert {text: len(attempts) for text, attempts in model.t3.sampled.items()} == dict.fromkeys(texts, 2)
    # The shared model embedded only what a thread sampled: its frozen token up to the limit, then its speech.
    assert list(model.t3.embedded.values()) == [
        [START, *[1080] * (guard.FROZEN_TOKENS - 1), START, *ends(80)[:-1]]
    ] * len(texts)
    assert reports == [guard.SpeechReport(regenerations=1)] * len(texts)


def test_concurrent_requests_keep_their_own_reports():
    models = [FakeModel(NORMAL), FakeModel(freezes(9), NORMAL), FakeModel(*[RUNS_ON] * 4)]
    reports = [guard.SpeechReport() for _ in models]

    async def scenario():
        await asyncio.gather(
            *(
                scheduler.run_model_generate(model, report=report, text=TEXT, language_id="he")
                for model, report in zip(models, reports)
            )
        )

    asyncio.run(scenario())
    assert [(report.regenerations, report.unresolved) for report in reports] == [(0, 0), (1, 0), (3, 1)]
    assert [model.vocoded for model in models] == [[NORMAL], [NORMAL], [BUDGET]]


# --- the speech route -------------------------------------------------------------


@pytest.fixture
def load_model(tmp_path, monkeypatch):
    """The real app's speech routes; only the voice lookup and the model are stand-ins."""
    import torch

    class AudioModel(FakeModel):
        def generate(self, **kwargs):
            return torch.zeros(super().generate(**kwargs).shape)

    voice = tmp_path / "voice.wav"
    voice.write_bytes(b"RIFF")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(speech, "resolve_voice_path_and_language", lambda _voice: (str(voice), "he"))
    monkeypatch.setattr(speech, "is_multilingual", lambda: True)
    asyncio.run(tts_cache.reset_caches())

    def load(*steps, **kwargs):
        model = AudioModel(*steps, **kwargs)
        monkeypatch.setattr(speech, "get_model", lambda: model)
        return model

    return load


@pytest.fixture
def speak_over_http(load_model):
    from fastapi.testclient import TestClient

    client = TestClient(app_main.app)

    def post(*steps, path="/v1/audio/speech", text=TEXT, conversation="one", **fields):
        model = load_model(*steps)
        body = {"input": text, "conversation_id": conversation, **fields}
        answer = client.post(path, **({"data": body} if path.endswith("upload") else {"json": body}))
        assert answer.status_code == 200, answer.text
        return answer, model

    return post


@pytest.mark.parametrize("path", ["/audio/speech", "/v1/audio/speech", "/v1/audio/speech/upload"])
def test_the_answer_says_how_often_speech_was_generated_again(speak_over_http, path):
    answer, _model = speak_over_http(NORMAL, path=path, conversation="a")
    assert answer.headers[bench.REGENERATIONS_HEADER] == "0"
    answer, model = speak_over_http(RUNS_ON, RUNS_ON, NORMAL, path=path, conversation="b")
    assert answer.headers[bench.REGENERATIONS_HEADER] == "2"
    assert model.vocoded == [NORMAL]
    assert bench.audio_seconds(answer.content) == NORMAL / 25


def test_the_regenerations_of_all_chunks_are_added_up(speak_over_http, monkeypatch):
    monkeypatch.setattr(Config, "MAX_CHUNK_LENGTH", 20)
    answer, model = speak_over_http(RUNS_ON, NORMAL, RUNS_ON, NORMAL, text=f"{TEXT} {TEXT}")
    assert answer.headers[bench.REGENERATIONS_HEADER] == "2"
    assert model.vocoded == [NORMAL, NORMAL]


@pytest.mark.parametrize("last", [RUNS_ON, 600], ids=["no end", "ended after 24 s"])
def test_a_doubted_runaway_is_not_kept_for_the_conversation(speak_over_http, last):
    """Asking again must be a new attempt, not the same broken clip from the cache."""
    answer, _model = speak_over_http(RUNS_ON, RUNS_ON, RUNS_ON, last)
    assert answer.headers[bench.REGENERATIONS_HEADER] == "3"
    answer, model = speak_over_http(NORMAL)
    assert model.vocoded == [NORMAL], "the second answer came from the cache"
    cached, model = speak_over_http()
    assert (cached.content, model.t3.limits) == (answer.content, [])
    assert cached.headers[bench.REGENERATIONS_HEADER] == "0"


def test_speech_that_is_only_a_little_slow_is_kept_for_the_conversation(speak_over_http):
    """Ended by itself within its budget every time: a slow voice, not a runaway."""
    answer, _model = speak_over_http(*[DOUBTFUL] * 4)
    cached, model = speak_over_http()
    assert (cached.content, model.t3.limits) == (answer.content, [])


@pytest.fixture
def server_port(monkeypatch):
    """The real app behind a real uvicorn: only that tells the app that a client hung up."""
    import uvicorn

    monkeypatch.setattr(speech, "DISCONNECT_POLL_SECONDS", 0.02)
    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app_main.app, lifespan="off", log_config=None, timeout_graceful_shutdown=10))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    server.should_exit = True
    thread.join(20)
    listener.close()
    assert not thread.is_alive()


def wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


@pytest.mark.parametrize("hangs_up", [True, False], ids=["hangs up", "stays"])
@pytest.mark.parametrize(
    ("path", "content_type", "encode"),
    [
        ("/v1/audio/speech", "application/json", json.dumps),
        ("/v1/audio/speech/upload", "application/x-www-form-urlencoded", urllib.parse.urlencode),
    ],
)
def test_a_plain_request_is_given_up_with_its_client(
    load_model, server_port, caplog, hangs_up, path, content_type, encode
):
    """The client leaves during the first attempt: no second one, and no further chunk."""
    release, running = threading.Event(), threading.Event()

    def before_attempt():
        running.set()
        assert release.wait(30)

    model = load_model(freezes(100), NORMAL, NORMAL, before_attempt=before_attempt)
    long_text = f"{TEXT} " * 40
    chunks = speech.split_text_into_chunks(long_text, Config.MAX_CHUNK_LENGTH)
    assert len(chunks) == 2
    body = encode({"input": long_text, "conversation_id": "one"})
    client = http.client.HTTPConnection("127.0.0.1", server_port, timeout=30)
    try:
        with caplog.at_level(logging.INFO, logger=speech.logger.name):
            client.request("POST", path, body, {"Content-Type": content_type})
            assert running.wait(10)
            if hangs_up:
                client.close()
            gone = wait_until(lambda: "Client disconnected" in caplog.text, 10 if hangs_up else 0.3)
        assert gone is hangs_up
        assert scheduler.get_inference_queue_stats()["active"] == 1, "the slot is taken while the thread runs"
        release.set()
        if hangs_up:
            assert wait_until(lambda: not scheduler.get_inference_queue_stats()["active"])
            assert len(model.t3.limits) == 1
        else:
            answer = client.getresponse()
            assert (answer.status, answer.headers[bench.REGENERATIONS_HEADER]) == (200, "1")
            assert bench.audio_seconds(answer.read()) >= 2 * NORMAL / 25
            assert model.vocoded == [NORMAL, NORMAL]
        assert wait_until(lambda: not app_status.get_tts_status()["is_processing"])
    finally:
        release.set()
        client.close()


@pytest.mark.parametrize("handler_cancelled", [False, True], ids=["client gone", "handler cancelled"])
def test_a_given_up_request_ends_only_after_its_running_attempt(load_model, tmp_path, monkeypatch, handler_cancelled):
    """The upload route deletes the uploaded voice file right after, and the attempt reads it."""
    monkeypatch.setattr(speech, "DISCONNECT_POLL_SECONDS", 0.01)
    release, running = threading.Event(), threading.Event()

    def before_attempt():
        running.set()
        assert release.wait(30)

    load_model(RUNS_ON, before_attempt=before_attempt)

    class FakeRequest:
        async def is_disconnected(self):
            return running.is_set() and not handler_cancelled

    async def scenario():
        answer = asyncio.create_task(
            speech._answer_complete_speech(
                FakeRequest(), text=TEXT, voice_sample_path=str(tmp_path / "voice.wav"), conversation_id="one"
            )
        )
        await asyncio.to_thread(running.wait, 10)
        if handler_cancelled:
            answer.cancel()
        await asyncio.sleep(0.1)
        waited = not answer.done()
        release.set()
        done, _pending = await asyncio.wait({answer}, timeout=10)
        assert done and waited
        assert answer.cancelled() is handler_cancelled
        # Not an error status: the metrics middleware would count a synthesis error.
        assert handler_cancelled or answer.result().status_code == 204

    asyncio.run(scenario())


def test_an_error_of_the_model_is_the_answer_of_a_plain_request(load_model):
    from fastapi.testclient import TestClient

    def before_attempt():
        raise RuntimeError("CUDA out of memory")

    load_model(NORMAL, before_attempt=before_attempt)
    answer = TestClient(app_main.app).post("/v1/audio/speech", json={"input": TEXT, "conversation_id": "one"})
    assert (answer.status_code, answer.json()["error"]["type"]) == (500, "generation_error")


def test_a_request_cancelled_in_the_queue_is_no_longer_called_running(load_model, tmp_path):
    load_model()

    async def scenario():
        conversation = await tts_cache.get_conversation_state("one")
        async with conversation.lock:
            waiting = asyncio.create_task(
                speech.generate_speech_internal(
                    text=TEXT, voice_sample_path=str(tmp_path / "voice.wav"), conversation_id="one"
                )
            )
            await asyncio.sleep(0.05)
            assert app_status.get_tts_status()["is_processing"]
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert not app_status.get_tts_status()["is_processing"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("path", "fields"),
    [
        ("/v1/audio/speech/stream", {}),
        ("/v1/audio/speech/stream/upload", {}),
        ("/v1/audio/speech", {"stream_format": "sse"}),
        ("/v1/audio/speech/upload", {"stream_format": "sse"}),
    ],
)
def test_the_streaming_routes_are_guarded_too(speak_over_http, path, fields):
    answer, model = speak_over_http(RUNS_ON, NORMAL, path=path, **fields)
    assert model.vocoded == [NORMAL]
    assert bench.REGENERATIONS_HEADER not in answer.headers


# --- pinned upstream ------------------------------------------------------------

UPSTREAM_PROBE = r'''
import importlib.metadata, json, sys
source, repo = sys.argv[1:]
sys.path[:0] = [source, repo]
# The source tree is not installed, so it has no metadata of its own.
version = importlib.metadata.version
importlib.metadata.version = lambda name: "0" if name == "chatterbox-tts" else version(name)

import torch
from types import SimpleNamespace
from chatterbox.models.t3 import T3, llama_configs
from chatterbox.models.t3.modules.cond_enc import T3Cond
from chatterbox.models.t3.modules.t3_config import T3Config
from chatterbox.mtl_tts import ChatterboxMultilingualTTS, Conditionals
from app.core.runaway_guard import RunawayGuard, SpeechReport

# One thin layer instead of 30; the width stays, upstream's perceiver hard-codes it.
llama_configs.LLAMA_CONFIGS["Llama_520M"].update(intermediate_size=64, num_hidden_layers=1)
torch.manual_seed(1)
t3 = T3(T3Config.multilingual()).eval()
stop = t3.hp.stop_speech_token
ends, steps = [], []
modules = set(t3._modules)

def follow_the_plan(_module, inputs, logits):
    """Step 1 of an attempt is the forward pass over the whole prompt."""
    if inputs[0].shape[1] > 1:
        steps.append(0)
    steps[-1] += 1
    end, frozen_from = ends[len(steps) - 1]
    logits = logits.clone()
    logits[..., stop] = 1e9 if steps[-1] == end else -1e9
    if frozen_from and steps[-1] > frozen_from:
        logits[..., 4137] = 1e8
    return logits

t3.speech_head.register_forward_hook(follow_the_plan)

class Vocoder:
    def __init__(self):
        self.tokens = []
    def inference(self, *, speech_tokens, ref_dict):
        self.tokens.append(int(speech_tokens.shape[-1]))
        return torch.zeros(1, speech_tokens.shape[-1] * 960), None

def run(planned, retries):
    ends[:], steps[:] = planned, []
    vocoder = Vocoder()
    conds = Conditionals(T3Cond(
        speaker_emb=torch.zeros(1, 256), cond_prompt_speech_tokens=torch.zeros(1, 150, dtype=torch.long),
        emotion_adv=0.5 * torch.ones(1, 1, 1)), {})
    tokenizer = SimpleNamespace(text_to_tokens=lambda text, language_id: torch.ones(1, 5, dtype=torch.long))
    model = ChatterboxMultilingualTTS.__new__(ChatterboxMultilingualTTS)
    model.__dict__.update(t3=t3, s3gen=vocoder, tokenizer=tokenizer, device="cpu", conds=conds, sr=24000,
                          watermarker=SimpleNamespace(apply_watermark=lambda wav, sample_rate: wav))
    report = SpeechReport()
    with torch.no_grad():
        audio = RunawayGuard(retries, report).generate(model, dict(text="x.", language_id="he", temperature=0.3))
    assert model.t3 is t3 and not {"inference", "speech_emb"} & set(vars(t3))
    assert set(t3._modules) == modules, "upstream's loop stored something on the shared model"
    return dict(attempts=list(steps), vocoded=vocoder.tokens, samples=audio.shape[-1],
                regenerations=report.regenerations, unresolved=report.unresolved)

RUNS_ON, NORMAL, FREEZES = (0, 0), (40, 0), (0, 12)
print(json.dumps([run([RUNS_ON, FREEZES, NORMAL], 2), run([NORMAL], 2), run([RUNS_ON] * 3, 2), run([FREEZES] * 3, 2)]))
'''


@pytest.mark.store
def test_the_guard_reaches_the_pinned_upstream_model(tmp_path):
    """Real generate() and real T3.inference(): an upstream that names a thing
    differently would switch the guard off without any error."""
    (item,) = [i for i in json.loads(MANIFEST.read_text(encoding="utf-8"))["items"] if i["name"] == "chatterbox-src"]
    store = Path(os.environ.get("ARTIFACT_STORE") or REPO / "artifact-store")
    archive = store / item["dir"] / item["files"][0]["path"]
    assert archive.is_file(), "store incomplete: run tools/artifact-store/fetch.py ensure --item chatterbox-src"
    with tarfile.open(archive) as source:
        source.extractall(tmp_path, filter="data")
    (root,) = tmp_path.iterdir()
    done = subprocess.run(
        [sys.executable, "-B", "-c", UPSTREAM_PROBE, str(root / "src"), str(REPO)],
        cwd=tmp_path, env={**os.environ, "HF_HUB_OFFLINE": "1", "CUDA_VISIBLE_DEVICES": ""},
        capture_output=True, text=True, check=False, timeout=300,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr[-3000:]
    spoken_again, normal, rambles, freezes = json.loads(done.stdout.splitlines()[-1])
    budget = round(guard.budget_seconds("x.", "he") * guard.TOKENS_PER_SECOND)

    # An attempt without the end token takes one forward pass more than it gives tokens;
    # a frozen one is stopped before that pass. The vocoder call drops no token of either.
    frozen = 12 + guard.FROZEN_TOKENS
    assert spoken_again["attempts"] == [budget + 1, frozen, 40]
    assert (spoken_again["vocoded"], spoken_again["regenerations"]) == ([39], 2)
    assert normal == {**normal, "attempts": [40], "vocoded": [39], "regenerations": 0}
    assert rambles["attempts"] == [budget + 1, budget + 1, FULL_LIMIT - 2 * budget + 1]
    assert (rambles["vocoded"], rambles["unresolved"]) == ([budget], 1)
    assert rambles["samples"] == (budget - 1) * 960
    assert freezes["attempts"] == [frozen] * 3
    assert (freezes["vocoded"], freezes["unresolved"]) == ([12 + 1 + guard.KEPT_REPETITIONS], 1)
