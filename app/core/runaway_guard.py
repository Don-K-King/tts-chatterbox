"""Stops speech that runs on after its text, and generates it again.

The autoregressive model (``model.t3``) sometimes misses the end of a text: it
drops the rest of the words, then repeats one speech token - silence or a held
noise - until upstream's fixed limit of 1000 speech tokens (40 s). More rarely it
goes on with invented syllables. Both are a matter of chance per attempt, and
cutting the surplus off would only hide that words are missing.

Each attempt therefore ends as soon as it is frozen on one token, at the latest at
a token budget made from its text, and is followed by a new one. All attempts
together get the tokens of upstream's limit, so a guarded text never takes longer
than one runaway did. Upstream ``generate()`` hard-codes the limit it hands to
``t3.inference()``; the guard gives that one call a view of the model whose ``t3``
repeats the inference. Voice conditioning and the vocoder run once, and only for
the attempt that is kept.
"""

from __future__ import annotations

import copy
import logging
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

TOKENS_PER_SECOND = 25

# Seconds one spoken letter takes, measured with tools/runaway-benchmark (whose
# table tests/test_runaway_guard.py holds equal to this one).
SECONDS_PER_LETTER = {
    "ar": 0.07, "da": 0.09, "de": 0.07, "el": 0.07, "en": 0.06, "es": 0.065, "fi": 0.085,
    "fr": 0.065, "he": 0.105, "hi": 0.17, "it": 0.08, "ja": 0.135, "ko": 0.12, "ms": 0.08,
    "nl": 0.07, "no": 0.065, "pl": 0.075, "pt": 0.085, "ru": 0.085, "sv": 0.085, "tr": 0.085,
}  # fmt: skip
# A language nobody measured: slower than every measured one. A runaway ends early
# there only when it is frozen.
DEFAULT_SECONDS_PER_LETTER = 0.18
# Characters that are read as whole words, whatever the language. Measured: up to
# 0.6 s per digit (Hebrew years), 0.37 s per letter of BMW or USB, 0.26 s per kanji.
SECONDS_PER_DIGIT = 0.5
SECONDS_PER_SPELLED_LETTER = 0.35
SECONDS_PER_IDEOGRAPH = 0.25

# Both bounds are PACE x expected seconds plus a pause. No normal clip among 1290
# measured ones took more than 92 % of the lower bound or 76 % of the budget.
PACE = 1.3
LONG_PAUSE_SECONDS = 2.5
BUDGET_PAUSE_SECONDS = 4.0
# A voice may take this many times the budget of its text without being cut off.
SLOW_VOICE = 2

# An attempt is frozen when it sampled one token this often in a row (3 s). Normal
# speech pauses for up to 2.5 s between two sentences and goes on (Italian). Of 156
# attempts recorded beyond this point 46 got here, and each stayed for 5 s or more.
FROZEN_TOKENS = 75
# How many of the repetitions stay when no attempt got through the text: the short
# silence any clip ends with, and something to speak when there was nothing else.
KEPT_REPETITIONS = 10
# The lowest temperature of every attempt after the first. A way out that is a third as
# likely as the repeated token is dropped by upstream's min_p at 0.3 and kept at 0.6.
# Measured on the Hebrew texts that freeze most: 43 % of the attempts froze at 0.3, 11 %
# at 0.4, 6 % at 0.5, 1 % at 0.6. Higher gains nothing and changes the voice further.
RETRY_TEMPERATURE = 0.6


@dataclass
class SpeechReport:
    """What the guard did during one request, over all chunks of its text."""

    # Attempts thrown away or doubted, each followed by a new one.
    regenerations: int = 0
    # Chunks whose audio is still a doubted runaway: no attempt ended by itself,
    # or none within the budget.
    unresolved: int = 0


def expected_seconds(text: str, language: Optional[str]) -> float:
    """How long the text takes at the median pace of its language."""
    per_letter = SECONDS_PER_LETTER.get((language or "").lower(), DEFAULT_SECONDS_PER_LETTER)
    seconds = 0.0
    for word in text.split():
        letters = [char for char in word if unicodedata.category(char).startswith("L")]
        spelled = len(letters) > 1 and word.isupper()
        for char in letters:
            if "一" <= char <= "鿿":
                seconds += max(per_letter, SECONDS_PER_IDEOGRAPH)
            elif spelled:
                seconds += max(per_letter, SECONDS_PER_SPELLED_LETTER)
            else:
                seconds += per_letter
        seconds += SECONDS_PER_DIGIT * sum(unicodedata.category(char).startswith("N") for char in word)
    return seconds


def longest_normal_seconds(text: str, language: Optional[str]) -> float:
    """Speech beyond this is doubted, even when it ended by itself."""
    return LONG_PAUSE_SECONDS + PACE * expected_seconds(text, language)


def budget_seconds(text: str, language: Optional[str]) -> float:
    """Speech beyond this is stopped."""
    return BUDGET_PAUSE_SECONDS + PACE * expected_seconds(text, language)


class _View:
    """Another object with some attributes replaced; the object itself stays untouched."""

    def __init__(self, original: Any, **replaced: Any) -> None:
        self._original = original
        self.__dict__.update(replaced)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)


class _Frozen(Exception):
    """Ends an inference that only repeats its last token."""


class _TokenWatch:
    """Stands in for ``t3.speech_emb`` in the sampling loop, which embeds every token it sampled."""

    def __init__(self, t3: Any) -> None:
        self._embed = t3.speech_emb
        self._start = t3.hp.start_speech_token
        self.sampled: List[int] = []
        self.repeats = 0
        self.tensor: Any = None

    def __call__(self, tokens: Any) -> Any:
        # The loop embeds its start token first, through the same attribute.
        if (token := int(tokens[0, -1])) != self._start:
            self.repeats = self.repeats + 1 if self.sampled and token == self.sampled[-1] else 1
            self.sampled.append(token)
            if self.repeats == FROZEN_TOKENS:
                self.tensor = tokens
                raise _Frozen
        return self._embed(tokens)


@dataclass
class _Attempt:
    """What one inference gave; lengths are in tokens."""

    tokens: Any
    length: int
    ended: bool
    frozen: bool = False
    # Without an end: the length up to the token it repeats at last.
    speech: int = 0


def _attempt(t3: Any, kwargs: Dict[str, Any]) -> _Attempt:
    """One ``t3.inference(**kwargs)`` that stops when it is frozen."""
    watch = _TokenWatch(t3)
    try:
        # The class's inference() on a view: every other caller of this t3 goes on
        # with the original, and what the loop stores on self stays here.
        tokens = type(t3).inference(_View(t3, speech_emb=watch), **kwargs)
    except _Frozen:
        tokens = watch.tensor.new_tensor([watch.sampled])
    length = int(tokens.shape[-1])
    if int(tokens[0, -1]) == t3.hp.stop_speech_token:
        return _Attempt(tokens, length, ended=True)
    speech = length - watch.repeats + 1
    frozen = watch.repeats == FROZEN_TOKENS
    return _Attempt(tokens[:, : speech + KEPT_REPETITIONS], length, ended=False, frozen=frozen, speech=speech)


class RunawayGuard:
    """Guards one ``model.generate`` call. Used by one thread, stopped from any."""

    def __init__(self, retries: int, report: Optional[SpeechReport] = None) -> None:
        self._retries = retries
        self._report = report if report is not None else SpeechReport()
        self._stopped = threading.Event()

    def stop(self) -> None:
        """The caller is gone: finish the running attempt, start no further one."""
        self._stopped.set()

    def generate(self, model: Any, generate_kwargs: Dict[str, Any]) -> Any:
        """``model.generate(**generate_kwargs)`` with guarded inference."""
        t3 = getattr(model, "t3", None)
        if self._retries <= 0 or t3 is None:
            return model.generate(**generate_kwargs)

        text = generate_kwargs.get("text") or ""
        language = generate_kwargs.get("language_id")

        def inference(**inference_kwargs: Any) -> Any:
            return self._inference(t3, text, language, inference_kwargs)

        # A shallow copy, so nothing on the shared model changes and no restore can
        # be missed. generate() leaves the voice conditioning on the copy too; every
        # caller passes its audio_prompt_path and none relies on the previous voice.
        view = copy.copy(model)
        view.t3 = _View(t3, inference=inference)
        return view.generate(**generate_kwargs)

    def _inference(self, t3: Any, text: str, language: Optional[str], kwargs: Dict[str, Any]) -> Any:
        full_limit = kwargs["max_new_tokens"]
        budget = round(budget_seconds(text, language) * TOKENS_PER_SECOND)
        longest_normal = longest_normal_seconds(text, language) * TOKENS_PER_SECOND
        expected = expected_seconds(text, language) * TOKENS_PER_SECOND
        # What a new attempt must have left: enough to get through the text, or at least
        # far into a text that is close to the limit on its own.
        enough = max(min(expected, full_limit / 2), FROZEN_TOKENS)

        left = full_limit
        ended: List[_Attempt] = []
        unfinished: List[_Attempt] = []
        attempts = self._retries + 1
        for number in range(1, attempts + 1):
            limit = min(budget, left)
            if not ended and (number == attempts or left - budget < SLOW_VOICE * budget):
                # Nothing is known to be wrong with this voice but that it may be slow:
                # stopping at the budget must leave an attempt that can go far beyond it.
                limit = left
            attempt = _attempt(t3, {**kwargs, "max_new_tokens": limit})
            left -= attempt.length
            if attempt.ended:
                if attempt.length <= longest_normal:
                    return attempt.tokens
                ended.append(attempt)
                reason = "unusually long"
            elif expected >= full_limit and attempt.length == full_limit:
                # Even normal speech fills the limit: reaching it says nothing here.
                return attempt.tokens
            else:
                unfinished.append(attempt)
                reason = "frozen" if attempt.frozen else "no end"
            if number == attempts or left < enough or self._stopped.is_set():
                break
            kwargs = {**kwargs, "temperature": max(kwargs["temperature"], RETRY_TEMPERATURE)}
            self._report.regenerations += 1
            logger.warning(
                "Runaway speech, generating again: language=%s characters=%d attempt=%d/%d seconds=%.1f reason=%s",
                language, len(text), number, attempts, attempt.length / TOKENS_PER_SECOND, reason,
            )

        if ended:
            kept = min(ended, key=lambda attempt: attempt.length)
        else:
            # The one that got furthest into the text; beyond its budget it only rambles.
            kept = max(unfinished, key=lambda attempt: (min(attempt.speech, budget), -attempt.speech))
        if not ended or kept.length > budget:
            self._report.unresolved += 1
        logger.warning(
            "Runaway speech, keeping the best attempt: language=%s characters=%d attempts=%d seconds=%.1f reason=%s",
            language, len(text), len(ended) + len(unfinished), int(kept.tokens.shape[-1]) / TOKENS_PER_SECOND,
            "unusually long" if ended else "no end",
        )
        return kept.tokens
