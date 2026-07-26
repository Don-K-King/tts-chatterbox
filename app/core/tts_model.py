"""
TTS model initialization and management
"""

import os
import asyncio
from enum import Enum
from typing import Optional, Dict, Any
from app.patches import ensure_headless_tqdm_defaults

ensure_headless_tqdm_defaults()

from chatterbox.tts import ChatterboxTTS
from app.core.chatterbox_v3 import MODEL_PROVENANCE, load_multilingual_model
from app.core.mtl import SUPPORTED_LANGUAGES
from app.config import Config, detect_device

# Global model instance
_model = None
_device = None
_initialization_state = "not_started"
_initialization_error = None
_initialization_progress = ""
_is_multilingual = None
_supported_languages = {}
_warmup_task: Optional[asyncio.Task] = None
_warmup_future: Optional[asyncio.Future] = None


class InitializationState(Enum):
    NOT_STARTED = "not_started"
    INITIALIZING = "initializing"
    READY = "ready"
    ERROR = "error"


async def _warmup_model() -> None:
    """Run a minimal generation to warm up the model weights."""
    global _model

    if _model is None:
        raise RuntimeError("Model must be initialized before warm-up")

    loop = asyncio.get_event_loop()

    def _run_generation():
        import torch

        with torch.no_grad():
            generate_kwargs = {
                "text": "Warm-up ready!",
                "audio_prompt_path": Config.VOICE_SAMPLE_PATH,
                "exaggeration": Config.EXAGGERATION,
                "cfg_weight": Config.CFG_WEIGHT,
                "temperature": Config.TEMPERATURE,
            }

            if _is_multilingual:
                generate_kwargs["language_id"] = "en"

            audio_tensor = None

            try:
                audio_tensor = _model.generate(**generate_kwargs)

                if hasattr(audio_tensor, "detach"):
                    audio_tensor = audio_tensor.detach()
                if hasattr(audio_tensor, "cpu"):
                    audio_tensor = audio_tensor.cpu()
            finally:
                if audio_tensor is not None:
                    del audio_tensor

    await loop.run_in_executor(None, _run_generation)


async def initialize_model():
    """Initialize the Chatterbox TTS model"""
    global _model, _device, _initialization_state, _initialization_error, _initialization_progress, _is_multilingual, _supported_languages
    
    try:
        _initialization_state = InitializationState.INITIALIZING.value
        _initialization_progress = "Validating configuration..."
        
        Config.validate()
        _device = detect_device()
        
        print(f"Initializing Chatterbox TTS model...")
        print(f"Device: {_device}")
        print(f"Voice sample: {Config.VOICE_SAMPLE_PATH}")
        print(f"Model cache: {Config.MODEL_CACHE_DIR}")
        if Config.USE_MULTILINGUAL_MODEL:
            print(f"Chatterbox V3 model directory: {Config.CHATTERBOX_MODEL_DIR}")
        
        _initialization_progress = "Creating model cache directory..."
        # Ensure model cache directory exists
        os.makedirs(Config.MODEL_CACHE_DIR, exist_ok=True)
        
        _initialization_progress = "Checking voice sample..."
        # Check voice sample exists
        if not os.path.exists(Config.VOICE_SAMPLE_PATH):
            raise FileNotFoundError(f"Voice sample not found: {Config.VOICE_SAMPLE_PATH}")
        
        _initialization_progress = "Configuring device compatibility..."
        # Patch torch.load for CPU compatibility if needed
        if _device == 'cpu':
            import torch
            original_load = torch.load
            original_load_file = None
            
            # Try to patch safetensors if available
            try:
                import safetensors.torch
                original_load_file = safetensors.torch.load_file
            except ImportError:
                pass
            
            def force_cpu_torch_load(f, map_location=None, **kwargs):
                # Always force CPU mapping if we're on a CPU device
                return original_load(f, map_location='cpu', **kwargs)
            
            def force_cpu_load_file(filename, device=None):
                # Force CPU for safetensors loading too
                return original_load_file(filename, device='cpu')
            
            torch.load = force_cpu_torch_load
            if original_load_file:
                safetensors.torch.load_file = force_cpu_load_file
        
        # Determine if we should use multilingual model
        use_multilingual = Config.USE_MULTILINGUAL_MODEL
        
        _initialization_progress = "Loading TTS model (this may take a while)..."
        # Initialize model with run_in_executor for non-blocking
        loop = asyncio.get_event_loop()
        
        if use_multilingual:
            print(f"Loading Chatterbox Multilingual TTS model...")
            _model = await loop.run_in_executor(
                None,
                lambda: load_multilingual_model(
                    model_dir=Config.CHATTERBOX_MODEL_DIR,
                    device=_device,
                )
            )
            _is_multilingual = True
            _supported_languages = SUPPORTED_LANGUAGES.copy()
            print(f"✓ Multilingual model initialized with {len(_supported_languages)} languages")
        else:
            print(f"Loading standard Chatterbox TTS model...")
            _model = await loop.run_in_executor(
                None, 
                lambda: ChatterboxTTS.from_pretrained(device=_device)
            )
            _is_multilingual = False
            _supported_languages = {"en": "English"}  # Standard model only supports English
            print(f"✓ Standard model initialized (English only)")
        
        _initialization_state = InitializationState.READY.value
        _initialization_progress = "Model ready"
        _initialization_error = None
        print(f"✓ Model initialized successfully on {_device}")

        global _warmup_task, _warmup_future
        _warmup_future = loop.create_future()

        def _on_warmup_complete(task: asyncio.Task) -> None:
            global _warmup_future
            try:
                task.result()
            except Exception as exc:
                print(f"✗ Model warm-up failed: {exc}")
                if _warmup_future and not _warmup_future.done():
                    _warmup_future.set_exception(exc)
            else:
                print("✓ Model warm-up completed")
                if _warmup_future and not _warmup_future.done():
                    _warmup_future.set_result(True)

        print("Starting model warm-up in background...")
        _warmup_task = asyncio.create_task(_warmup_model())
        _warmup_task.add_done_callback(_on_warmup_complete)

        return _model
        
    except Exception as e:
        _initialization_state = InitializationState.ERROR.value
        _initialization_error = str(e)
        _initialization_progress = f"Failed: {str(e)}"
        print(f"✗ Failed to initialize model: {e}")
        raise e


def get_model():
    """Get the current model instance"""
    return _model


def get_device():
    """Get the current device"""
    return _device


def get_initialization_state():
    """Get the current initialization state"""
    return _initialization_state


def get_initialization_progress():
    """Get the current initialization progress message"""
    return _initialization_progress


def get_initialization_error():
    """Get the initialization error if any"""
    return _initialization_error


def is_ready():
    """Check if the model is ready for use"""
    return _initialization_state == InitializationState.READY.value and _model is not None


def is_initializing():
    """Check if the model is currently initializing"""
    return _initialization_state == InitializationState.INITIALIZING.value 


def is_multilingual():
    """Check if the loaded model supports multilingual generation"""
    return _is_multilingual


def get_supported_languages():
    """Get the dictionary of supported languages"""
    return _supported_languages.copy()


def supports_language(language_id: str):
    """Check if the model supports a specific language"""
    return language_id in _supported_languages


def get_model_info() -> Dict[str, Any]:
    """Get comprehensive model information"""
    model_info = {
        "model_type": "multilingual" if _is_multilingual else "standard",
        "is_multilingual": _is_multilingual,
        "supported_languages": _supported_languages,
        "language_count": len(_supported_languages),
        "device": _device,
        "is_ready": is_ready(),
        "initialization_state": _initialization_state
    }
    if _is_multilingual:
        model_info.update(MODEL_PROVENANCE)
    return model_info


async def wait_for_warmup_completion() -> None:
    """Wait for the warm-up task to finish."""
    global _warmup_future

    while True:
        future = _warmup_future
        if future is not None:
            return await asyncio.shield(future)

        if _initialization_state == InitializationState.ERROR.value:
            raise RuntimeError("Model initialization failed; warm-up unavailable")

        await asyncio.sleep(0.1)


def get_warmup_task() -> Optional[asyncio.Task]:
    """Return the background warm-up task if it exists."""
    return _warmup_task
