"""唱歌说话人 / TTS 音色清单与默认项（落盘 data/media_models.json）。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path  # noqa: TC003
from typing import Any

from app.core.config import settings
from app.core.logger import logger
from app.media.assets import detect_deploy_mode, repo_root
from app.media.sing.ddsp_compat import (
    filter_backends_by_ddsp_checkpoint,
    resolve_ddsp_model_for_probe,
)

_LOCK = threading.Lock()

_DEFAULT_TTS = {
    "ref_audio_path": "resource/tts/ref_audio/进驻设施.wav",
    "prompt_text": "この角で家具を倒してしまわないよう、気をつけますね。",
    "prompt_lang": "ja",
    "text_lang": "zh",
}

_DEFAULT_SING = {
    "default_speaker": "pallas",
    # 空字符串 = 按 registry.yaml fallback_order；非空则优先尝试该 backend，失败仍回退
    "preferred_backend": "",
    # 按音色覆盖全局 preferred：{ "pallas": "ddsp_6.2", ... }；缺省或空串 = 用全局
    "speaker_backends": {},
}

_DEFAULT_TRANSLATOR = {
    "enable": False,
    "provider": "baidu",
    "baidu_app_id": "",
    "baidu_secret_key": "",
    "youdao_app_key": "",
    "youdao_app_secret": "",
}

_TRANSLATOR_MASK = "****"


def media_models_path(root: Path | None = None) -> Path:
    base = repo_root(root)
    return base / "data" / "media_models.json"


_SONG_CACHE_FIELDS = ("song_cache_days", "song_cache_size", "song_cache_max_gb")


def normalize_song_cache_value(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 须为整数")
    minimum, maximum = (1, 3650) if name == "song_cache_days" else (0, 10000)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 须在 {minimum}..{maximum} 范围内")
    return value


def settings_song_cache_value(name: str, fallback: int) -> int:
    try:
        return normalize_song_cache_value(name, getattr(settings, name, fallback))
    except ValueError:
        return fallback


def _default_payload() -> dict[str, Any]:
    sing = dict(_DEFAULT_SING)
    sing["song_cache_days"] = settings_song_cache_value("song_cache_days", 30)
    sing["song_cache_size"] = settings_song_cache_value("song_cache_size", 100)
    sing["song_cache_max_gb"] = settings_song_cache_value("song_cache_max_gb", 0)
    return {
        "sing": sing,
        "tts": dict(_DEFAULT_TTS),
    }


def _read_raw_media_models(root: Path | None = None) -> dict[str, Any]:
    path = media_models_path(root)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("failed to read media_models.json: {}", exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def _normalize_translator_dict(raw: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(_DEFAULT_TRANSLATOR)
    if not isinstance(raw, dict):
        return out
    if "enable" in raw:
        out["enable"] = bool(raw.get("enable"))
    provider = str(raw.get("provider") or "").strip().lower()
    if provider in {"baidu", "youdao"}:
        out["provider"] = provider
    for key in ("baidu_app_id", "baidu_secret_key", "youdao_app_key", "youdao_app_secret"):
        val = raw.get(key)
        if isinstance(val, str):
            out[key] = val.strip()
    return out


def _translator_from_settings() -> dict[str, Any]:
    provider = str(settings.default_translator or "baidu").strip().lower()
    if provider not in {"baidu", "youdao"}:
        provider = "baidu"
    return {
        "enable": bool(settings.translator_enable),
        "provider": provider,
        "baidu_app_id": str(settings.baidu_app_id or "").strip(),
        "baidu_secret_key": str(settings.baidu_secret_key or "").strip(),
        "youdao_app_key": str(settings.youdao_app_key or "").strip(),
        "youdao_app_secret": str(settings.youdao_app_secret or "").strip(),
    }


def _public_translator_view(cfg: dict[str, Any], *, source: str, writable: bool) -> dict[str, Any]:
    return {
        "enable": bool(cfg.get("enable")),
        "provider": str(cfg.get("provider") or "baidu"),
        "baidu_app_id": str(cfg.get("baidu_app_id") or ""),
        "baidu_secret_configured": bool(str(cfg.get("baidu_secret_key") or "").strip()),
        "youdao_app_key": str(cfg.get("youdao_app_key") or ""),
        "youdao_secret_configured": bool(str(cfg.get("youdao_app_secret") or "").strip()),
        "source": source,
        "writable": writable,
    }


def _normalize_speaker_backends(raw: Any) -> dict[str, str]:
    """speaker_id → backend_id；空值丢弃。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, val in raw.items():
        sid = str(key or "").strip()
        backend = str(val or "").strip()
        if sid and backend:
            out[sid] = backend
    return out


def load_media_models(root: Path | None = None) -> dict[str, Any]:
    payload = _default_payload()
    raw = _read_raw_media_models(root)
    if not raw:
        return payload
    sing = raw.get("sing") if isinstance(raw.get("sing"), dict) else {}
    tts = raw.get("tts") if isinstance(raw.get("tts"), dict) else {}
    if isinstance(sing.get("default_speaker"), str) and sing["default_speaker"].strip():
        payload["sing"]["default_speaker"] = sing["default_speaker"].strip()
    if isinstance(sing.get("preferred_backend"), str):
        payload["sing"]["preferred_backend"] = sing["preferred_backend"].strip()
    payload["sing"]["speaker_backends"] = _normalize_speaker_backends(sing.get("speaker_backends"))
    for key in _SONG_CACHE_FIELDS:
        if key in sing:
            try:
                payload["sing"][key] = normalize_song_cache_value(key, sing[key])
            except ValueError:
                pass
    for key in _DEFAULT_TTS:
        val = tts.get(key)
        if isinstance(val, str) and val.strip():
            payload["tts"][key] = val.strip()
    if isinstance(raw.get("translator"), dict):
        payload["translator"] = _normalize_translator_dict(raw.get("translator"))
    return payload


def save_media_models(payload: dict[str, Any], *, root: Path | None = None) -> dict[str, Any]:
    path = media_models_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_raw_media_models(root)
    merged = _default_payload()
    sing = payload.get("sing") if isinstance(payload.get("sing"), dict) else {}
    tts = payload.get("tts") if isinstance(payload.get("tts"), dict) else {}
    if isinstance(sing.get("default_speaker"), str) and sing["default_speaker"].strip():
        merged["sing"]["default_speaker"] = sing["default_speaker"].strip()
    if isinstance(sing.get("preferred_backend"), str):
        merged["sing"]["preferred_backend"] = sing["preferred_backend"].strip()
    merged["sing"]["speaker_backends"] = _normalize_speaker_backends(sing.get("speaker_backends"))
    for key in _SONG_CACHE_FIELDS:
        if key in sing:
            merged["sing"][key] = normalize_song_cache_value(key, sing[key])
    for key in _DEFAULT_TTS:
        val = tts.get(key)
        if isinstance(val, str) and val.strip():
            merged["tts"][key] = val.strip()
    # 保存音色/唱歌默认时保留已有翻译配置
    if isinstance(payload.get("translator"), dict):
        merged["translator"] = _normalize_translator_dict(payload.get("translator"))
    elif isinstance(existing.get("translator"), dict):
        merged["translator"] = _normalize_translator_dict(existing.get("translator"))
    with _LOCK:
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(json.dumps(merged, ensure_ascii=False, indent=2) + "\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, path)  # noqa: PTH105
        except OSError:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise
    return merged


def defaults_writable(root: Path | None = None) -> bool:
    """源码可写；Docker 若 data/ 可写也允许改默认（不删镜像权重）。"""
    mode = detect_deploy_mode(root)
    if mode == "source":
        return True
    base = repo_root(root)
    data = base / "data"
    try:
        data.mkdir(parents=True, exist_ok=True)
        probe = data / ".pallas_media_models_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_svc_registry():
    """懒加载，避免与 sing.svc_inference ↔ media_models 循环导入。"""
    try:
        from app.media.sing.registry import get_registry  # noqa: PLC0415
    except ImportError:
        return None
    try:
        return get_registry()
    except Exception as exc:
        logger.debug("svc registry unavailable: {}", exc)
        return None


def list_sing_speakers(root: Path | None = None) -> dict[str, Any]:
    base = repo_root(root)
    models_root = (base / settings.svc_models_root).resolve()
    speakers: list[dict[str, Any]] = []
    registry = get_svc_registry()

    if models_root.is_dir():
        for child in sorted(models_root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            # pretrain 是公共权重，不是说话人
            if child.name == "pretrain":
                continue
            backends: list[str] = []
            model_files: list[str] = []
            ready = False
            if registry is not None:
                try:
                    compatible = registry.compatible_backends(child)
                    probe_model = resolve_ddsp_model_for_probe(child, compatible)
                    compatible = filter_backends_by_ddsp_checkpoint(compatible, probe_model)
                    backends = [b.name for b in compatible]
                    model_files.extend(
                        match.name
                        for backend in compatible
                        for match in sorted(child.glob(backend.model_glob))
                        if match.is_file()
                    )
                    # 多 backend 可能命中同一文件
                    model_files = list(dict.fromkeys(model_files))
                    ready = bool(compatible)
                except Exception:
                    ready = False
            if not model_files:
                for pattern in ("*.pt", "*.pth", "G_*.pth"):
                    for match in sorted(child.glob(pattern)):
                        if match.is_file() and match.name not in model_files:
                            model_files.append(match.name)
                if not ready:
                    ready = bool(model_files) or (child / ".extracted").is_file()
            speakers.append({
                "id": child.name,
                "path": str(child.relative_to(base)).replace("\\", "/"),
                "backends": backends,
                "model_files": model_files,
                "ready": ready,
                "preferred_backend": "",
            })

    cfg = load_media_models(base)
    per = _normalize_speaker_backends(cfg["sing"].get("speaker_backends"))
    for row in speakers:
        row["preferred_backend"] = per.get(row["id"], "")
    return {
        "speakers": speakers,
        "default_speaker": str(cfg["sing"]["default_speaker"]),
        "preferred_backend": str(cfg["sing"].get("preferred_backend") or ""),
        "speaker_backends": per,
        "song_cache_days": cfg["sing"]["song_cache_days"],
        "song_cache_size": cfg["sing"]["song_cache_size"],
        "song_cache_max_gb": cfg["sing"]["song_cache_max_gb"],
        "sing_speakers_map": dict(settings.sing_speakers or {}),
        "writable": defaults_writable(base),
        "deploy_mode": detect_deploy_mode(base),
    }


def list_svc_backends(root: Path | None = None) -> dict[str, Any]:
    """列出 registry 中的 SVC backend，以及当前 preferred。"""
    from app.media.sing.ensure_backend import describe_backend_install  # noqa: PLC0415

    base = repo_root(root)
    cfg = load_media_models(base)
    preferred = str(cfg["sing"].get("preferred_backend") or "")
    backends: list[dict[str, Any]] = []
    fallback_order: list[str] = []
    registry = get_svc_registry()
    if registry is not None:
        try:
            fallback_order = list(registry.fallback_order)
            for name in fallback_order:
                backend = registry.backends.get(name)
                if backend is None:
                    continue
                install = describe_backend_install(name, root=base)
                backends.append({
                    "id": name,
                    "arg_style": getattr(backend.arg_style, "value", str(backend.arg_style)),
                    "model_glob": backend.model_glob,
                    "enabled": bool(backend.enabled),
                    "output_suffix": backend.output_suffix,
                    "script_present": install["script_present"],
                    "auto_installable": install["auto_installable"],
                    "checkout_path": install["path"],
                    "checkout_branch": install["branch"],
                })
            for name, backend in registry.backends.items():
                if name in {b["id"] for b in backends}:
                    continue
                install = describe_backend_install(name, root=base)
                backends.append({
                    "id": name,
                    "arg_style": getattr(backend.arg_style, "value", str(backend.arg_style)),
                    "model_glob": backend.model_glob,
                    "enabled": bool(backend.enabled),
                    "output_suffix": backend.output_suffix,
                    "script_present": install["script_present"],
                    "auto_installable": install["auto_installable"],
                    "checkout_path": install["path"],
                    "checkout_branch": install["branch"],
                })
        except Exception as exc:
            logger.debug("list_svc_backends: registry unavailable: {}", exc)
    return {
        "backends": backends,
        "fallback_order": fallback_order,
        "preferred_backend": preferred,
        "writable": defaults_writable(base),
        "deploy_mode": detect_deploy_mode(base),
    }


def get_sing_defaults(root: Path | None = None) -> dict[str, Any]:
    base = repo_root(root)
    cfg = load_media_models(base)
    return {
        "default_speaker": cfg["sing"]["default_speaker"],
        "preferred_backend": str(cfg["sing"].get("preferred_backend") or ""),
        "speaker_backends": _normalize_speaker_backends(cfg["sing"].get("speaker_backends")),
        "song_cache_days": cfg["sing"]["song_cache_days"],
        "song_cache_size": cfg["sing"]["song_cache_size"],
        "song_cache_max_gb": cfg["sing"]["song_cache_max_gb"],
        "writable": defaults_writable(base),
    }


def set_sing_defaults(
    *,
    default_speaker: str | None = None,
    preferred_backend: str | None = None,
    speaker_backends: dict[str, str] | None = None,
    song_cache_days: int | None = None,
    song_cache_size: int | None = None,
    song_cache_max_gb: int | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    base = repo_root(root)
    if not defaults_writable(base):
        raise PermissionError("当前部署不可写入唱歌默认配置")
    if all(
        value is None
        for value in (
            default_speaker,
            preferred_backend,
            speaker_backends,
            song_cache_days,
            song_cache_size,
            song_cache_max_gb,
        )
    ):
        raise ValueError(
            "至少提供 default_speaker、preferred_backend、speaker_backends、"
            "song_cache_days、song_cache_size 或 song_cache_max_gb"
        )

    cfg = load_media_models(base)
    if song_cache_days is not None:
        cfg["sing"]["song_cache_days"] = normalize_song_cache_value("song_cache_days", song_cache_days)
    if song_cache_size is not None:
        cfg["sing"]["song_cache_size"] = normalize_song_cache_value("song_cache_size", song_cache_size)
    if song_cache_max_gb is not None:
        cfg["sing"]["song_cache_max_gb"] = normalize_song_cache_value("song_cache_max_gb", song_cache_max_gb)

    if default_speaker is not None:
        speaker = default_speaker.strip()
        if not speaker:
            raise ValueError("default_speaker 不能为空")
        inventory = list_sing_speakers(base)
        known = {row["id"] for row in inventory["speakers"]}
        if known and speaker not in known:
            raise ValueError(f"未知说话人: {speaker}")
        cfg["sing"]["default_speaker"] = speaker

    catalog = list_svc_backends(base)
    known_backends = {row["id"] for row in catalog["backends"]}

    def _validate_backend(backend: str) -> str:
        name = backend.strip()
        if not name:
            return ""
        if known_backends and name not in known_backends:
            raise ValueError(f"未知 SVC backend: {name}")
        enabled = next((row for row in catalog["backends"] if row["id"] == name), None)
        if enabled is not None and not enabled.get("enabled", True):
            raise ValueError(f"backend 已禁用: {name}")
        return name

    if preferred_backend is not None:
        cfg["sing"]["preferred_backend"] = _validate_backend(preferred_backend)

    ensure_ids: list[str] = []
    if speaker_backends is not None:
        if not isinstance(speaker_backends, dict):
            raise ValueError("speaker_backends 须为对象")
        # 整表替换：控制台保存当前映射；空串/缺省键表示该音色改回用全局
        inventory_ids = {row["id"] for row in list_sing_speakers(base)["speakers"]}
        current: dict[str, str] = {}
        for raw_id, raw_backend in speaker_backends.items():
            sid = str(raw_id or "").strip()
            if not sid:
                continue
            if inventory_ids and sid not in inventory_ids:
                raise ValueError(f"未知说话人: {sid}")
            backend = _validate_backend(str(raw_backend or ""))
            if not backend:
                continue
            current[sid] = backend
            ensure_ids.append(backend)
        cfg["sing"]["speaker_backends"] = current

    save_media_models(cfg, root=base)
    out = get_sing_defaults(base)
    # 选了 DDSP 6.x 且本地没有脚本时后台自动拉取，避免卡住控制台请求
    from app.media.sing.ensure_backend import schedule_ensure_svc_backend  # noqa: PLC0415

    ensure_jobs: list[dict[str, Any]] = []
    if preferred_backend is not None and preferred_backend.strip():
        ensure_jobs.append(schedule_ensure_svc_backend(preferred_backend.strip(), root=base))
    ensure_jobs.extend(schedule_ensure_svc_backend(bid, root=base) for bid in dict.fromkeys(ensure_ids))
    if ensure_jobs:
        out["ensure_backend"] = ensure_jobs[0] if len(ensure_jobs) == 1 else ensure_jobs
    return out


def resolve_sing_speaker(speaker: str | None = None, *, root: Path | None = None) -> str:
    raw = (speaker or "").strip()
    if raw:
        return raw
    return str(load_media_models(root)["sing"]["default_speaker"] or "pallas")


def resolve_preferred_backend(speaker: str | None = None, *, root: Path | None = None) -> str:
    """音色级覆盖优先于全局 preferred_backend。"""
    cfg = load_media_models(root)["sing"]
    sid = (speaker or "").strip()
    if sid:
        per = _normalize_speaker_backends(cfg.get("speaker_backends"))
        local = per.get(sid, "")
        if local:
            return local
    return str(cfg.get("preferred_backend") or "").strip()


def order_backends_by_preference(candidates: list[Any], preferred: str) -> list[Any]:
    """把 preferred backend 提到队首，其余保持原顺序；找不到则原样返回。"""
    name = (preferred or "").strip()
    if not name or not candidates:
        return list(candidates)
    head = [b for b in candidates if getattr(b, "name", None) == name]
    if not head:
        return list(candidates)
    tail = [b for b in candidates if getattr(b, "name", None) != name]
    return head + tail


def list_tts_voices(root: Path | None = None) -> dict[str, Any]:
    base = repo_root(root)
    ref_dir = base / "resource" / "tts" / "ref_audio"
    voices: list[dict[str, Any]] = []
    if ref_dir.is_dir():
        for path in sorted(ref_dir.iterdir(), key=lambda p: p.name.lower()):
            if not path.is_file():
                continue
            if path.suffix.lower() not in {".wav", ".mp3", ".flac", ".ogg"}:
                continue
            rel = str(path.relative_to(base)).replace("\\", "/")
            voices.append({
                "id": path.stem,
                "path": rel,
                "name": path.name,
                "size_bytes": path.stat().st_size,
            })
    cfg = load_media_models(base)
    return {
        "voices": voices,
        "defaults": dict(cfg["tts"]),
        "writable": defaults_writable(base),
        "deploy_mode": detect_deploy_mode(base),
    }


def get_tts_defaults(root: Path | None = None) -> dict[str, Any]:
    base = repo_root(root)
    cfg = load_media_models(base)
    return {
        **dict(cfg["tts"]),
        "writable": defaults_writable(base),
    }


def set_tts_defaults(
    *,
    ref_audio_path: str | None = None,
    prompt_text: str | None = None,
    prompt_lang: str | None = None,
    text_lang: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    base = repo_root(root)
    if not defaults_writable(base):
        raise PermissionError("当前部署不可写入 TTS 默认配置")
    cfg = load_media_models(base)
    tts = dict(cfg["tts"])
    if ref_audio_path is not None:
        path = (ref_audio_path or "").strip().replace("\\", "/")
        if not path:
            raise ValueError("ref_audio_path 不能为空")
        abs_path = (base / path).resolve()
        if not str(abs_path).startswith(str(base.resolve())):
            raise ValueError("ref_audio_path 非法")
        if not abs_path.is_file():
            raise ValueError(f"参考音频不存在: {path}")
        tts["ref_audio_path"] = str(abs_path.relative_to(base)).replace("\\", "/")
    if prompt_text is not None:
        tts["prompt_text"] = str(prompt_text)
    if prompt_lang is not None and str(prompt_lang).strip():
        tts["prompt_lang"] = str(prompt_lang).strip()
    if text_lang is not None and str(text_lang).strip():
        tts["text_lang"] = str(text_lang).strip()
    cfg["tts"] = tts
    save_media_models(cfg, root=base)
    return get_tts_defaults(base)


def resolve_tts_translator_config(root: Path | None = None) -> dict[str, Any]:
    """运行时翻译配置：落盘优先，否则回退 AI .env / settings。"""
    base = repo_root(root)
    raw = _read_raw_media_models(base)
    if isinstance(raw.get("translator"), dict):
        return _normalize_translator_dict(raw.get("translator"))
    return _translator_from_settings()


def get_tts_translator(root: Path | None = None) -> dict[str, Any]:
    base = repo_root(root)
    raw = _read_raw_media_models(base)
    if isinstance(raw.get("translator"), dict):
        cfg = _normalize_translator_dict(raw.get("translator"))
        source = "disk"
    else:
        cfg = _translator_from_settings()
        source = "env"
    return _public_translator_view(cfg, source=source, writable=defaults_writable(base))


def set_tts_translator(
    *,
    enable: bool | None = None,
    provider: str | None = None,
    baidu_app_id: str | None = None,
    baidu_secret_key: str | None = None,
    youdao_app_key: str | None = None,
    youdao_app_secret: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    base = repo_root(root)
    if not defaults_writable(base):
        raise PermissionError("当前部署不可写入 TTS 翻译配置")
    current = resolve_tts_translator_config(base)
    if enable is not None:
        current["enable"] = bool(enable)
    if provider is not None:
        p = str(provider).strip().lower()
        if p not in {"baidu", "youdao"}:
            raise ValueError("provider 仅支持 baidu / youdao")
        current["provider"] = p
    if baidu_app_id is not None:
        current["baidu_app_id"] = str(baidu_app_id).strip()
    if youdao_app_key is not None:
        current["youdao_app_key"] = str(youdao_app_key).strip()

    def apply_secret(key: str, value: str | None) -> None:
        if value is None:
            return
        text = str(value).strip()
        if not text or text == _TRANSLATOR_MASK:
            return
        current[key] = text

    apply_secret("baidu_secret_key", baidu_secret_key)
    apply_secret("youdao_app_secret", youdao_app_secret)

    payload = load_media_models(base)
    payload["translator"] = current
    save_media_models(payload, root=base)
    return get_tts_translator(base)


def resolve_tts_request(
    *,
    text: str,
    media_type: str = "wav",
    root: Path | None = None,
) -> dict[str, Any]:
    """构造 GPT-SoVITS tts_handle 请求，读 media_models 默认音色。"""
    base = repo_root(root)
    cfg = load_media_models(base)["tts"]
    ref = str(cfg.get("ref_audio_path") or _DEFAULT_TTS["ref_audio_path"])
    abs_ref = base / ref
    text_lang = str(cfg.get("text_lang") or "zh")
    # 翻译开启时仍保留配置的 text_lang；仅在真正译出日文后由 tts_tasks 改成 ja
    return {
        "text": text,
        "text_lang": text_lang,
        "ref_audio_path": str(abs_ref) if abs_ref.exists() else ref,
        "prompt_text": str(cfg.get("prompt_text") or _DEFAULT_TTS["prompt_text"]),
        "prompt_lang": str(cfg.get("prompt_lang") or _DEFAULT_TTS["prompt_lang"]),
        "media_type": media_type,
        "streaming_mode": False,
        "return_fragment": False,
    }
