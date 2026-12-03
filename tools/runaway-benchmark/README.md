# Runaway benchmark

Measures how often a running service speaks on after the end of a text, and proves a change by
comparing a measurement before it with one after it. Python standard library only.

The autoregressive speech model sometimes misses the end of a sentence and generates on: syllables
nobody wrote, or seconds of silence, at most up to its token limit (1000 tokens, 40 s of audio).

## Use

```bash
T=tools/runaway-benchmark/runaway_benchmark.py

# Speak the corpus: 4 rounds, Hebrew 8. Appends one JSON line per clip.
python3 $T run --url http://localhost:4123 --label <image tag or commit> \
  --output before.jsonl --runs 4 --runs-for he=8 --audio-dir audio-before --max-seconds 540

python3 $T summary before.jsonl
python3 $T compare before.jsonl after.jsonl
```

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
`wall_seconds`, `runaway`, `regenerations`, `error`.

`regenerations` is the answer header `X-Speech-Regenerations`: how often the service threw an attempt
away and generated again. `null` means the service does not tell.

## Runaway rule

One function, `is_runaway()`. `summary` and `compare` apply it to the raw seconds again, so two files
are always judged by the same rule even when it changed between them.

    limit = 2.5 s + 1.5 x seconds per character of the language x letters and digits of the text

| Decision | Reason |
|---|---|
| Not the 40 s cap | 321 clips of a pilot: 22 runaways, of which 10 ended before 39 s (at 30.3, 20.3 and 4.0 s) |
| Characters, not words | Japanese has no word spaces. Punctuation, spaces and combining vowel signs do not count |
| A rate per language | 0.065 s (Norwegian) to 0.135 s (Japanese) per character, the median of all pairwise slopes |
| Factor 1.5 | Long normal clips stay within 1.2 times the rate. A Hebrew text near the 280-character chunk limit normally takes 20 s, its limit is 31 s, its runaways take 39 s and more |
| Offset 2.5 s | Start and end silence take 0.6 to 1.4 s, a short answer may pause for one more second |

The weak spot is a one-word answer followed by one stray syllable: such clips of 3 to 4 s lie at the
limit. `summary` shows how much room the rule has: `normal_max` is the longest normal clip and
`runaway_min` the shortest runaway, both as a share of their own limit.

The rule holds for texts of one chunk (280 characters); the corpus has no longer ones. A new language
needs at least ten texts in `corpus.json` and its rate in `SECONDS_PER_CHARACTER`.

## Reading a comparison

`Fisher p` is the two-sided exact test on the two runaway counts. It treats clips as independent; clips
of one text are related, so read a p close to 0.05 as "measure more". `audio_p5` and `audio_median` must
not drop: a fix that cuts speech off would show there. `regenerated` counts clips with at least one
regeneration, `regenerations` all of them.
