"""
Chatterbox TTS API

A FastAPI-powered REST API for Chatterbox TTS with OpenAI-compatible endpoints.
"""

__version__ = "2.1.0"

import os

# Set before anything imports huggingface_hub, transformers or chatterbox:
# huggingface_hub reads HF_HUB_OFFLINE once into a constant at import. Forced,
# not defaulted - a compose value cannot switch the running service online.
for _name, _value in (
    ("HF_HUB_OFFLINE", "1"),
    ("TRANSFORMERS_OFFLINE", "1"),
    ("HF_DATASETS_OFFLINE", "1"),
    ("HF_HUB_DISABLE_TELEMETRY", "1"),
    ("DO_NOT_TRACK", "1"),
):
    os.environ[_name] = _value
