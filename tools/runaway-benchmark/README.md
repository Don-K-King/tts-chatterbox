# Runaway benchmark

Measures how often a running service speaks on after the end of a text, and proves a change by
comparing a measurement before it with one after it. Python standard library only.

The autoregressive speech model sometimes misses the end of a sentence and generates on: syllables
nobody wrote, or long silence, at most up to its token limit (1000 tokens, 40 s of audio). The text
itself is often not finished: a few words, then silence to the end of the clip. More rarely it ends too
early, in the middle of the text.

## Use

```bash
T=tools/runaway-benchmark/runaway_benchmark.py

# Speak the corpus: 4 rounds, Hebrew 8. Appends one JSON line per clip.
python3 $T run --url http://localhost:4123 --label <image tag or commit> \
  --output before.jsonl --runs 4 --runs-for he=8 --audio-dir audio-before --max-seconds 540

python3 $T summary before.jsonl
python3 $T compare before.jsonl after.jsonl

# The second corpus: a measurement and a file of its own.
python3 $T run --corpus tools/runaway-benchmark/corpus-languages.json --url http://localhost:4123 \
  --label <image tag or commit> --output languages-before.jsonl --runs 4 --runs-for he=8 --max-seconds 540
```

| Corpus | Texts | Meant for |
|---|---|---|
| `corpus.json` | he 43 and de 14 (3 of them long each), ja, ko, ms, no, ar 11 each | The languages of the first measurement. Its texts stay as they are, or files measured with it can no longer be compared |
| `corpus-languages.json` | da, el, en, es, fi, fr, hi, it, nl, pl, pt, ru, sv, tr: 11 short and 2 long each; one Hebrew text with dates | The speaking rates of these languages, and the long texts, where they run away too |

| Point | Behaviour |
|---|---|
| Resume | The same call goes on where the file ends. `--max-seconds` ends a call early with exit code 3; 0 is complete, 1 is an error. A file of another label, service, voice or parameter is refused |
| Order | Whole rounds over all languages, so a measurement that stops early is still balanced |
| Independent clips | The service answers a text it already spoke in a conversation from a cache. Its key is conversation, voice, language and text - not the parameters. Every request therefore carries a conversation id of its own. The service sets no seed |
| Voices | `<language>_pat`, else `--voice he=<name>`. A name the service does not know is spoken with its default sample; the tool says so and records `voice_known: false` |
| Parameters | `--temperature 0.3 --cfg-weight 0.5 --exaggeration 0.5` are the defaults here, not the service's |
| URL | The service itself or the admin frontend. The tool posts to `/audio/speech`, because the frontend's proxy ends a `/v1/` request after 60 s |
| Load | The service speaks one clip at a time. Wall times are only worth something while nobody else uses it |

## Record

`label`, `service` (what `/health` and `/v1/config` say), `parameters`, `voice`, `voice_known`,
`language`, `text_id`, `text`, `run`, `request` (the conversation id), `time`, `audio_seconds`,
`speech_seconds` (the part that is not silent), `pause_seconds` (the longest silence), `wall_seconds`, `runaway`, `regenerations`, `error`.

`regenerations` is the answer header `X-Speech-Regenerations`: how often the service threw an attempt
away and generated again. `null` means the service does not tell. The guard behind it
(`app/core/runaway_guard.py`) doubts a clip by the rules of `runaways` and `cut_short`, so after a change
of the guard read `speech_lost` too: it is the figure the guard does not know.

## Runaway rule

One function, `is_runaway()`. `summary` and `compare` apply it to the raw seconds again, so two files
are always judged by the same rule even when it changed between them.

    limit = 2.5 s + 1.3 x expected seconds
    expected seconds = rate of the language x letters + 0.5 s x digits

| Decision | Reason |
|---|---|
| Not the 40 s cap | 27 of 61 runaways in 344 Hebrew clips ended before 39 s: 13 at 30 s, 6 at 20 s, 8 between 3 and 6 s |
| Characters, not words | Japanese has no word spaces. Punctuation, spaces and combining vowel signs do not count |
| Read as whole words | A digit takes 0.5 s, a letter of a spelled word (`USB`) 0.35 s, a kanji 0.25 s, in every language |
| A rate per language | 0.06 s (English) to 0.17 s (Hindi) per letter: the median of all pairwise slopes of clip seconds over letters, or the median rate of the long texts where that is higher |
| Factor 1.3 | Long normal clips stay within 1.2 times the rate. A Hebrew text near the 280-character chunk limit normally takes 16 to 20 s, its limit is 27 to 28 s, its runaways take 30 s and more. At 1.5 the 30 s ones pass |
| Offset 2.5 s | Start and end silence take 0.6 to 1.4 s, a short answer may pause for one more second |

The weak spot is an answer of one to three words followed by a stray syllable: such clips of 3 to 4 s
lie at the limit (10 of 344 Hebrew ones within 15 % of it). 53 of the 61 Hebrew runaways among them
took 20 s or more and are beyond doubt. `summary` shows how much room the rule has: `normal_max` is the longest normal clip and
`runaway_min` the shortest runaway, both as a share of their own limit.

The rule holds for texts of one chunk (280 characters). A new language needs at least ten short and two
long texts in a corpus, and its measured rate in `SECONDS_PER_CHARACTER` here and in
`SECONDS_PER_LETTER` of the guard; a test holds the two tables equal. One that is not written in Latin
letters also belongs into `NOT_LATIN` of both.

## Lost speech

`speech_lost` counts clips that sound for less than half the expected time (`is_speech_lost()`, rate
seconds of the rule above). It is independent of the clip length, so a change that only cuts the silence off a
runaway, and leaves the words missing, still shows. Normal clips sound for at least 0.57 of that time.
It is a lower bound: a clip that lost a third of its text passes.

## Cut speech

`cut_short` counts clips that end in the middle of their text: shorter than 0.75 of the time of the letters
alone (`is_cut_short()`; a digit or the U of `USB` counts as one letter, Latin words between other letters at the
pace of English). Every transcribed clip below that bound had lost part of its text. The shortest complete
clips lie at 0.77 to 0.80, with other voices, with an exaggeration of up to 1.5 and with French and English
words full of silent letters as well. Half a second of silence hides a missing word in a text of one to
three words: there the figure says little.

`pause_max` is the longest silence in any clip. Normal clips pause for up to 2.5 s. It shows a clip that
went silent in the middle, ended by itself and stayed below the runaway limit. `-` in files without
`pause_seconds`.

None of the figures says whether the words are right. That takes a transcription of the kept audio
(`--audio-dir`) compared with the text, of regenerated and untouched clips alike.

## Reading a comparison

`p runaways`, `p speech_lost` and `p cut_short` are two-sided exact tests (Fisher) on the two counts of that name.
They treat clips as independent; clips of one text are related, so read a p close to 0.05 as "measure
more". `audio_p5` and `audio_median` must not drop, `speech_lost` must fall with the runaways and
`cut_short` must not rise: a fix that cuts speech off would show there. `regenerated` counts clips with at least one regeneration,
`regenerations` all of them.
