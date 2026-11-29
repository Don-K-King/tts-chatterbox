#!/usr/bin/env python3
"""
Pytest-based API tests for the Chatterbox TTS API
"""

import asyncio
import importlib
import io
import sys
import threading
import time
import pytest
from pathlib import Path
from types import SimpleNamespace
import uuid

from tests.torchless_imports import stubbed_missing_model_dependencies

# Import test utilities (these are defined in conftest.py and available as fixtures)
# Import TEST_TEXTS and TEST_PARAMETERS directly here
TEST_TEXTS = {
    "short": "Hello, this is a simple test.",
    "medium": "The quick brown fox jumps over the lazy dog. This sentence contains every letter of the alphabet.",
    "long": "In a hole in the ground there lived a hobbit. Not a nasty, dirty, wet hole, filled with the ends of worms and an oozy smell, nor yet a dry, bare, sandy hole with nothing in it to sit down on or to eat: it was a hobbit-hole, and that means comfort.",
    "very_long": "This is a test. " * 200  # Should exceed max length for testing
}

TEST_PARAMETERS = {
    "default": {"exaggeration": 0.5, "cfg_weight": 0.5, "temperature": 0.8},
    "low_exaggeration": {"exaggeration": 0.3, "cfg_weight": 0.5, "temperature": 0.8},
    "high_exaggeration": {"exaggeration": 0.8, "cfg_weight": 0.5, "temperature": 0.8},
    "fast_speech": {"exaggeration": 0.5, "cfg_weight": 0.2, "temperature": 0.8},
    "slow_speech": {"exaggeration": 0.5, "cfg_weight": 0.8, "temperature": 0.8},
    "low_randomness": {"exaggeration": 0.5, "cfg_weight": 0.5, "temperature": 0.4},
    "high_randomness": {"exaggeration": 0.5, "cfg_weight": 0.5, "temperature": 1.2},
}


# Helper functions for tests
def generate_speech_and_validate(api_client, text, output_file=None, params=None, endpoint="/v1/audio/speech"):
    """Generate speech and validate response"""
    import time
    
    payload = {"input": text, "conversation_id": f"test-{uuid.uuid4().hex}"}
    if params:
        payload.update(params)
        payload.setdefault("conversation_id", f"test-{uuid.uuid4().hex}")
    
    start_time = time.time()
    response = api_client.post(endpoint, json=payload)
    duration = time.time() - start_time
    
    result = {
        "success": response.status_code == 200,
        "status_code": response.status_code,
        "duration": duration,
        "payload": payload
    }
    
    if response.status_code == 200:
        result["audio_size"] = len(response.content)
        result["content"] = response.content
        
        if output_file:
            output_file.parent.mkdir(parents=True, exist_ok=True)
            with open(output_file, "wb") as f:
                f.write(response.content)
            result["output_file"] = output_file
    else:
        try:
            result["error"] = response.json()
        except:
            result["error"] = response.text
    
    return result


def run_concurrent_requests(api_client, requests_data, max_workers=3):
    """Run multiple requests concurrently"""
    import time
    from concurrent.futures import ThreadPoolExecutor, as_completed
    
    results = []
    
    def make_request(request_data):
        endpoint = request_data.get("endpoint", "/v1/audio/speech")
        payload = request_data.get("payload", {})
        if "conversation_id" not in payload:
            payload = dict(payload)
            payload["conversation_id"] = f"batch-{uuid.uuid4().hex}"
        request_id = request_data.get("id", 0)
        
        try:
            start_time = time.time()
            response = api_client.post(endpoint, json=payload)
            duration = time.time() - start_time
            
            return {
                "id": request_id,
                "success": response.status_code == 200,
                "status_code": response.status_code,
                "duration": duration,
                "audio_size": len(response.content) if response.status_code == 200 else 0,
                "payload": payload
            }
        except Exception as e:
            return {
                "id": request_id,
                "success": False,
                "error": str(e),
                "duration": time.time() - start_time,
                "payload": payload
            }
    
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(make_request, data) for data in requests_data]
        results = [future.result() for future in as_completed(futures)]
    
    return sorted(results, key=lambda x: x.get("id", 0))


class TestHealthEndpoints:
    """Test health and basic endpoint functionality"""
    
    def test_health_check(self, api_client):
        """Test the health check endpoint"""
        response = api_client.get("/health")
        assert response.status_code == 200
        
        data = response.json()
        assert "status" in data
        
    def test_models_endpoint(self, api_client):
        """Test the models listing endpoint"""
        response = api_client.get("/v1/models")
        assert response.status_code == 200
        
        data = response.json()
        assert "data" in data or "models" in data
        
    def test_api_documentation_endpoints(self, api_client):
        """The schema is served; the CDN-backed Swagger UI and ReDoc pages are off"""
        response = api_client.get("/openapi.json")
        assert response.status_code == 200

        # Both pages load their assets from cdn.jsdelivr.net, and the running
        # service opens no internet connection.
        for page in ("/docs", "/redoc"):
            response = api_client.get(page)
            assert response.status_code == 404, f"{page} answered {response.status_code}"


class TestTextToSpeechJSON:
    """Test the main JSON text-to-speech endpoint"""
    
    @pytest.mark.parametrize("text_key", ["short", "medium", "long"])
    def test_tts_json_with_various_texts(self, api_client, test_output_dir, text_key):
        """Test TTS JSON endpoint with various text lengths"""
        text = TEST_TEXTS[text_key]
        output_file = test_output_dir / f"test_json_{text_key}.wav"
        
        result = generate_speech_and_validate(
            api_client, text, output_file, TEST_PARAMETERS["default"]
        )
        
        assert result["success"], f"TTS failed: {result.get('error', 'Unknown error')}"
        assert result["audio_size"] > 0
        assert result["duration"] > 0
        assert output_file.exists()
        
    @pytest.mark.parametrize("param_key", list(TEST_PARAMETERS.keys()))
    def test_tts_json_with_custom_parameters(self, api_client, test_output_dir, param_key):
        """Test TTS JSON endpoint with various parameter combinations"""
        text = TEST_TEXTS["medium"]
        params = TEST_PARAMETERS[param_key]
        output_file = test_output_dir / f"test_json_params_{param_key}.wav"
        
        result = generate_speech_and_validate(
            api_client, text, output_file, params
        )
        
        assert result["success"], f"TTS failed with {param_key}: {result.get('error', 'Unknown error')}"
        assert result["audio_size"] > 0
        
    def test_tts_json_with_ignored_openai_params(self, api_client, test_output_dir):
        """Test that OpenAI parameters are gracefully ignored"""
        text = TEST_TEXTS["short"]
        params = {
            "voice": "alloy",  # Should be ignored
            "response_format": "wav",  # Should be ignored
            "speed": 1.0,  # Should be ignored
            "exaggeration": 0.7
        }
        output_file = test_output_dir / "test_json_openai_params.wav"
        
        result = generate_speech_and_validate(
            api_client, text, output_file, params
        )
        
        assert result["success"], f"TTS failed: {result.get('error', 'Unknown error')}"
        assert result["audio_size"] > 0


class TestTextToSpeechUpload:
    """Test the upload endpoint (form data, no file)"""
    
    @pytest.mark.parametrize("text_key", ["short", "medium"])
    def test_tts_upload_without_file(self, api_client, test_output_dir, text_key):
        """Test upload endpoint without file upload"""
        text = TEST_TEXTS[text_key]
        params = TEST_PARAMETERS["default"]
        
        data = {"input": text, **params}
        
        response = api_client.post("/v1/audio/speech/upload", data=data)
        assert response.status_code == 200
        
        output_file = test_output_dir / f"test_upload_{text_key}.wav"
        with open(output_file, "wb") as f:
            f.write(response.content)
        
        assert len(response.content) > 0
        assert output_file.exists()
        
    def test_tts_upload_with_custom_params(self, api_client, test_output_dir):
        """Test upload endpoint with custom parameters"""
        text = TEST_TEXTS["short"]
        params = TEST_PARAMETERS["high_exaggeration"]
        
        data = {"input": text, **params}
        
        response = api_client.post("/v1/audio/speech/upload", data=data)
        assert response.status_code == 200
        
        output_file = test_output_dir / "test_upload_custom.wav"
        with open(output_file, "wb") as f:
            f.write(response.content)
        
        assert len(response.content) > 0


class TestErrorHandling:
    """Test error handling with invalid requests"""
    
    def test_missing_input_json(self, api_client):
        """Test missing input field (JSON endpoint)"""
        response = api_client.post(
            "/v1/audio/speech",
            json={"voice": "alloy"}
        )
        assert response.status_code == 422  # FastAPI validation error
        
    def test_missing_input_upload(self, api_client):
        """Test missing input field (upload endpoint)"""
        response = api_client.post(
            "/v1/audio/speech/upload",
            data={"voice": "alloy"}
        )
        assert response.status_code == 422  # FastAPI validation error
        
    def test_empty_input_json(self, api_client):
        """Test empty input (JSON)"""
        response = api_client.post(
            "/v1/audio/speech",
            json={"input": ""}
        )
        assert response.status_code == 422  # FastAPI validation error
        
    def test_empty_input_upload(self, api_client):
        """Test empty input (upload)"""
        response = api_client.post(
            "/v1/audio/speech/upload",
            data={"input": ""}
        )
        assert response.status_code == 422  # FastAPI validation error
        
    def test_invalid_parameter_range_json(self, api_client):
        """Test invalid parameter ranges (JSON)"""
        response = api_client.post(
            "/v1/audio/speech",
            json={"input": "test", "exaggeration": 5.0}  # Out of range
        )
        assert response.status_code == 422
        
    def test_text_too_long_json(self, api_client):
        """Test very long text (JSON)"""
        long_text = TEST_TEXTS["very_long"]
        response = api_client.post(
            "/v1/audio/speech",
            json={"input": long_text}
        )
        assert response.status_code == 400  # Text too long


class TestConcurrentRequests:
    """Test concurrent request handling"""
    
    @pytest.mark.slow
    def test_concurrent_json_requests(self, api_client):
        """Test concurrent JSON requests"""
        requests_data = [
            {
                "id": i,
                "endpoint": "/v1/audio/speech",
                "payload": {
                    "input": f"Concurrent test request {i}",
                    "exaggeration": 0.5 + (i * 0.1)
                }
            }
            for i in range(3)
        ]
        
        results = run_concurrent_requests(api_client, requests_data, max_workers=3)
        
        assert len(results) == 3
        successful_results = [r for r in results if r["success"]]
        assert len(successful_results) >= 2  # Allow for some failures in concurrent scenarios
        
        for result in successful_results:
            assert result["audio_size"] > 0
            assert result["duration"] > 0
            
    @pytest.mark.slow
    def test_concurrent_upload_requests(self, api_client):
        """Test concurrent upload requests"""
        requests_data = [
            {
                "id": i,
                "endpoint": "/v1/audio/speech/upload", 
                "payload": {
                    "input": f"Concurrent upload test {i}",
                    "temperature": 0.8 + (i * 0.1)
                }
            }
            for i in range(2)
        ]
        
        results = run_concurrent_requests(api_client, requests_data, max_workers=2)
        
        assert len(results) == 2
        successful_results = [r for r in results if r["success"]]
        assert len(successful_results) >= 1  # Allow for some failures
        
        for result in successful_results:
            assert result["audio_size"] > 0


class TestPerformanceMetrics:
    """Test performance and timing"""
    
    def test_tts_performance_baseline(self, api_client):
        """Test basic performance metrics"""
        text = TEST_TEXTS["medium"]
        
        result = generate_speech_and_validate(
            api_client, text, params=TEST_PARAMETERS["default"]
        )
        
        assert result["success"]
        assert result["duration"] < 30  # Should complete within 30 seconds
        assert result["audio_size"] > 1000  # Should generate reasonable amount of audio
        
        # Check audio size to duration ratio (rough quality check)
        audio_per_second = result["audio_size"] / result["duration"]
        assert audio_per_second > 1000  # Basic sanity check


# /metrics of the real app, driven in-process, against contract/metrics.txt of this
# repository: the build host checks images against it and clients read these
# families by name.
CONTRACT_PATH = Path(__file__).resolve().parents[1] / "contract" / "metrics.txt"
# Every family of the service carries one of these prefixes; prometheus_client
# adds its own process_* and python_* families, which are not part of the contract.
SERVICE_PREFIXES = ("tts_", "gpu_", "cgroup_")
CLIENT_LIBRARY_PREFIXES = ("process_", "python_")

TTS_CACHE_COUNTERS = (
    "tts_voice_prompt_cache_hits_total",
    "tts_voice_prompt_cache_misses_total",
    "tts_conversation_audio_cache_hits_total",
    "tts_conversation_audio_cache_misses_total",
    "tts_conversation_slot_evictions_total",
    "tts_missing_conversation_id_total",
)
TTS_REQUEST_SAMPLES = (
    "tts_requests_total",
    "tts_errors_total",
    "tts_inflight",
    "tts_queue_depth",
    "tts_request_seconds_count",
    "tts_audio_seconds_total",
    "tts_synthesis_seconds_total",
    "tts_gpu_seconds_total",
)


def _metrics_app():
    """The real app.main plus its metrics module; torch and chatterbox stubbed only if absent."""
    pytest.importorskip("prometheus_client")
    pytest.importorskip("httpx")
    with stubbed_missing_model_dependencies():
        app_main = importlib.import_module("app.main")
    metrics = sys.modules["app.core.metrics"]
    assert metrics.PROMETHEUS_AVAILABLE
    return app_main, metrics


def _families(text):
    from prometheus_client.parser import text_string_to_metric_families

    return {
        family.name: family
        for family in text_string_to_metric_families(text)
        if not family.name.endswith("_created")
    }


def _samples(text):
    """Unlabelled sample name -> value."""
    return {
        sample.name: sample.value
        for family in _families(text).values()
        for sample in family.samples
        if not sample.labels
    }


def _contract_classes(text):
    """Family name -> `# contract:` class of the fixture (counters also under their _total name)."""
    classes = {}
    pending = None
    for line in text.splitlines():
        if line.startswith("# contract:"):
            pending = line.split(":", 1)[1].strip()
        elif line.startswith("# HELP ") and pending:
            name = line.split()[2]
            classes[name] = pending
            classes[name.removesuffix("_total")] = pending
            pending = None
    return classes


class _StubModel:
    """Stands in for ChatterboxTTS: generate() returns a (1, samples) waveform at self.sr."""

    sr = 24000

    def __init__(self, device="cuda", samples=48000, release=None):
        self.device = device
        self.samples = samples
        self.release = release

    def generate(self, **_kwargs):
        if self.release is not None:
            assert self.release.wait(10), "stub synthesis was never released"
        else:
            time.sleep(0.02)
        return SimpleNamespace(shape=(1, self.samples))


class TestMetricsEndpoint:
    """GET /metrics of the real app in-process - these need no server on :4123."""

    @pytest.fixture(autouse=True)
    def check_api_health(self):
        """Replaces the session-wide live-server check for this class only."""
        yield

    @pytest.fixture
    def stubbed_synthesis(self, monkeypatch):
        """The real /v1/audio/speech route; only voice lookup and the model are stubbed."""
        from fastapi import HTTPException

        app_main, metrics = _metrics_app()
        speech = sys.modules["app.api.endpoints.speech"]
        scheduler = sys.modules["app.core.inference_scheduler"]
        models = {}

        async def generate_speech_internal(*, text, **_kwargs):
            if text == "fail":
                raise HTTPException(
                    status_code=500,
                    detail={"error": {"message": "stubbed failure", "type": "generation_error"}},
                )
            await scheduler.run_model_generate(models.get(text, _StubModel()), text=text)
            return io.BytesIO(b"RIFF")

        async def skip_error_log(**_kwargs):
            return None

        monkeypatch.setattr(speech, "generate_speech_internal", generate_speech_internal)
        monkeypatch.setattr(speech, "resolve_voice_path_and_language", lambda _voice: ("voice.wav", "en"))
        # The real error log resolves the voice library, which creates ./voices.
        monkeypatch.setattr(app_main, "log_tts_http_error", skip_error_log)
        return app_main, metrics, scheduler, models

    def test_metrics_endpoint_exposes_cache_counters_and_tts_families(self):
        from fastapi.testclient import TestClient

        app_main, metrics = _metrics_app()
        response = TestClient(app_main.app).get("/metrics", follow_redirects=False)

        assert response.status_code == 200
        # The format scrapers ask for and the other three speech images serve.
        assert response.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"
        samples = _samples(response.text)
        for name in TTS_CACHE_COUNTERS + TTS_REQUEST_SAMPLES:
            assert name in samples, name
        # Without CUDA or NVML the conditional families are absent, never a made-up 0.
        if metrics.read_cuda_memory() is None:
            assert "tts_gpu_memory_reserved_bytes" not in samples
            assert "tts_gpu_memory_max_allocated_bytes" not in samples
        if not metrics.read_nvml_gpus():
            assert not [name for name in _families(response.text) if name.startswith("gpu_")]
        assert any(
            middleware.cls is metrics.SynthesisMetricsMiddleware
            for middleware in app_main.app.user_middleware
        )

    def test_synthesis_increments_requests_and_audio_seconds(self, stubbed_synthesis):
        from fastapi.testclient import TestClient

        app_main, _metrics, _scheduler, _models = stubbed_synthesis
        client = TestClient(app_main.app)
        before = _samples(client.get("/metrics").text)

        answered = client.post("/v1/audio/speech", json={"input": "Guten Tag.", "conversation_id": "metrics-test"})
        failed = client.post("/v1/audio/speech", json={"input": "fail", "conversation_id": "metrics-test"})
        after = _samples(client.get("/metrics").text)

        def delta(name):
            return after[name] - before[name]

        assert answered.status_code == 200
        assert failed.status_code == 500
        assert delta("tts_requests_total") == 2
        assert delta("tts_errors_total") == 1
        assert delta("tts_request_seconds_count") == 2
        # 48000 samples at 24000 Hz; the failed request never reached the model.
        assert delta("tts_audio_seconds_total") == pytest.approx(2.0)
        assert delta("tts_synthesis_seconds_total") >= 0.02
        # The stub sits on "cuda", so every synthesis second is a GPU second.
        assert delta("tts_gpu_seconds_total") == pytest.approx(delta("tts_synthesis_seconds_total"))
        assert after["tts_inflight"] == 0
        assert after["tts_queue_depth"] == 0

    def test_queue_depth_counts_requests_waiting_for_the_model(self, stubbed_synthesis):
        import httpx

        app_main, _metrics, scheduler, models = stubbed_synthesis
        release = threading.Event()
        models["first"] = _StubModel(device="cpu", release=release)
        models["second"] = _StubModel(device="cpu")

        async def scenario():
            transport = httpx.ASGITransport(app=app_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                baseline = _samples((await client.get("/metrics")).text)
                first = asyncio.create_task(
                    client.post("/v1/audio/speech", json={"input": "first", "conversation_id": "queue-a"})
                )
                second = None
                try:
                    await _wait_for(lambda: scheduler.get_inference_queue_stats()["active"] == 1)
                    second = asyncio.create_task(
                        client.post("/v1/audio/speech", json={"input": "second", "conversation_id": "queue-b"})
                    )
                    await _wait_for(lambda: scheduler.get_inference_queue_stats()["queued"] == 1)
                    during = _samples((await client.get("/metrics")).text)
                finally:
                    release.set()
                responses = [await first] + ([await second] if second else [])
                after = _samples((await client.get("/metrics")).text)
            return baseline, during, responses, after

        baseline, during, responses, after = asyncio.run(asyncio.wait_for(scenario(), 20))

        assert [response.status_code for response in responses] == [200, 200]
        # One request holds the model, one waits for it.
        assert during["tts_inflight"] - baseline["tts_inflight"] == 2
        assert during["tts_queue_depth"] - baseline["tts_queue_depth"] == 1
        assert after["tts_inflight"] == 0
        assert after["tts_queue_depth"] == 0

    def test_contract_families_carry_only_the_service_prefixes(self):
        """No family name of the contract carries a deployment prefix."""
        pytest.importorskip("prometheus_client")
        from prometheus_client.parser import text_string_to_metric_families

        text = CONTRACT_PATH.read_text(encoding="utf-8")
        names = [family.name for family in text_string_to_metric_families(text)]
        assert len(names) == 23
        assert [name for name in names if not name.startswith(SERVICE_PREFIXES)] == []

    def test_metric_names_match_the_service_contract(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient
        from prometheus_client.parser import text_string_to_metric_families

        # Fails, never skips: the build host checks every image against this file.
        assert CONTRACT_PATH.is_file(), f"{CONTRACT_PATH} is missing"
        contract_text = CONTRACT_PATH.read_text(encoding="utf-8")
        contract = {family.name: family.type for family in text_string_to_metric_families(contract_text)}
        classes = _contract_classes(contract_text)
        assert set(contract) <= set(classes), "every contract family carries a `# contract:` class"

        app_main, metrics = _metrics_app()
        client = TestClient(app_main.app)
        (tmp_path / "cpu.stat").write_text("usage_usec 2210000000\nuser_usec 1500000000\n")
        (tmp_path / "memory.current").write_text("5800000000\n")
        (tmp_path / "memory.peak").write_text("7300000000\n")
        monkeypatch.setattr(metrics, "CGROUP_ROOT", tmp_path)

        # No CUDA, no NVML, cgroup v2 readable: every required and cgroup family,
        # the cuda/nvml ones absent.
        monkeypatch.setattr(metrics, "read_cuda_memory", lambda: None)
        monkeypatch.setattr(metrics, "read_nvml_gpus", lambda: [])
        served = _families(client.get("/metrics").text)
        for name, kind in contract.items():
            if classes[name] in ("required", "cgroup"):
                assert name in served, name
                assert served[name].type == kind, name
            else:
                assert name not in served, name
        assert _samples(client.get("/metrics").text)["cgroup_cpu_seconds_total"] == pytest.approx(2210.0)

        # No cgroup v2: the container families are absent, never process values.
        monkeypatch.setattr(metrics, "CGROUP_ROOT", tmp_path / "absent")
        assert not [name for name in _families(client.get("/metrics").text) if name.startswith("cgroup_")]
        monkeypatch.setattr(metrics, "CGROUP_ROOT", tmp_path)

        # CUDA and one NVML card: every contract family with its TYPE, no service family beyond it.
        monkeypatch.setattr(metrics, "read_cuda_memory", lambda: (6442450944.0, 5368709120.0))
        monkeypatch.setattr(
            metrics,
            "read_nvml_gpus",
            lambda: [
                metrics.GpuReading(
                    uuid="GPU-8f1c2d3e-4b5a-6978-8a9b-0c1d2e3f4a5b",
                    utilization_percent=41.0,
                    memory_used_bytes=20500000000.0,
                    memory_total_bytes=34190917632.0,
                    temperature_celsius=62.0,
                )
            ],
        )
        served = _families(client.get("/metrics").text)
        for name, kind in contract.items():
            assert name in served, name
            assert served[name].type == kind, name
        assert {name for name in served if name.startswith(SERVICE_PREFIXES)} == set(contract)
        assert [
            name for name in served if not name.startswith(SERVICE_PREFIXES + CLIENT_LIBRARY_PREFIXES)
        ] == [], "a family outside the service prefixes"
        for name, family in served.items():
            if name.startswith("gpu_"):
                assert [set(sample.labels) for sample in family.samples] == [{"uuid"}], name


async def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


if __name__ == "__main__":
    # For backward compatibility, allow running as script
    pytest.main([__file__, "-v"]) 