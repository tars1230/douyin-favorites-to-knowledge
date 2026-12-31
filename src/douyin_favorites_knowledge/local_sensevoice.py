"""Local SenseVoice inference for authorized media. No cloud ASR fallback."""

from __future__ import annotations

import importlib.util
import re
import sys
from contextlib import redirect_stdout
from functools import lru_cache
from pathlib import Path
from typing import Any

from .local_whisper import check_media_environment, transcribe_media
from .media_kind import is_image_post, skipped_image


DEFAULT_MODEL = "iic/SenseVoiceSmall"
SOURCE = "local_sensevoice"


class SenseVoiceInferenceError(Exception):
    """An individual clip failed after the recognizer was loaded."""


def check_environment() -> dict[str, Any]:
    missing = check_media_environment()
    for name in ("funasr", "torch", "torchaudio"):
        if importlib.util.find_spec(name) is None:
            missing.append(f"{name} (install .[sensevoice])")
    return {"ready": not missing, **({"missing": missing} if missing else {})}


@lru_cache(maxsize=1)
def _load_model(name: str):
    try:
        from funasr import AutoModel

        return AutoModel(
            model=name,
            vad_model="fsmn-vad",
            vad_kwargs={"max_single_segment_time": 30000},
            device="cpu",
            disable_update=True,
            disable_pbar=True,
            trust_remote_code=False,
        )
    except Exception as exc:
        raise RuntimeError(
            "Cannot load local SenseVoice. Check the sensevoice extra and the SenseVoiceSmall and FSMN-VAD models."
        ) from exc


def _decode(audio: Path, name: str) -> str:
    # Keep library startup banners out of the CLI's JSON output.
    with redirect_stdout(sys.stderr):
        model = _load_model(name)
        try:
            rows = model.generate(input=str(audio), cache={}, language="auto", use_itn=True, batch_size_s=30)
        except RuntimeError as exc:
            # Model setup failures abort the batch. Keep a bad clip retryable.
            raise SenseVoiceInferenceError from exc
    # Preserve punctuation but omit language, emotion and non-speech annotations.
    texts = [re.sub(r"<\|[^|>]*\|>", "", row.get("text") or "").strip() for row in rows or []]
    return "\n".join(text for text in texts if text)


def transcribe(item: dict[str, Any], context: dict[str, Any]) -> dict[str, str]:
    if is_image_post(item):
        return skipped_image(SOURCE)
    readiness = check_environment()
    if not readiness["ready"]:
        raise ValueError(f"local SenseVoice transcription is not ready: {', '.join(readiness['missing'])}")
    name = str(context.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return transcribe_media(item, context, SOURCE, "16000", lambda path: _decode(path, name))
