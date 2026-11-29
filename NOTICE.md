# Notice

Chatterbox TTS service - an OpenAI-compatible HTTP text-to-speech service on top of the
`chatterbox-tts` library, packaged as two container images (CPU, NVIDIA GPU) and an optional admin
web UI image.

This repository is a fork of chatterbox-tts-api by Travis Van Nimwegen (`UPSTREAM.md`). The
upstream code keeps its authors' copyright. Copyright (c) 2026 the tts-chatterbox authors for the changes made in
this repository.

The repository is licensed under the GNU Affero General Public License, version 3, the licence of
the upstream project, except the files listed under "Files under their own licence" below; the
text is in `LICENSE` (the upstream file, unchanged). Section 13
of that licence applies to a network service: whoever runs a modified version for users over a
network must offer those users the corresponding source of that version.

## What this repository adds

- Store builds: every Python wheel, npm package, model file and source archive an image needs
  comes from the repository's artefact store (`tools/artifact-store/`), pinned by revision and
  sha256 and passed to the build as named BuildKit contexts. A build still downloads two things:
  the digest-pinned base images (`tools/artifact-store/base-images.json`) and, in the two model
  images, the system packages their `apt-get` step installs unpinned from the distribution's
  mirrors (Debian for the CPU image, Ubuntu 22.04 for the GPU image, which also adds Python 3.11
  from the deadsnakes PPA). The running service downloads nothing.
- Two image recipes (`docker/Dockerfile.cpu`, `docker/Dockerfile.blackwell`) with hash-pinned Python
  locks under `docker/`, and the admin web UI image (`frontend/Dockerfile`).
- Deployment files read at run time: a voice alias file (`VOICE_ALIASES_FILE`) and a voice manifest
  (`VOICES_MANIFEST_FILE`) that protects listed voices against deletion and replacement.
- Prometheus metrics (`GET /metrics`), the service contract in `contract/` and the repository gate
  `tools/check.sh`.

The default voice library is not part of this repository: an image build receives it as deployment
data (README, "Bundled Default Voices"). The two sample files `voice-sample.mp3` and
`assets/female_american.flac` come from the upstream repository.

## Files under their own licence

These files are not covered by the AGPL; each is distributed only under the licence named here,
whose text lies beside it.

| Files | Licence | Source | Use |
|---|---|---|---|
| Inter typeface, `frontend/src/assets/fonts/inter/InterVariable.woff2` | SIL Open Font License, version 1.1; Copyright (c) 2016 The Inter Project Authors; text in `frontend/src/assets/fonts/inter/OFL.txt` | Inter release `v4.1` (`rsms/inter`, GitHub), unmodified; sha256 in `frontend/src/assets/fonts/inter/SHA256SUMS` | the admin web UI's font, bundled into its image |

## Third-party software and models

| Component | Licence | Pinned | Use |
|---|---|---|---|
| chatterbox-tts, `resemble-ai/chatterbox` (GitHub) | MIT | commit `5de7a54aa4e5e2baadb0182dde554908b48b85c2` | synthesis library, built from its source archive (`docker/chatterbox-upstream.txt`) |
| Chatterbox model, `ResembleAI/chatterbox` (Hugging Face) | MIT (model card) | revision `5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18` | model weights baked into both images |
| pkuseg model, `explosion/spacy-pkuseg` (GitHub release) | MIT (repository) | release `v0.0.26`, asset `spacy_ontonotes.zip` | Chinese word segmentation |
| PyTorch | BSD-3-Clause | `docker/requirements-cpu.txt`, `docker/requirements-gpu.txt` | inference engine |
| Other Python and npm packages | their own licences | the locks under `docker/` and `frontend/package-lock.json` | installed from the artefact store |

The revisions above are the ones `tools/artifact-store/manifest.json` pins; a re-pin there updates
this table in the same change (`tests/test_licence_files.py`).
