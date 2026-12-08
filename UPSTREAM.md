# Upstream

Two upstreams: the repository this one was forked from, and the library the images run.

## The fork's upstream

| Item | Value |
|---|---|
| Project | chatterbox-tts-api (Travis Van Nimwegen) |
| Repository | https://github.com/travisvn/chatterbox-tts-api |
| Fork point | `1fe29fe325dfac9413a4a8e99b323f8a32e2df4e` (branch `main`, committed 2025-10-16) |
| Fork point in this history | `32d84302322121d34ea314b7b04d47d4ed45ca89`: the same commit with the author e-mail address removed, as every commit here carries none - hence another hash than upstream's |
| Licence | GNU AGPL v3; `LICENSE` is the upstream file, unchanged since the upstream's first commit |

After the fork point the upstream branch `main` gained one commit,
`a5f466128e4baa8e4cceb3bba9b7ca9de6f7ec6b` (2025-12-23, a note in `README.md`); it is not merged
here. The fork point is the last upstream commit in this repository's history
(`git merge-base --is-ancestor 32d8430 HEAD`); what changed since is the history of this
repository. Compare: `gh api repos/travisvn/chatterbox-tts-api/compare/<fork point>...main`.

## The library the images run

| Item | Value |
|---|---|
| Project | Chatterbox (Resemble AI), Python package `chatterbox-tts` |
| Repository | https://github.com/resemble-ai/chatterbox |
| Commit | `5de7a54aa4e5e2baadb0182dde554908b48b85c2` (committed 2026-07-21) |
| Licence | MIT |
| Pinned in | `docker/chatterbox-upstream.txt` (source archive with sha256), store item `chatterbox-src`; `pyproject.toml` and `requirements.txt` name the same commit |

The images build the library from its source archive out of the artefact store, with `--no-deps`;
`scripts/patch_chatterbox_metadata.py` aligns its declared torch version with the locks. A commit
change re-pins the store item (`tools/artifact-store/fetch.py`), edits
`docker/chatterbox-upstream.txt`, `pyproject.toml` and `requirements.txt`, and updates the commit here in the same
change; `tests/test_licence_files.py` refuses a commit that differs from the pin.

The model weights and the pkuseg model the images bake are not part of this repository;
`NOTICE.md` names their sources and pinned revisions.
