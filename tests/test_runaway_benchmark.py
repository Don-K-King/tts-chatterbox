"""tools/runaway-benchmark: the runaway rule, the statistics and a whole run against a local stand-in.

The stand-in is an HTTP server on 127.0.0.1 that behaves like the service in the
points the tool relies on, its conversation cache included. Clip lengths in the
rule cases are measured ones.
"""

from __future__ import annotations

import importlib.util
import io
import json
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "runaway-benchmark" / "runaway_benchmark.py"

_spec = importlib.util.spec_from_file_location("runaway_benchmark", TOOL)
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)

CORPUS = bench.load_corpus()
# The languages with few runaways, and Hebrew with dates: a file of its own, so that
# measurements of the first corpus stay comparable.
LANGUAGES = bench.load_corpus(bench.CORPUS.with_name("corpus-languages.json"))
TEXTS = {
    entry["id"]: (language, entry["text"])
    for corpus in (CORPUS, LANGUAGES)
    for language, entries in corpus.items()
    for entry in entries
}


@pytest.fixture(autouse=True)
def check_api_health():
    """Replaces the session-wide live-server check of conftest.py: these cases need no server."""
    yield


# --- the rule ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text_id", "seconds", "runaway"),
    [
        ("he-18", 39.96, True),
        ("he-39", 30.28, True),
        ("he-37", 20.32, True),
        ("he-04", 3.96, True),
        ("he-04", 0.84, False),
        ("he-24", 5.16, False),
        ("he-long-2", 39.64, True),
        ("he-long-2", 30.28, True),
        ("he-long-2", 20.0, False),
        ("de-long-2", 17.1, False),
        ("de-long-2", 30.3, True),
        ("ar-05", 39.96, True),
        ("ar-01", 2.3, False),
        ("ja-07", 3.0, False),
        ("ms-09", 5.0, False),
        ("fr-long-1", 39.96, True),
        ("fr-long-1", 13.12, False),
        ("pl-long-1", 30.0, True),
        ("it-long-1", 15.48, False),
        ("he-dates-1", 39.96, True),
        ("he-dates-1", 27.16, False),
    ],
)
def test_the_rule_on_measured_clips(text_id, seconds, runaway):
    assert bench.is_runaway(*TEXTS[text_id], seconds) is runaway


@pytest.mark.parametrize(
    ("text_id", "speech", "lost"),
    [("fr-long-1", 3.7, True), ("pl-long-1", 4.0, True), ("it-long-1", 10.4, False), ("he-dates-1", 22.0, False),
     ("he-37", 0.3, True), ("he-long-1", 2.0, True), ("he-long-3", 5.6, True), ("ar-09", 0.5, True),
     ("he-07", 0.3, False), ("he-long-1", 16.7, False), ("de-04", 1.4, False), ("ja-05", 1.7, False)],
)  # fmt: skip
def test_lost_speech_on_measured_clips(text_id, speech, lost):
    assert bench.is_speech_lost(*TEXTS[text_id], speech) is lost


@pytest.mark.parametrize(
    ("text_id", "seconds", "cut"),
    [("he-22", 1.4, True), ("he-long-1", 13.0, True), ("he-long-2", 8.76, True), ("he-long-3", 6.64, True),
     ("he-34", 1.84, True), ("he-34", 2.56, True),
     ("he-37", 3.08, False), ("he-39", 3.84, False), ("he-long-2", 14.88, False), ("it-long-1", 11.84, False),
     ("it-11", 3.24, False), ("ru-long-2", 11.56, False), ("de-long-1", 14.12, False), ("he-dates-1", 17.96, False),
     ("he-01", 0.6, False)],
)  # fmt: skip
def test_cut_speech_on_measured_clips(text_id, seconds, cut):
    """The first six stop in the middle of their text by transcription, the others are the shortest complete ones."""
    assert bench.is_cut_short(*TEXTS[text_id], seconds) is cut


@pytest.mark.parametrize(
    ("language", "text", "seconds"),
    [
        ("ko", "저는 Microsoft Word와 Google Chrome을 사용합니다.", 2.88),
        ("hi", "मैंने Microsoft Word और Google Chrome खोला।", 3.72),
        ("ja", "彼はFacebook MessengerとInstagramで連絡しました。", 3.6),
        ("fr", "Ils étaient beaucoup trop nombreux devant les grands immeubles.", 2.88),
        ("en", "Throughout the night, though, the neighbours brought us through it.", 2.8),
    ],
)
def test_text_that_is_spoken_fast_is_not_cut(language, text, seconds):
    """Latin words between other letters, and words with many silent letters, at their shortest measured length."""
    assert not bench.is_cut_short(language, text, seconds)


def test_the_time_of_the_letters_alone():
    letter = bench.SECONDS_PER_CHARACTER
    assert bench.least_seconds("de", "USB, 12 Uhr.") == pytest.approx(8 * letter["de"])
    assert bench.least_seconds("he", "הוא WhatsApp") == pytest.approx(3 * letter["he"] + 8 * letter["en"])


def test_a_runaway_without_its_silence_still_counts_as_lost():
    row = bench.figures([_record("he-long-1", 1, 2.5, speech_seconds=2.0)])
    assert (row["runaways"], row["speech_lost"]) == (0, 1)


def test_sound_and_the_longest_pause_of_a_clip():
    windows = bench.sound_windows(_wav(3.0, sound=1.2))
    assert len(windows) == 30
    assert bench.sound_seconds(windows) == pytest.approx(1.2)
    assert bench.longest_pause(windows) == pytest.approx(1.8)
    assert bench.longest_pause([False, True, False, False, True, False]) == pytest.approx(0.2)
    assert bench.longest_pause([True, True]) == 0
    assert bench.sound_seconds(bench.sound_windows(_wav(3.0))) == 0


def test_letters_take_the_rate_of_the_language_and_digits_their_own_time():
    letter = bench.SECONDS_PER_CHARACTER["de"]
    assert bench.expected_seconds("de", "Um 8 Uhr, ja?") == pytest.approx(7 * letter + 0.5)
    assert bench.expected_seconds("de", "USB, usb.") == pytest.approx(3 * 0.35 + 3 * letter)
    assert bench.expected_seconds("ja", "東京です") == pytest.approx(2 * 0.25 + 2 * 0.135)
    pointed = "שָלוֹם"  # shalom with vowel points
    assert bench.expected_seconds("he", pointed) == pytest.approx(4 * bench.SECONDS_PER_CHARACTER["he"])


def test_every_text_can_run_away_below_the_token_limit():
    """A limit at or above 40 s could never flag a clip that hits the model's cap (39.96 s)."""
    assert max(bench.runaway_limit(*text) for text in TEXTS.values()) < 39.9


# --- the corpus --------------------------------------------------------------


def test_the_corpus_has_its_languages_and_sizes():
    assert set(CORPUS) == {"he", "de", "ja", "ko", "ms", "no", "ar"}
    assert set(CORPUS) | set(LANGUAGES) == set(bench.SECONDS_PER_CHARACTER)
    counted = {lang: [e for e in entries if "-long-" not in e["id"]] for lang, entries in CORPUS.items()}
    assert len(counted["he"]) >= 30
    assert all(len(entries) >= 10 for entries in counted.values())
    assert all(len(e["text"].split()) <= 15 for e in counted["he"])
    assert sum(len(e["text"].split()) == 1 for e in counted["he"]) >= 5
    assert [len(CORPUS[lang]) - len(counted[lang]) for lang in ("de", "he")] == [3, 3]


def test_the_language_corpus_holds_ten_short_and_two_long_texts_per_language():
    """What a speaking rate is measured with, and the length where the other languages run away too."""
    assert LANGUAGES.keys() & CORPUS.keys() == {"he"}
    for language, entries in LANGUAGES.items():
        long = [entry for entry in entries if "-long-" in entry["id"]]
        assert (len(entries) - len(long), len(long)) == ((1, 0) if language == "he" else (11, 2))


def test_texts_are_unique_and_fit_one_chunk():
    assert len(TEXTS) == sum(len(entries) for corpus in (CORPUS, LANGUAGES) for entries in corpus.values())
    assert len(set(TEXTS.values())) == len(TEXTS)
    assert max(len(text) for _, text in TEXTS.values()) <= 280
    assert all(len(text) >= 180 for text_id, (_, text) in TEXTS.items() if "-long-" in text_id)


# --- the statistics ----------------------------------------------------------


def test_fisher_exact_against_known_values():
    # Fisher's tea tasting table, the textbook table of 1 in 10 against 11 in 14, two counted by hand.
    assert bench.fisher_exact(3, 4, 1, 4) == pytest.approx(0.4857142857)
    assert bench.fisher_exact(1, 10, 11, 14) == pytest.approx(0.0027594562)
    assert bench.fisher_exact(0, 40, 0, 40) == 1.0
    assert bench.fisher_exact(5, 5, 0, 5) == bench.fisher_exact(0, 5, 5, 5) == pytest.approx(2 / 252)


def test_percentile_interpolates():
    assert bench.percentile([4, 1, 3, 2], 50) == 2.5
    assert bench.percentile([7], 95) == 7
    assert bench.percentile(range(101), 95) == 95


def _record(text_id, run, seconds, **changes):
    language, text = TEXTS[text_id]
    record = {
        "language": language, "text_id": text_id, "text": text, "run": run, "voice": f"{language}_pat",
        "voice_known": True, "parameters": {"temperature": 0.3}, "audio_seconds": seconds, "speech_seconds": seconds, "wall_seconds": 1.0,
        "runaway": False, "regenerations": None, "error": None,
    }  # fmt: skip
    return {**record, **changes}


def test_figures_judge_the_seconds_not_the_stored_flag():
    row = bench.figures([_record("he-18", 1, 39.96), _record("he-18", 2, 2.4, runaway=True)])
    assert (row["clips"], row["runaways"]) == (2, 1)
    assert row["normal_max"] < 1 < row["runaway_min"]


def test_regenerations_are_unknown_unless_the_service_told():
    assert bench.figures([_record("he-18", 1, 2.4)])["regenerations"] is None
    told = [_record("he-18", run, 2.4, regenerations=count) for run, count in enumerate((0, 2, 1), 1)]
    assert (bench.figures(told)["regenerated"], bench.figures(told)["regenerations"]) == (2, 3)


def test_the_longest_pause_is_unknown_in_a_file_from_before_it_was_measured():
    old, new = _record("he-18", 1, 2.4), _record("he-18", 2, 2.4, pause_seconds=0.7)
    assert bench.figures([old])["pause_max"] is None
    assert bench.figures([old, new])["pause_max"] == 0.7


def test_a_failed_request_counts_as_error_and_not_as_clip():
    row = bench.figures([_record("he-18", 1, 2.4), _record("he-18", 2, None, error="HTTP 500")])
    assert (row["clips"], row["errors"], row["audio_median"]) == (1, 1, 2.4)
    assert bench.figures([_record("he-18", 1, None, error="HTTP 500")])["audio_median"] is None


def _write(path, records):
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return str(path)


def test_compare_prints_rates_and_p(tmp_path, capsys):
    before = [_record("he-18", run, 39.96 if run <= 10 else 2.4) for run in range(1, 21)]
    before[0]["speech_seconds"] = 0.1
    before[1]["audio_seconds"] = 1.1
    after = [_record("he-18", run, 2.4, regenerations=1) for run in range(1, 21)]
    files = _write(tmp_path / "b.jsonl", before), _write(tmp_path / "a.jsonl", after)
    assert bench.main(["compare", *files]) == 0
    old, new = [line for line in capsys.readouterr().out.splitlines() if line.startswith("| he ")]
    assert old.startswith("| he | before | 45.0 % |  |  |  | 20 | 0 | 9 | 1 | 1 |")
    assert new.startswith("| he | after | 0.0 % | 0.00123 | 1 | 1 | 20 | 0 | 0 | 0 | 0 |")
    assert new.endswith("| 20 | 20 |")


@pytest.mark.parametrize("change", [{"voice": "other"}, {"parameters": {"temperature": 0.8}}, {"run": 9}])
def test_compare_refuses_two_different_measurements(tmp_path, capsys, change):
    files = (
        _write(tmp_path / "b.jsonl", [_record("he-18", 1, 2.4)]),
        _write(tmp_path / "a.jsonl", [{**_record("he-18", 1, 2.4), **change}]),
    )
    assert bench.main(["compare", *files]) == 1
    assert "differ in 2 clips" in capsys.readouterr().err


# --- a whole run -------------------------------------------------------------


def _wav(seconds, sound=0.0):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(1000)
        clip.writeframes(b"\x00\x10" * round(sound * 1000) + b"\0\0" * round((seconds - sound) * 1000))
    return buffer.getvalue()


class StandIn(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        self.requests = []
        self.synthesised = 0
        self.cache = {}
        self.status = 200
        self.headers = {}
        self.seconds = 1.0
        self.revision = "r1"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body, headers=()):
        self.send_response(status)
        for name, value in dict(headers).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        pages = {
            "/health": {"model_loaded": True, "model_info": {"model_revision": self.server.revision}},
            "/v1/config": {"api_info": {"version": "1"}},
            "/v1/voices/he_pat": {},
        }
        page = pages.get(self.path)
        self.answer(404 if page is None else 200, json.dumps(page).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, body))
        if self.server.status != 200:
            return self.answer(self.server.status, b"{}")
        key = (body["conversation_id"], body["voice"], body["language"], body["input"])
        if key not in self.server.cache:
            self.server.synthesised += 1
            self.server.cache[key] = _wav(self.server.seconds)
        return self.answer(200, self.server.cache[key], self.server.headers)


@pytest.fixture
def service():
    server = StandIn()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def call(service, tmp_path):
    corpus = tmp_path / "corpus.json"
    texts = {"he": [{"id": "he-a", "text": "כן."}, {"id": "he-b", "text": "לא."}],
             "ko": [{"id": "ko-a", "text": "네."}]}  # fmt: skip
    corpus.write_text(json.dumps(texts), encoding="utf-8")
    output = tmp_path / "out.jsonl"

    def run(*extra, label="build-1"):
        base = ["run", "--url", service.url, "--output", str(output), "--label", label, "--corpus", str(corpus)]
        return bench.main([*base, *extra]), bench.read_records(output) if output.exists() else []

    return run


def test_every_clip_is_a_synthesis_of_its_own(service, call):
    status, records = call("--runs", "2", "--runs-for", "he=3")
    assert status == 0
    assert [(r["text_id"], r["run"]) for r in records] == [
        ("he-a", 1), ("he-b", 1), ("ko-a", 1), ("he-a", 2), ("he-b", 2), ("ko-a", 2), ("he-a", 3), ("he-b", 3),
    ]  # fmt: skip
    assert service.synthesised == len(service.requests) == len({r["request"] for r in records}) == 8
    path, body = service.requests[0]
    assert path == "/audio/speech"
    assert (body["voice"], body["language"]) == ("he_pat", "he")
    assert (body["temperature"], body["cfg_weight"], body["exaggeration"]) == (0.3, 0.5, 0.5)
    assert {r["language"]: r["voice_known"] for r in records} == {"he": True, "ko": False}


def test_a_record_holds_the_clip(service, call, tmp_path):
    service.seconds = 12.5
    service.headers = {"X-Speech-Regenerations": "2"}
    _, records = call("--runs", "1", "--audio-dir", str(tmp_path / "audio"))
    first = records[0]
    assert (first["audio_seconds"], first["runaway"], first["regenerations"], first["error"]) == (12.5, True, 2, None)
    assert (first["speech_seconds"], first["pause_seconds"]) == (0, 12.5)
    assert first["wall_seconds"] >= 0
    assert (first["label"], first["service"]["model_revision"]) == ("build-1", "r1")
    assert bench.audio_seconds((tmp_path / "audio" / "he-a_run01.wav").read_bytes()) == 12.5


def test_a_stopped_run_goes_on_without_repeating(service, call):
    assert call("--runs", "1")[0] == 0
    status, records = call("--runs", "2")
    assert status == 0
    assert len(records) == len(service.requests) == 6
    assert call("--runs", "3", "--max-seconds", "0.000001")[0] == 3


def test_a_file_of_another_build_is_not_continued(service, call, capsys):
    call("--runs", "1")
    assert call("--runs", "2", label="build-2")[0] == 1
    assert call("--runs", "2", "--temperature", "0.8")[0] == 1
    service.revision = "r2"
    assert call("--runs", "2")[0] == 1
    assert capsys.readouterr().err.count("holds clips of another service, label or setting") == 3
    assert len(service.requests) == 3


def test_failed_requests_are_recorded_and_end_the_run(service, call):
    service.status = 500
    status, records = call("--runs", "2")
    assert status == 1
    assert [(r["error"], r["audio_seconds"], r["runaway"]) for r in records] == [("HTTP 500", None, None)] * 3


def test_a_dead_service_ends_the_run_with_an_error(service, call, capsys):
    service.shutdown()
    service.server_close()
    assert call("--runs", "1") == (1, [])
    assert "runaway-benchmark:" in capsys.readouterr().err
