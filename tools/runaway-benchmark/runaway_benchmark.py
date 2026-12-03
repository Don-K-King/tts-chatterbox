#!/usr/bin/env python3
"""Measures how often the running service speaks on after the end of a text (a "runaway").

The autoregressive speech model sometimes misses the end of a sentence and
generates on up to its token limit (40 s of audio). This tool speaks a fixed
corpus through a running service and appends one JSON line per clip; it then
compares two such files, so that a change of the service is proven by numbers.

  run      speak the corpus, append to a JSONL file (resumes where it stopped)
  summary  figures of one result file
  compare  figures of two result files side by side, with an exact Fisher test

Standard library only. README.md beside this file explains the runaway rule.
"""

from __future__ import annotations

import argparse
import array
import io
import itertools
import json
import math
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

CORPUS = Path(__file__).resolve().parent / "corpus.json"
# /audio/speech and /v1/audio/speech are one route of the service; the admin
# frontend's proxy cuts /v1/ after 60 s, /audio/ only after 300 s.
SPEECH_PATH = "/audio/speech"
# How a service tells that it threw away an attempt and generated again.
# An answer without this header says nothing: the record then holds null.
REGENERATIONS_HEADER = "X-Speech-Regenerations"
MAX_CONSECUTIVE_ERRORS = 3

# Measured speaking rate per language: the slope of clip seconds over spoken
# characters (median of all pairwise slopes, which runaways do not move), or the
# median rate of the long texts where that is higher.
SECONDS_PER_CHARACTER = {
    "ar": 0.07, "da": 0.09, "de": 0.07, "el": 0.07, "en": 0.06, "es": 0.065, "fi": 0.085,
    "fr": 0.065, "he": 0.105, "hi": 0.17, "it": 0.08, "ja": 0.135, "ko": 0.12, "ms": 0.08,
    "nl": 0.07, "no": 0.065, "pl": 0.075, "pt": 0.085, "ru": 0.085, "sv": 0.085, "tr": 0.085,
}  # fmt: skip
# Read as whole words in every language: digits, the letters of a spelled word (USB), kanji.
SECONDS_PER_DIGIT = 0.5
SECONDS_PER_SPELLED_LETTER = 0.35
SECONDS_PER_IDEOGRAPH = 0.25
# Normal clips stay within 1.2 times the rate, plus 0.6 to 1.4 s of start and end
# silence; the offset leaves one more second for a pause inside a short answer.
LIMIT_FACTOR = 1.3
LIMIT_OFFSET_SECONDS = 2.5
# Share of the expected speaking time below which words are missing for certain.
LOST_FACTOR = 0.5
# Share of the time of its letters alone below which a clip ended before its text did.
CUT_FACTOR = 0.75
# Names and brands in Latin letters are spoken at the pace of English there.
NOT_LATIN = {"ar", "el", "he", "hi", "ja", "ko", "ru"}
# A window of a clip is sound above this level (-40 dB of full scale).
SOUND_WINDOW_SECONDS = 0.1
SOUND_LEVEL = 0.01


def expected_seconds(language: str, text: str) -> float:
    """Letters and digits count; punctuation, spaces and combining vowel signs take no time of their own."""
    rate = SECONDS_PER_CHARACTER[language]
    seconds = 0.0
    for word in text.split():
        letters = [char for char in word if unicodedata.category(char)[0] == "L"]
        spelled = len(letters) > 1 and word.isupper()
        for char in letters:
            if "\u4e00" <= char <= "\u9fff":
                seconds += max(rate, SECONDS_PER_IDEOGRAPH)
            else:
                seconds += max(rate, SECONDS_PER_SPELLED_LETTER) if spelled else rate
        seconds += SECONDS_PER_DIGIT * sum(unicodedata.category(char)[0] == "N" for char in word)
    return seconds


def runaway_limit(language: str, text: str) -> float:
    """Seconds above which a clip of this text is a runaway."""
    return LIMIT_OFFSET_SECONDS + LIMIT_FACTOR * expected_seconds(language, text)


def is_runaway(language: str, text: str, audio_seconds: float) -> bool:
    """The one rule that calls a clip a runaway.

    A clip is judged against its own text, not against the model's 40 s cap:
    runaways also end at 4, 20 or 30 s, and a long Hebrew text needs 20 s.
    """
    return audio_seconds > runaway_limit(language, text)


def is_speech_lost(language: str, text: str, speech_seconds: float) -> bool:
    """Too little sound for the text, whatever the clip length.

    Many runaways are a few words and then silence. A service that only cut the
    silence off would pass is_runaway() with most of the text still missing.
    """
    return speech_seconds < LOST_FACTOR * expected_seconds(language, text)


def least_seconds(language: str, text: str) -> float:
    """The time of the letters alone. A digit or the U of USB counts as one: they take longer, but how much varies."""
    spoken = [char for char in text if unicodedata.category(char)[0] in "LN"]
    latin = sum("LATIN" in unicodedata.name(char, "") for char in spoken) if language in NOT_LATIN else 0
    return SECONDS_PER_CHARACTER[language] * (len(spoken) - latin) + SECONDS_PER_CHARACTER["en"] * latin


def is_cut_short(language: str, text: str, audio_seconds: float) -> bool:
    """The clip ended in the middle of its text, its own silence included."""
    return audio_seconds < CUT_FACTOR * least_seconds(language, text)


def load_corpus(path: Path = CORPUS) -> dict[str, list[dict[str, str]]]:
    return json.loads(path.read_text(encoding="utf-8"))


def audio_seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as clip:
        return clip.getnframes() / clip.getframerate()


def sound_windows(wav: bytes) -> list[bool]:
    """Per window of the clip whether it is not silent."""
    with wave.open(io.BytesIO(wav)) as clip:
        if (clip.getnchannels(), clip.getsampwidth()) != (1, 2):
            raise ValueError("expected a mono 16-bit WAV")
        samples = array.array("h", clip.readframes(clip.getnframes()))
        size = round(clip.getframerate() * SOUND_WINDOW_SECONDS)
    if sys.byteorder == "big":
        samples.byteswap()
    threshold = (SOUND_LEVEL * 32768) ** 2
    windows = (samples[start : start + size] for start in range(0, len(samples), size))
    return [sum(sample * sample for sample in window) > threshold * len(window) for window in windows]


def sound_seconds(windows: Iterable[bool]) -> float:
    return sum(windows) * SOUND_WINDOW_SECONDS


def longest_pause(windows: Iterable[bool]) -> float:
    """The longest silence of a clip, its start and end included."""
    return max((len(list(run)) for loud, run in itertools.groupby(windows) if not loud), default=0) * SOUND_WINDOW_SECONDS


def read_records(path: Path) -> list[dict[str, Any]]:
    """The records of a result file; a last line cut off by a kill is not a record."""
    records = []
    lines = path.read_text(encoding="utf-8").split("\n")
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if number != len(lines):
                raise ValueError(f"{path}:{number}: not a JSON line") from None
    return records


# --- run ---------------------------------------------------------------------


def get_json(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=15) as answer:
        return json.load(answer)


def service_identity(base: str) -> dict[str, Any]:
    """What the service says about itself. It names no build: that is --label."""
    health = get_json(f"{base}/health")
    if not health.get("model_loaded"):
        raise RuntimeError(f"the service at {base} has no model loaded: {health.get('initialization_state')}")
    info = health.get("model_info") or {}
    keys = ("variant", "package_version", "upstream_commit", "model_revision", "device")
    identity = {key: info.get(key) for key in keys}
    identity["api_version"] = get_json(f"{base}/v1/config")["api_info"]["version"]
    return identity


def voice_is_known(base: str, voice: str) -> bool:
    """False: the service answers with its default voice sample instead."""
    try:
        get_json(f"{base}/v1/voices/{urllib.parse.quote(voice)}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise
    return True


def schedule(
    corpus: dict[str, list[dict[str, str]]], runs: dict[str, int], done: set[tuple[str, int]]
) -> Iterator[tuple[int, str, dict[str, str]]]:
    """Whole rounds over all languages, so an interrupted measurement stays balanced."""
    for run in range(1, max(runs.values(), default=0) + 1):
        for language, entries in corpus.items():
            if run <= runs.get(language, 0):
                for entry in entries:
                    if (entry["id"], run) not in done:
                        yield run, language, entry


def speak(base: str, payload: dict[str, Any], timeout: float) -> tuple[Optional[bytes], dict[str, Any]]:
    """One request. An HTTP error is a result; a dead connection is raised."""
    request = urllib.request.Request(
        base + SPEECH_PATH, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            told = answer.headers.get(REGENERATIONS_HEADER)
            return answer.read(), {"regenerations": int(told) if told is not None else None, "error": None}
    except urllib.error.HTTPError as error:
        return None, {"regenerations": None, "error": f"HTTP {error.code}"}


def run_benchmark(args: argparse.Namespace) -> int:
    base = args.url.rstrip("/")
    corpus = load_corpus(args.corpus)
    runs = {language: args.runs for language in corpus}
    runs.update({language: int(count) for language, count in args.runs_for})
    voices = {language: f"{language}_pat" for language in corpus}
    voices.update(dict(args.voice))
    for language in list(runs) + list(voices):
        if language not in corpus:
            raise ValueError(f"the corpus has no language {language!r}")
        if language not in SECONDS_PER_CHARACTER:
            raise ValueError(f"no speaking rate for language {language!r}: measure it, see README.md")
    identity = service_identity(base)
    parameters = {
        "temperature": args.temperature,
        "cfg_weight": args.cfg_weight,
        "exaggeration": args.exaggeration,
    }

    done: set[tuple[str, int]] = set()
    if args.output.exists():
        earlier = read_records(args.output)
        if args.output.stat().st_size and not args.output.read_bytes().endswith(b"\n"):
            raise ValueError(f"{args.output} ends in a cut-off line: remove that line first")
        for record in earlier:
            settings = (record["label"], record["service"], record["parameters"], record["voice"])
            if settings != (args.label, identity, parameters, voices[record["language"]]):
                raise ValueError(f"{args.output} holds clips of another service, label or setting")
            done.add((record["text_id"], record["run"]))

    known = {language: voice_is_known(base, voices[language]) for language in corpus if runs[language]}
    for language, is_known in known.items():
        if not is_known:
            print(f"{language}: voice {voices[language]} unknown, the service uses its default sample", file=sys.stderr)
    if args.audio_dir:
        args.audio_dir.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    errors = spoken = 0
    with args.output.open("a", encoding="utf-8") as output:
        for run, language, entry in schedule(corpus, runs, done):
            if args.max_seconds and time.monotonic() - started > args.max_seconds:
                print(f"stopped after {spoken} clips: --max-seconds; the same call goes on")
                return 3
            # The service answers a text it already spoke in a conversation from
            # its cache: only a conversation of its own makes a clip a synthesis.
            payload = {
                "input": entry["text"],
                "conversation_id": f"benchmark-{uuid.uuid4().hex}",
                "voice": voices[language],
                "language": language,
                "response_format": "wav",
                **parameters,
            }
            before = time.monotonic()
            wav, answer = speak(base, payload, args.timeout)
            wall = time.monotonic() - before
            seconds = audio_seconds(wav) if wav is not None else None
            windows = sound_windows(wav) if wav is not None else None
            record = {
                "label": args.label,
                "service": identity,
                "parameters": parameters,
                "voice": voices[language],
                "voice_known": known[language],
                "language": language,
                "text_id": entry["id"],
                "text": entry["text"],
                "run": run,
                "request": payload["conversation_id"],
                "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "audio_seconds": seconds if seconds is None else round(seconds, 3),
                "speech_seconds": None if windows is None else round(sound_seconds(windows), 1),
                "pause_seconds": None if windows is None else round(longest_pause(windows), 1),
                "wall_seconds": round(wall, 3),
                "runaway": None if seconds is None else is_runaway(language, entry["text"], seconds),
                **answer,
            }
            if wav is not None and args.audio_dir:
                (args.audio_dir / f"{entry['id']}_run{run:02d}.wav").write_bytes(wav)
            output.write(json.dumps(record, ensure_ascii=False) + "\n")
            output.flush()
            spoken += 1
            errors = errors + 1 if answer["error"] else 0
            if record["runaway"] or answer["error"]:
                print(f"{entry['id']} run {run}: {answer['error'] or f'runaway, {seconds:.1f} s'}", flush=True)
            if errors == MAX_CONSECUTIVE_ERRORS:
                print(f"{errors} failed requests in a row: stopped", file=sys.stderr)
                return 1
    print(f"complete: {spoken} clips spoken in this call, {len(done)} before")
    return 0


# --- summary and compare -----------------------------------------------------


def percentile(values: Sequence[float], percent: float) -> float:
    """Linear interpolation between the closest ranks."""
    ordered = sorted(values)
    position = (len(ordered) - 1) * percent / 100
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def fisher_exact(hits_a: int, total_a: int, hits_b: int, total_b: int) -> float:
    """Two-sided exact p value: the chance of a table at most as likely as this one."""
    hits = hits_a + hits_b
    total = total_a + total_b
    ways = [
        math.comb(total_a, k) * math.comb(total_b, hits - k) if 0 <= hits - k <= total_b else 0
        for k in range(min(total_a, hits) + 1)
    ]
    return sum(way for way in ways if way <= ways[hits_a]) / math.comb(total, hits)


def figures(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """The rule is applied to the raw seconds here, so two files are always judged by the same one."""
    records = list(records)
    clips = [record for record in records if record["error"] is None]
    seconds = [record["audio_seconds"] for record in clips]
    walls = [record["wall_seconds"] for record in clips]
    flags = [is_runaway(record["language"], record["text"], record["audio_seconds"]) for record in clips]
    shares = [r["audio_seconds"] / runaway_limit(r["language"], r["text"]) for r in clips]
    told = [record["regenerations"] for record in clips if record["regenerations"] is not None]
    # Files written before the tool measured pauses have none.
    pauses = [record["pause_seconds"] for record in clips if record.get("pause_seconds") is not None]
    return {
        "clips": len(clips),
        "errors": len(records) - len(clips),
        "runaways": sum(flags),
        "speech_lost": sum(is_speech_lost(r["language"], r["text"], r["speech_seconds"]) for r in clips),
        "cut_short": sum(is_cut_short(r["language"], r["text"], r["audio_seconds"]) for r in clips),
        "audio_p5": percentile(seconds, 5) if clips else None,
        "audio_median": percentile(seconds, 50) if clips else None,
        "audio_p95": percentile(seconds, 95) if clips else None,
        "pause_max": max(pauses, default=None),
        "wall_median": percentile(walls, 50) if clips else None,
        "wall_p95": percentile(walls, 95) if clips else None,
        "wall_max": max(walls, default=None),
        # Distance of the rule to both sides: 1.0 is the limit itself.
        "normal_max": max((s for s, flag in zip(shares, flags) if not flag), default=None),
        "runaway_min": min((s for s, flag in zip(shares, flags) if flag), default=None),
        "regenerated": sum(count > 0 for count in told) if told else None,
        "regenerations": sum(told) if told else None,
    }


def by_language(records: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        groups[record["language"]].append(record)
        groups["all"].append(record)
    return {name: figures(groups[name]) for name in sorted(groups, key=lambda name: (name == "all", name))}


def cell(value: Any) -> str:
    if value is None:
        return "-"
    return f"{value:.2f}" if isinstance(value, float) else str(value)


# The counts compare tests, each with a p value of its own.
TESTED = ("runaways", "speech_lost", "cut_short")
COLUMNS = (
    "clips", "errors", "runaways", "speech_lost", "cut_short", "audio_p5", "audio_median", "audio_p95", "pause_max",
    "wall_median", "wall_p95", "wall_max", "normal_max", "runaway_min", "regenerated", "regenerations",
)  # fmt: skip


def table(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cell(value) for value in row) + " |" for row in rows]
    return "\n".join(lines)


def summary_table(records: Iterable[dict[str, Any]]) -> str:
    return table(
        ("language", *COLUMNS),
        ((name, *(row[column] for column in COLUMNS)) for name, row in by_language(records).items()),
    )


def compare_table(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> str:
    """Per language one line before, one after; a p belongs to the two counts of its name."""
    groups = by_language(before), by_language(after)
    rows = []
    for name in groups[0]:
        if name not in groups[1]:
            continue
        old, new = groups[0][name], groups[1][name]
        tests = [f"{fisher_exact(old[count], old['clips'], new[count], new['clips']):.3g}" for count in TESTED]
        for side, row, p_texts in (("before", old, [""] * len(TESTED)), ("after", new, tests)):
            rate = f"{100 * row['runaways'] / row['clips']:.1f} %" if row["clips"] else None
            rows.append((name, side, rate, *p_texts, *(row[column] for column in COLUMNS)))
    return table(("language", "file", "runaway rate", *(f"p {count}" for count in TESTED), *COLUMNS), rows)


def same_measurement(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> None:
    """Two files compare only with the same texts, equally often, the same voices and parameters."""

    def design(records: list[dict[str, Any]]) -> set[str]:
        keys = ("language", "text_id", "text", "run", "voice", "voice_known", "parameters")
        return {json.dumps([record[key] for key in keys], sort_keys=True) for record in records}

    differing = design(before) ^ design(after)
    if differing:
        raise ValueError(f"the files differ in {len(differing)} clips (texts, runs, voices or parameters)")


# --- command line ------------------------------------------------------------


def pair(text: str) -> tuple[str, str]:
    language, separator, value = text.partition("=")
    if not (language and separator and value):
        raise argparse.ArgumentTypeError(f"expected LANGUAGE=VALUE, got {text!r}")
    return language, value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="speak the corpus, append one JSON line per clip")
    run.add_argument("--url", required=True, help="service or admin frontend, e.g. http://localhost:4123")
    run.add_argument("--output", required=True, type=Path, help="JSONL file; an existing one is continued")
    run.add_argument("--label", required=True, help="the build under test, e.g. its tag or commit")
    run.add_argument("--corpus", type=Path, default=CORPUS)
    run.add_argument("--runs", type=int, default=4, help="rounds per language (default 4)")
    run.add_argument("--runs-for", type=pair, action="append", default=[], metavar="LANG=N")
    run.add_argument("--voice", type=pair, action="append", default=[], metavar="LANG=NAME", help="default LANG_pat")
    run.add_argument("--temperature", type=float, default=0.3)
    run.add_argument("--cfg-weight", type=float, default=0.5)
    run.add_argument("--exaggeration", type=float, default=0.5)
    run.add_argument("--audio-dir", type=Path, help="keep every clip there as <text id>_run<NN>.wav")
    run.add_argument("--max-seconds", type=float, help="start no clip after this time; exit 3, the same call goes on")
    run.add_argument("--timeout", type=float, default=300.0, help="seconds per request")

    summary = commands.add_parser("summary", help="figures of one result file")
    summary.add_argument("file", type=Path)
    compare = commands.add_parser("compare", help="figures of two result files")
    compare.add_argument("before", type=Path)
    compare.add_argument("after", type=Path)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return run_benchmark(args)
        if args.command == "summary":
            print(summary_table(read_records(args.file)))
            return 0
        before, after = read_records(args.before), read_records(args.after)
        same_measurement(before, after)
        print(compare_table(before, after))
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f"runaway-benchmark: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
