# Default voice seed

At startup the service copies this folder into `VOICE_LIBRARY_DIR` when that
folder is still empty (`app/core/voice_seed.py`). The repository keeps only the
seed metadata here: `voices.json` (name, file and language of each default
voice) and `config.json`. The audio files are deployment data: the image build
copies them in from the named build context `chatterbox-default-voices`, each
checked against the sha256 of the deployment's voice manifest
(`scripts/bake_default_voices.py`).
