"""Explicit bounded, non-business readiness probes; never load model weights."""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from pathlib import Path

import httpx
from celery.exceptions import TimeoutError as CeleryTimeoutError

from app.core.celery import celery_app
from app.core.config import settings
from app.media.assets import manifest_status, worker_asset_generations

_CAPABILITY_QUEUES = {"sing": "media", "tts": "media", "play": "fast", "request": "fast"}
PROBE_TTL_SECONDS = 60


def worker_device() -> dict:
    """Actual runtime check, not a GPU executable/driver presence check."""
    device = str(settings.media_device).lower().strip()
    try:
        import torch  # noqa: PLC0415

        cuda = bool(torch.cuda.is_available() and torch.cuda.device_count() > 0)
        if device in {"gpu", "cuda"} or device.startswith("cuda:"):
            selected = int(device.split(":", 1)[1]) if ":" in device else int(settings.sing_cuda_device)
            if not cuda or selected < 0 or selected >= torch.cuda.device_count():
                return {"status": "failed", "reason": "cuda_unavailable", "device": device}
            torch.cuda.get_device_properties(selected)
            return {"status": "passed", "device": f"cuda:{selected}"}
        if device == "auto" and cuda:
            torch.cuda.get_device_properties(0)
            return {"status": "passed", "device": "cuda:0"}
        if device not in {"cpu", "auto"}:
            return {"status": "unknown", "reason": "device_unrecognized", "device": "unknown"}
        return {"status": "passed", "device": "cpu"}
    except Exception:
        return {"status": "failed", "reason": "torch_runtime_unavailable"}


def _tool_works(name: str) -> bool:
    executable = shutil.which(name)
    if not executable:
        return False
    try:
        return (
            subprocess.run(
                [executable, "-version"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, check=False
            ).returncode
            == 0
        )  # noqa: S603
    except (OSError, subprocess.TimeoutExpired):
        return False


def _source_probe(capabilities: list[str]) -> dict:
    evidence = {}
    if "play" in capabilities:
        try:
            from app.workers.fast.play_tasks import get_random_song  # noqa: PLC0415

            path, _ = get_random_song("")
            evidence["play"] = {
                "status": "passed" if path and Path(path).is_file() and Path(path).stat().st_size > 0 else "failed",
                "reason": "local_play_cache",
            }
        except (OSError, ImportError):
            evidence["play"] = {"status": "unknown", "reason": "cache_probe_unavailable"}
    if "request" in capabilities:
        try:
            with httpx.Client(trust_env=False, follow_redirects=False, timeout=2) as client:
                response = client.head("https://music.163.com/")
            evidence["request"] = {
                "status": "passed" if 200 <= response.status_code < 400 else "failed",
                "reason": "ncm_source_reachability",
                "login": "not_verified",
            }
        except httpx.HTTPError:
            evidence["request"] = {"status": "failed", "reason": "ncm_source_unreachable"}
    return evidence


def worker_probe_snapshot(queue: str, probe_id: str, actual_queue: str, capabilities: list[str]) -> dict:
    tasks = sorted(name for name in _CAPABILITY_QUEUES if name in celery_app.tasks)
    return {
        "probe_id": probe_id,
        "queue": actual_queue,
        "consumer": actual_queue == queue,
        "registered_capabilities": tasks,
        "device": worker_device() if queue == "media" else {"status": "not_required"},
        "source": _source_probe(capabilities) if queue == "fast" else {},
        "asset_generations": worker_asset_generations(capabilities),
        "audio_tools": {"ffmpeg": _tool_works("ffmpeg"), "ffprobe": _tool_works("ffprobe")},
    }


def _queue_probe(queue: str, capabilities: list[str]) -> dict:
    probe_id = uuid.uuid4().hex
    try:
        result = celery_app.send_task(
            "media.readiness_probe",
            args=[queue, probe_id, capabilities],
            queue=queue,
            expires=12,
            retry=False,
        )
        snapshot = result.get(timeout=8, interval=0.2)
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("probe_id") != probe_id
            or snapshot.get("queue") != queue
            or not snapshot.get("consumer")
        ):
            return {"status": "failed", "reason": "probe_mismatch"}
        return {"status": "passed", **snapshot}
    except CeleryTimeoutError:
        return {"status": "failed", "reason": "consumer_timeout"}
    except Exception:
        return {"status": "failed", "reason": "queue_probe_failed"}


def _callback_probe(probe_id: str | None) -> dict:
    if probe_id is None:
        return {"status": "unknown", "reason": "callback_challenge_missing"}
    if len(probe_id) != 32 or any(c not in "0123456789abcdef" for c in probe_id):
        return {"status": "failed", "reason": "callback_challenge_invalid"}
    token = str(settings.api_bearer_token or "").strip()
    if not token:
        return {"status": "failed", "reason": "auth_unconfigured"}
    url = f"http://{settings.callback_host}:{settings.callback_port}/pallas/api/internal/media-probe/{probe_id}"
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=3) as client:
            result = client.post(url, headers={"Authorization": f"Bearer {token}"})
        if result.status_code == 404:
            return {"status": "unknown", "reason": "callback_probe_unsupported"}
        if result.status_code in {401, 403}:
            return {"status": "failed", "reason": "callback_auth_failed"}
        result.raise_for_status()
        payload = result.json()
        if payload.get("probe_id") == probe_id and payload.get("ok") is True:
            return {"status": "passed"}
        return {"status": "failed", "reason": "callback_probe_mismatch"}
    except Exception:
        return {"status": "failed", "reason": "callback_unreachable"}


def readiness_snapshot(capabilities: list[str], *, execute: bool = False, callback_probe_id: str | None = None) -> dict:
    from app.media.models import load_media_models  # noqa: PLC0415

    if not capabilities or set(capabilities) - set(_CAPABILITY_QUEUES):
        raise ValueError("unknown_capability")
    manifest = manifest_status(capabilities=capabilities)
    config = load_media_models()
    queue_evidence = dict.fromkeys(
        sorted({_CAPABILITY_QUEUES[c] for c in capabilities}), {"status": "unknown", "reason": "not_probed"}
    )
    callback = {"status": "unknown", "reason": "not_probed"}
    if execute:
        queue_evidence = {
            q: _queue_probe(q, [cap for cap in capabilities if _CAPABILITY_QUEUES[cap] == q]) for q in queue_evidence
        }
        callback = _callback_probe(callback_probe_id)
    evidence = {}
    for cap in capabilities:
        needed = manifest["capabilities"][cap]
        assets_ready = all(manifest["assets"][aid]["ready"] for aid in needed)
        queue = queue_evidence[_CAPABILITY_QUEUES[cap]]
        requirements = {
            "api_auth": {"status": "passed"},
            "queue_consumer": queue,
            "capability_registered": {
                "status": "unknown"
                if queue["status"] != "passed"
                else "passed"
                if cap in queue.get("registered_capabilities", [])
                else "failed"
            },
            "callback": callback,
            "assets": {
                "status": "passed" if assets_ready else "failed",
                "missing": [aid for aid in needed if not manifest["assets"][aid]["ready"]],
            },
        }
        if cap in {"sing", "tts"}:
            requirements["device"] = queue.get("device", {"status": "unknown"})
            requirements["asset_generation"] = queue.get("asset_generations", {}).get(cap, {"status": "unknown"})
            requirements["audio_tools"] = {
                "status": "unknown"
                if queue["status"] != "passed"
                else "passed"
                if all(queue.get("audio_tools", {}).get(tool) for tool in ("ffmpeg", "ffprobe"))
                else "failed"
            }
            if cap == "tts":
                voice = Path(config["tts"].get("ref_audio_path", ""))
                requirements["voice"] = {
                    "status": "passed" if voice.is_file() and voice.stat().st_size > 0 else "failed"
                }
                requirements["model_config"] = {
                    "status": "passed" if Path("resource/tts/configs/tts_infer.yaml").is_file() else "failed"
                }
            else:
                # A speaker model can be supplied separately; default ID is config-based.
                speaker = str(config["sing"].get("default_speaker", ""))
                voice_path = Path(settings.svc_models_root) / speaker
                requirements["voice"] = {
                    "status": "passed"
                    if speaker
                    and voice_path.is_dir()
                    and any(p.is_file() for pattern in ("*.pt", "*.pth") for p in voice_path.glob(pattern))
                    else "failed"
                }
            requirements["model_inference"] = {"status": "unknown", "reason": "model_inference_not_run"}
        else:
            requirements["source"] = queue.get("source", {}).get(
                cap, {"status": "unknown", "reason": "source_not_probed"}
            )
        states = {record["status"] for record in requirements.values()}
        evidence[cap] = {
            "status": "failed" if "failed" in states else "unknown" if "unknown" in states else "passed",
            "checks": requirements,
        }
    now = time.time()
    return {
        "probe_version": 1,
        "checked_at": now,
        "expires_at": now + PROBE_TTL_SECONDS if execute else None,
        "api_auth": "passed",
        "capabilities": evidence,
    }
