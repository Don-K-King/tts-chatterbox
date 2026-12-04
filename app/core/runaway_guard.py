"""Stops speech that runs on after its text or ends before it, and generates it again.

The autoregressive model (``model.t3``) sometimes misses the end of a text: it
drops the rest of the words, then repeats one speech token - silence or a held
noise - until upstream's fixed limit of 1000 speech tokens (40 s). More rarely it
goes on with invented syllables, or ends in the middle of the text. All are a matter
of chance per attempt, and cutting a surplus off would only hide that words are missing.

Each attempt therefore ends as soon as it is frozen on one token, at the latest at
a token budget made from its text, and is followed by a new one. All attempts
together get the tokens of upstream's limit, so a guarded text never takes longer
than one runaway did. A long text has no tokens left for several complete attempts;
it is spoken in two halves instead, so that a further failure costs one half and not
the rest of the text. Upstream ``generate()`` hard-codes the limit it hands to
``t3.inference()``; the guard gives that one call a view of the model whose ``t3``
repeats the inference. Voice conditioning runs once, the vocoder only for the attempt
that is kept, once per half.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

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

# Both upper bounds are PACE x expected seconds plus a pause. No normal clip among 1290
# measured ones took more than 92 % of the smaller one or 76 % of the budget.
PACE = 1.3
LONG_PAUSE_SECONDS = 2.5
BUDGET_PAUSE_SECONDS = 4.0
# The share of least_seconds() below which words are missing. Measured: every clip below
# it had lost part of its text, and no complete one was below 0.77 - with other voices
# and with an exaggeration of up to 1.5 neither, the pace of the model hardly follows them.
SHORTEST_SHARE = 0.75
# Two short attempts whose lengths differ by less than this share did not both lose the
# same words: the voice is that fast.
SAME_LENGTH = 0.1
# Names and brands in Latin letters are spoken at the pace of English there: counted at that of
# the language, normal clips took 0.71 of least_seconds() in Hindi and Korean.
NOT_LATIN = {"ar", "el", "he", "hi", "ja", "ko", "ru"}
# A voice may take this many times the budget of its text without being cut off.
SLOW_VOICE = 2

# An attempt is frozen when it sampled one token this often in a row (3 s). Normal
# speech pauses for up to 2.5 s between two sentences and goes on (Italian). Of 156
# attempts recorded beyond this point 46 got here, and each stayed for 5 s or more.
FROZEN_TOKENS = 75
# How many of the repetitions stay when no attempt got through the text: the short
# silence any clip ends with, and something to speak when there was nothing else.
KEPT_REPETITIONS = 10
# The lowest temperature of the last WARM_ATTEMPTS and of halves. A way out that is a third
# as likely as the repeated token is dropped by upstream's min_p at 0.3 and kept at 0.6.
# Measured on the Hebrew texts that freeze most: 43 % of the attempts froze at 0.3, 11 %
# at 0.4, 6 % at 0.5, 1 % at 0.6. Not for every new attempt, because short texts are
# understood less well at 0.6; spoken again as requested they are as good as speech that
# never failed.
WARM_TEMPERATURE = 0.6
WARM_ATTEMPTS = 2
# With tokens left for fewer complete attempts than this, a text is spoken in halves.
# Measured on three Hebrew texts of 235 characters at 0.6: 5 of 36 whole ones failed, none
# of 72 halves did.
WHOLE_ATTEMPTS = 3
# The end of a half: after a sentence, else after a clause. CJK puts no space there.
SENTENCE_END = r"[.!?…؟۔।][\"'»”“’)\]]*\s+|[。！？]"
CLAUSE_END = r"[,;:،؛]\s+|[、，；：]"


@dataclass
class SpeechReport:
    """What the guard did during one request, over all chunks of its text."""

    # Attempts thrown away or doubted, each followed by a new one or by two halves.
    regenerations: int = 0
    # Chunks whose audio is still doubted: somewhere in it no attempt got through its
    # text, or none within the budget.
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


def least_seconds(text: str, language: Optional[str]) -> float:
    """The time of its letters alone, a digit or the U of USB counted as one: they take longer, but how much varies.

    0 for a language nobody measured: there no speech is too short."""
    code = (language or "").lower()
    if code not in SECONDS_PER_LETTER:
        return 0.0
    spoken = [char for char in text if unicodedata.category(char)[0] in "LN"]
    latin = sum("LATIN" in unicodedata.name(char, "") for char in spoken) if code in NOT_LATIN else 0
    return SECONDS_PER_LETTER[code] * (len(spoken) - latin) + SECONDS_PER_LETTER["en"] * latin


def shortest_normal_seconds(text: str, language: Optional[str]) -> float:
    """Speech that ended by itself before this left words out."""
    return SHORTEST_SHARE * least_seconds(text, language)


def longest_normal_seconds(text: str, language: Optional[str]) -> float:
    """Speech beyond this is doubted, even when it ended by itself."""
    return LONG_PAUSE_SECONDS + PACE * expected_seconds(text, language)


def budget_seconds(text: str, language: Optional[str]) -> float:
    """Speech beyond this is stopped."""
    return BUDGET_PAUSE_SECONDS + PACE * expected_seconds(text, language)


def in_halves(text: str) -> Optional[Tuple[str, str]]:
    """The text cut at the sentence end closest to its middle, else at a clause end."""
    for end in (SENTENCE_END, CLAUSE_END):
        cuts = [match.end() for match in re.finditer(end, text)]
        cuts = [cut for cut in cuts if len(text) / 4 <= cut <= len(text) * 3 / 4]
        if cuts:
            cut = min(cuts, key=lambda cut: abs(cut - len(text) / 2))
            return text[:cut].strip(), text[cut:].strip()
    return None


def _kept_for_second(halves: Tuple[str, str], language: Optional[str], left: int) -> int:
    """The tokens of ``left`` the first half must not use."""
    first, second = (expected_seconds(half, language) * TOKENS_PER_SECOND for half in halves)
    # A tenth more than expected, for the silence every half has of its own, if there is as much.
    kept = round(second * min(1.1, left / max(first + second, 1)))
    return min(max(kept, FROZEN_TOKENS), left - FROZEN_TOKENS)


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
    # The length without what it repeats at last.
    speech: int
    frozen: bool = False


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
        return _Attempt(tokens, length, ended=True, speech=length)
    speech = length - watch.repeats + 1
    frozen = watch.repeats == FROZEN_TOKENS
    return _Attempt(tokens[:, : speech + KEPT_REPETITIONS], length, ended=False, speech=speech, frozen=frozen)


@dataclass
class _Piece:
    """What one ``generate()`` speaks: the whole text, or a half of one that failed."""

    text: str
    # The attempts that failed on the text this is a part of.
    failed: int = 0
    # Tokens kept for the pieces after this one.
    reserved: int = 0


class _InHalves(Exception):
    """Ends a ``generate()`` whose text is now spoken as these two pieces."""

    def __init__(self, first: _Piece, second: _Piece) -> None:
        super().__init__()
        self.pieces = first, second


class RunawayGuard:
    """Guards one ``model.generate`` call. Used by one thread, stopped from any."""

    def __init__(self, retries: int, report: Optional[SpeechReport] = None) -> None:
        self._attempts = retries + 1
        self._report = report if report is not None else SpeechReport()
        self._stopped = threading.Event()
        self._left = 0
        self._doubted = False

    def stop(self) -> None:
        """The caller is gone: finish the running attempt, start no further one."""
        self._stopped.set()

    def generate(self, model: Any, generate_kwargs: Dict[str, Any]) -> Any:
        """``model.generate(**generate_kwargs)`` with guarded inference."""
        t3 = getattr(model, "t3", None)
        if self._attempts <= 1 or t3 is None:
            return model.generate(**generate_kwargs)

        # A shallow copy, so nothing on the shared model changes and no restore can
        # be missed. generate() leaves the voice conditioning on the copy too; every
        # caller passes its audio_prompt_path and none relies on the previous voice.
        view = copy.copy(model)
        spoken = self._speak(view, t3, generate_kwargs, _Piece(generate_kwargs.get("text") or ""))
        self._report.unresolved += self._doubted
        if len(spoken) == 1:
            return spoken[0]
        # The only use of torch here; the rest works on whatever tensors upstream has.
        import torch

        return torch.cat(spoken, dim=-1)

    def _speak(self, view: Any, t3: Any, generate_kwargs: Dict[str, Any], piece: _Piece) -> List[Any]:
        """The audio of the piece, of its halves where it was cut."""

        def inference(**inference_kwargs: Any) -> Any:
            return self._inference(t3, piece, generate_kwargs.get("language_id"), inference_kwargs)

        view.t3 = _View(t3, inference=inference)
        try:
            return [view.generate(**generate_kwargs)]
        except _InHalves as cut:
            first, second = cut.pieces
        if "audio_prompt_path" in generate_kwargs:
            # The call above left the conditioning of this voice on the view.
            generate_kwargs = {**generate_kwargs, "audio_prompt_path": None}
        spoken = self._speak(view, t3, {**generate_kwargs, "text": first.text}, first)
        if not self._stopped.is_set():
            spoken += self._speak(view, t3, {**generate_kwargs, "text": second.text}, second)
        return spoken

    def _inference(self, t3: Any, piece: _Piece, language: Optional[str], kwargs: Dict[str, Any]) -> Any:
        text, full_limit = piece.text, kwargs["max_new_tokens"]
        if not piece.failed:
            self._left = full_limit
        budget = round(budget_seconds(text, language) * TOKENS_PER_SECOND)
        longest_normal = longest_normal_seconds(text, language) * TOKENS_PER_SECOND
        shortest_normal = shortest_normal_seconds(text, language) * TOKENS_PER_SECOND
        expected = expected_seconds(text, language) * TOKENS_PER_SECOND
        # What a new attempt must have left: enough to get through the text, or at least
        # far into a text that is close to the limit on its own.
        enough = max(min(expected, full_limit / 2), FROZEN_TOKENS)

        left = self._left - piece.reserved
        ended: List[_Attempt] = []
        unfinished: List[_Attempt] = []
        for number in range(piece.failed + 1, self._attempts + 1):
            limit = min(budget, left)
            whole = not piece.failed
            if whole and not ended and (number == self._attempts or left - budget < SLOW_VOICE * budget):
                # Nothing is known to be wrong with this voice but that it may be slow:
                # stopping at the budget must leave an attempt that can go far beyond it.
                # Not for a half: what it rambles away is missing for the other one.
                limit = left
            attempt_kwargs = {**kwargs, "max_new_tokens": limit}
            last_ones = number > self._attempts - WARM_ATTEMPTS or left < WHOLE_ATTEMPTS * enough
            if number > 1 and (last_ones or not whole):
                attempt_kwargs["temperature"] = max(kwargs["temperature"], WARM_TEMPERATURE)
            attempt = _attempt(t3, attempt_kwargs)
            self._left -= attempt.length
            left -= attempt.length
            if attempt.ended and attempt.length < shortest_normal:
                for other in unfinished:
                    if other.ended and abs(other.length - attempt.length) < SAME_LENGTH * attempt.length:
                        return max(other, attempt, key=lambda short: short.length).tokens
                unfinished.append(attempt)
                reason = "too short"
            elif attempt.ended:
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
            if number == self._attempts or left < enough or self._stopped.is_set():
                break
            halves = None
            if not ended and max(expected, 2 * FROZEN_TOKENS) <= left < WHOLE_ATTEMPTS * enough:
                halves = in_halves(text)
            self._report.regenerations += 1
            logger.warning(
                "Runaway speech, generating again%s: language=%s characters=%d attempt=%d/%d seconds=%.1f reason=%s",
                " in halves" if halves else "",
                language, len(text), number, self._attempts, attempt.length / TOKENS_PER_SECOND, reason,
            )
            if halves:
                raise _InHalves(
                    _Piece(halves[0], number, piece.reserved + _kept_for_second(halves, language, left)),
                    _Piece(halves[1], number, piece.reserved),
                )

        if ended:
            kept = min(ended, key=lambda attempt: attempt.length)
        else:
            # The one that got furthest into the text; beyond its budget it only rambles.
            kept = max(unfinished, key=lambda attempt: (min(attempt.speech, budget), -attempt.speech))
        if not ended or kept.length > budget:
            self._doubted = True
        logger.warning(
            "Runaway speech, keeping the best attempt: language=%s characters=%d attempts=%d seconds=%.1f reason=%s",
            language, len(text), len(ended) + len(unfinished), int(kept.tokens.shape[-1]) / TOKENS_PER_SECOND,
            "unusually long" if ended else "too short" if kept.ended else "no end",
        )
        return kept.tokens
