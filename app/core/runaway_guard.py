"""Stops speech that runs on after the end of its text, and generates it again.

The autoregressive model (``model.t3``) sometimes misses the end of a text: it
drops the rest of the words or invents syllables and goes on, mostly silent,
until upstream's fixed limit of 1000 speech tokens (40 s). The same text is
usually fine in another attempt, so this is a matter of chance per attempt, and
cutting the surplus off would only hide that words are missing.

Each attempt therefore gets a token budget made from its text. Upstream
``generate()`` hard-codes the limit it hands to ``t3.inference()``; the guard
gives that one call a view of the model whose ``t3`` repeats the inference.
Voice conditioning and the vocoder run once, and only for the attempt that is kept.
"""

from __future__ import annotations

import copy
import logging
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

TOKENS_PER_SECOND = 25

# Seconds one spoken letter takes, measured with tools/runaway-benchmark (whose
# table tests/test_runaway_guard.py holds equal to this one).
SECONDS_PER_LETTER = {
    "ar": 0.07, "da": 0.09, "de": 0.07, "el": 0.07, "en": 0.06, "es": 0.065, "fi": 0.085,
    "fr": 0.065, "he": 0.105, "hi": 0.17, "it": 0.08, "ja": 0.135, "ko": 0.12, "ms": 0.08,
    "nl": 0.07, "no": 0.065, "pl": 0.075, "pt": 0.085, "ru": 0.085, "sv": 0.085, "tr": 0.085,
}  # fmt: skip
# A language nobody measured: slower than every measured one.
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


@dataclass
class SpeechReport:
    """What the guard did during one request, over all chunks of its text."""

    # Attempts thrown away or doubted, each followed by a new one.
    regenerations: int = 0
    # Chunks whose audio is still a doubted runaway: no attempt ended by itself,
    # or only the last one, after the budget.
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


class _GuardedT3:
    """``model.t3`` for one generate() call; everything but inference() is the original."""

    def __init__(self, t3: Any, inference: Callable[..., Any]) -> None:
        self._t3 = t3
        self.inference = inference

    def __getattr__(self, name: str) -> Any:
        return getattr(self._t3, name)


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
        view.t3 = _GuardedT3(t3, inference)
        return view.generate(**generate_kwargs)

    def _inference(self, t3: Any, text: str, language: Optional[str], kwargs: Dict[str, Any]) -> Any:
        full_limit = kwargs["max_new_tokens"]
        if expected_seconds(text, language) * TOKENS_PER_SECOND >= full_limit:
            # Even normal speech fills the limit: reaching it says nothing here, and
            # the next attempt would reach it too.
            return t3.inference(**kwargs)
        budget = min(round(budget_seconds(text, language) * TOKENS_PER_SECOND), full_limit)
        longest_normal = longest_normal_seconds(text, language) * TOKENS_PER_SECOND

        ended: List[Any] = []
        cut: List[Any] = []
        attempts = self._retries + 1
        for attempt in range(1, attempts + 1):
            # The last attempt may take as long as upstream allows: speech that is
            # really this slow is never cut off. Pointless once an attempt ended by itself.
            limit = budget if attempt < attempts or ended else full_limit
            tokens = t3.inference(**{**kwargs, "max_new_tokens": limit})
            length = int(tokens.shape[-1])
            if int(tokens[0, -1]) == t3.hp.stop_speech_token:
                if length <= longest_normal:
                    return tokens
                ended.append(tokens)
                reason = "unusually long"
            else:
                cut.append(tokens)
                reason = "no end"
            if attempt == attempts or self._stopped.is_set():
                break
            self._report.regenerations += 1
            logger.warning(
                "Runaway speech, generating again: language=%s characters=%d attempt=%d/%d seconds=%.1f reason=%s",
                language, len(text), attempt, attempts, length / TOKENS_PER_SECOND, reason,
            )

        kept = min(ended or cut, key=lambda tokens: int(tokens.shape[-1]))
        kept_length = int(kept.shape[-1])
        if not ended or kept_length > budget:
            self._report.unresolved += 1
        logger.warning(
            "Runaway speech, keeping the best attempt: language=%s characters=%d attempts=%d seconds=%.1f reason=%s",
            language, len(text), len(ended) + len(cut), kept_length / TOKENS_PER_SECOND,
            "unusually long" if ended else "no end",
        )
        return kept
