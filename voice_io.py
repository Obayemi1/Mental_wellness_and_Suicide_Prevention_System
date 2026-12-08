"""
Server-side voice (v0.1): speech-to-text and text-to-speech that run ON THIS SERVER, so voice works in
every browser and no audio or text goes to a third-party speech service.

  Transcriber : faster-whisper (pip install faster-whisper). Model: WHISPER_MODEL (default "base").
  Speaker     : Piper (pip install piper-tts) with voice files from PIPER_VOICES_DIR, e.g. downloaded with
                python -m piper.download_voices en_US-lessac-medium sw_CD-lanfrica-medium --download-dir DIR
                Languages without a voice file simply have no server voice (the browser's own voice is used).

Privacy rules: audio is held in memory or a temp file only for the duration of the call, then deleted.
Nothing here logs audio or text. Both classes load their models lazily and are safe to call from threads.
"""
from __future__ import annotations

import io
import logging
import os
import tempfile
import threading
import wave
from pathlib import Path
from typing import Optional

log = logging.getLogger("voice")

MAX_SPEAK_CHARS = 1200


class Transcriber:
    def __init__(self, model: str | None = None, max_concurrent: int = 2):
        self.model_name = model or os.environ.get("WHISPER_MODEL", "base")
        self._model = None
        self._load_lock = threading.Lock()
        self._slots = threading.Semaphore(max_concurrent)      # CPU-heavy: bound parallel work

    def load(self):
        with self._load_lock:
            if self._model is None:
                from faster_whisper import WhisperModel
                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        return self._model

    def transcribe(self, audio: bytes, lang: Optional[str]) -> str:
        model = self.load()
        fd, path = tempfile.mkstemp(suffix=".audio")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(audio)
            with self._slots:
                try:
                    segs, _ = model.transcribe(path, language=lang, beam_size=1, vad_filter=True,
                                               condition_on_previous_text=False)
                    return " ".join(s.text.strip() for s in segs).strip()
                except ValueError:                              # language Whisper does not know: auto-detect
                    segs, _ = model.transcribe(path, language=None, beam_size=1, vad_filter=True,
                                               condition_on_previous_text=False)
                    return " ".join(s.text.strip() for s in segs).strip()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass


class Speaker:
    """voices: {"en": "en_US-lessac-medium", "sw": "sw_CD-lanfrica-medium"} (file stems in `directory`)."""

    DEFAULT_VOICES = {"en": "en_US-lessac-medium", "sw": "sw_CD-lanfrica-medium"}

    def __init__(self, directory: str | Path | None = None, voices: dict[str, str] | None = None,
                 length_scale: float | None = None, sentence_silence: float | None = None):
        self.dir = Path(directory or os.environ.get("PIPER_VOICES_DIR", ""))
        # A calm pace suits a support companion: slightly slower than default, with short breaths between sentences.
        self.length_scale = length_scale or float(os.environ.get("PIPER_LENGTH_SCALE", "1.1"))
        self.sentence_silence = sentence_silence if sentence_silence is not None else float(
            os.environ.get("PIPER_SENTENCE_SILENCE", "0.35"))
        self.files = {lang: self.dir / f"{stem}.onnx"
                      for lang, stem in (voices or self.DEFAULT_VOICES).items()
                      if (self.dir / f"{stem}.onnx").exists()}
        self._loaded: dict[str, object] = {}
        self._lock = threading.Lock()

    @property
    def languages(self) -> list[str]:
        return sorted(self.files)

    def _voice(self, lang: str):
        with self._lock:
            if lang not in self._loaded:
                from piper_tts import PiperVoice
                self._loaded[lang] = PiperVoice.load(self.files[lang])
            return self._loaded[lang]

    def speak(self, text: str, lang: str) -> bytes:
        """WAV bytes. Raises KeyError if there is no voice for `lang`."""
        voice = self._voice(lang) if lang in self.files else (_ for _ in ()).throw(KeyError(lang))
        from piper_tts import SynthesisConfig
        cfg = SynthesisConfig(length_scale=self.length_scale, sentence_silence=self.sentence_silence)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            voice.synthesize_wav(text[:MAX_SPEAK_CHARS], w, syn_config=cfg)
        return buf.getvalue()
