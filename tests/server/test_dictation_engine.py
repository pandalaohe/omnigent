"""Unit tests for the dictation engine layer (no route, no WebSocket).

Everything here runs without the ``dictation`` extra except the last
test, which exercises the real sherpa-onnx engine end-to-end and skips
itself unless the extra and a model are installed (developer machines).
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.server import dictation


@pytest.fixture(autouse=True)
def _clean_engine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate each test from ambient dictation env configuration."""
    monkeypatch.delenv(dictation.ENGINE_ENV, raising=False)
    monkeypatch.delenv(dictation.MODEL_DIR_ENV, raising=False)
    monkeypatch.delenv(dictation.PUNCT_DIR_ENV, raising=False)
    monkeypatch.delenv(dictation.FINAL_PUNCT_MODEL_ENV, raising=False)
    monkeypatch.delenv(dictation.MAX_STREAMS_ENV, raising=False)
    monkeypatch.setattr(dictation, "_punctuation_restorer", None)


def _touch_asr_files(model_dir: Path) -> None:
    for name in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"):
        (model_dir / name).touch()


def test_availability_fake_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake engine is always available, extra or not."""
    monkeypatch.setenv(dictation.ENGINE_ENV, dictation.ENGINE_FAKE)
    assert dictation.engine_availability() == (True, None)


def test_availability_extra_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the sherpa-onnx package the probe says extra_not_installed."""
    monkeypatch.setattr(dictation.importlib.util, "find_spec", lambda name: None)
    assert dictation.engine_availability() == (
        False,
        dictation.REASON_EXTRA_NOT_INSTALLED,
    )


def test_availability_models_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """With the package but an empty model dir the probe says models_missing."""
    monkeypatch.setattr(dictation.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))
    assert dictation.engine_availability() == (
        False,
        dictation.REASON_MODELS_MISSING,
    )


def test_availability_with_models(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A populated model dir plus the package reports available."""
    monkeypatch.setattr(dictation.importlib.util, "find_spec", lambda name: object())
    _touch_asr_files(tmp_path)
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))
    assert dictation.engine_availability() == (True, None)


def test_punctuation_availability_requires_extra_and_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The final-text capability is independent from the ASR model set."""
    model = tmp_path / "model.int8.onnx"
    monkeypatch.setenv(dictation.FINAL_PUNCT_MODEL_ENV, str(model))
    monkeypatch.setattr(dictation.importlib.util, "find_spec", lambda name: None)
    assert dictation.punctuation_availability() == (
        False,
        dictation.REASON_EXTRA_NOT_INSTALLED,
    )

    monkeypatch.setattr(dictation.importlib.util, "find_spec", lambda name: object())
    assert dictation.punctuation_availability() == (
        False,
        dictation.REASON_PUNCTUATION_MODEL_MISSING,
    )
    model.touch()
    assert dictation.punctuation_availability() == (True, None)


def test_sherpa_punctuation_restorer_uses_offline_ct_transformer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Completed Chinese text is passed through the offline punctuation model."""
    model = tmp_path / "model.int8.onnx"
    model.touch()
    observed: dict[str, object] = {}

    class OfflinePunctuationModelConfig:
        def __init__(self, **kwargs: object) -> None:
            observed["model_config"] = kwargs

    class OfflinePunctuationConfig:
        def __init__(self, **kwargs: object) -> None:
            observed["config"] = kwargs

    class OfflinePunctuation:
        def __init__(self, config: object) -> None:
            observed["punctuation_config"] = config

        def add_punctuation(self, text: str) -> str:
            observed["text"] = text
            return "你好，世界。"

    monkeypatch.setitem(
        sys.modules,
        "sherpa_onnx",
        SimpleNamespace(
            OfflinePunctuationModelConfig=OfflinePunctuationModelConfig,
            OfflinePunctuationConfig=OfflinePunctuationConfig,
            OfflinePunctuation=OfflinePunctuation,
        ),
    )

    restorer = dictation.SherpaPunctuationRestorer(model)
    assert restorer.restore("  你好世界  ") == "你好，世界。"
    assert observed["text"] == "你好世界"
    assert observed["model_config"] == {
        "ct_transformer": str(model),
        "num_threads": 1,
        "provider": "cpu",
    }


def test_final_punctuation_does_not_rewrite_live_partials() -> None:
    """The sentence model runs after finalization, not on every partial update."""

    class Restorer:
        def restore(self, text: str) -> str:
            return f"{text}。"

    engine = object.__new__(dictation.SherpaDictationEngine)
    engine._punct = None
    engine._final_punctuation = Restorer()

    assert engine._beautify("你好") == "你好"
    assert engine._beautify_final("你好") == "你好。"


def test_final_punctuation_failure_does_not_log_transcript(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A model failure falls back without copying dictated text into logs."""
    private_text = "do not record this transcript"

    class FailingRestorer:
        def restore(self, text: str) -> str:
            raise RuntimeError(f"failed while processing {text}")

    engine = object.__new__(dictation.SherpaDictationEngine)
    engine._punct = None
    engine._final_punctuation = FailingRestorer()

    with caplog.at_level("WARNING"):
        assert engine._beautify_final(private_text) == private_text
    assert private_text not in caplog.text


def test_pick_model_file_prefers_int8(tmp_path: Path) -> None:
    """int8 quantizations win over float exports of the same stem."""
    (tmp_path / "encoder.onnx").touch()
    (tmp_path / "encoder.int8.onnx").touch()
    picked = dictation._pick_model_file(tmp_path, "encoder")
    assert picked is not None and picked.name == "encoder.int8.onnx"


def test_max_streams_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bad or non-positive values fall back to the default."""
    assert dictation.max_streams() == dictation.DEFAULT_MAX_STREAMS
    monkeypatch.setenv(dictation.MAX_STREAMS_ENV, "5")
    assert dictation.max_streams() == 5
    monkeypatch.setenv(dictation.MAX_STREAMS_ENV, "0")
    assert dictation.max_streams() == dictation.DEFAULT_MAX_STREAMS
    monkeypatch.setenv(dictation.MAX_STREAMS_ENV, "lots")
    assert dictation.max_streams() == dictation.DEFAULT_MAX_STREAMS


def test_num_threads_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thread count env var accepts positive integers and falls back to default."""
    monkeypatch.delenv(dictation.NUM_THREADS_ENV, raising=False)
    assert dictation.num_threads() == dictation.DEFAULT_NUM_THREADS
    monkeypatch.setenv(dictation.NUM_THREADS_ENV, "2")
    assert dictation.num_threads() == 2
    monkeypatch.setenv(dictation.NUM_THREADS_ENV, "0")
    assert dictation.num_threads() == dictation.DEFAULT_NUM_THREADS
    monkeypatch.setenv(dictation.NUM_THREADS_ENV, "bad")
    assert dictation.num_threads() == dictation.DEFAULT_NUM_THREADS


def test_asr_has_punctuation_detects_sentencepiece_and_plain_tokens(tmp_path: Path) -> None:
    """Detects native punctuation vocabularies (e.g. bilingual punct transducers)."""
    punct_tokens = tmp_path / "tokens_punct.txt"
    punct_tokens.write_text("<blk> 0\n\u2581， 8\n\u2581。 9\n", encoding="utf-8")
    assert dictation._asr_has_punctuation(punct_tokens) is True

    plain_tokens = tmp_path / "tokens_plain.txt"
    plain_tokens.write_text("<blk> 0\n你 1\n好 2\n", encoding="utf-8")
    assert dictation._asr_has_punctuation(plain_tokens) is False
    assert dictation._asr_has_punctuation(tmp_path / "missing.txt") is False


def test_native_punctuation_skips_final_restorer_and_normalizes_cjk_spacing() -> None:
    """Native-punct ASR output is not double-punctuated by CT-Transformer."""
    calls: list[str] = []

    class SpyRestorer:
        def restore(self, text: str) -> str:
            calls.append(text)
            return f"SHOULD_NOT_RUN:{text}"

    engine = object.__new__(dictation.SherpaDictationEngine)
    engine._punct = None
    engine._native_punctuation = True
    engine._final_punctuation = SpyRestorer()

    raw = "今天天气不错， 我们检查一下 websocket 接口， 看看延迟"
    expected = "今天天气不错，我们检查一下 websocket 接口，看看延迟"
    assert engine._beautify(raw) == expected
    assert engine._beautify_final(raw) == expected
    assert calls == []
    assert engine._beautify("昨天是 Monday， today is 礼拜二") == "昨天是 Monday， today is 礼拜二"


def test_build_sherpa_engine_skips_final_restorer_when_asr_has_native_punctuation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cold start must not load CT-Transformer weights when ASR punctuates natively."""
    asr_dir = tmp_path / "asr"
    asr_dir.mkdir()
    for name in ("encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx"):
        (asr_dir / name).write_bytes(b"stub")
    tokens = asr_dir / "tokens.txt"
    tokens.write_text("<blk> 0\n\u2581， 1\n", encoding="utf-8")

    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(asr_dir))
    restorer_calls = 0

    def fake_optional_restorer() -> object:
        nonlocal restorer_calls
        restorer_calls += 1
        return object()

    captured: list[tuple[Path, Path, object]] = []

    class StubSherpaEngine:
        def __init__(self, asr: Path, punct: Path, restorer: object = None) -> None:
            captured.append((asr, punct, restorer))

    monkeypatch.setattr(dictation, "_optional_punctuation_restorer", fake_optional_restorer)
    monkeypatch.setattr(dictation, "SherpaDictationEngine", StubSherpaEngine)

    dictation._build_sherpa_engine()
    assert restorer_calls == 0
    assert captured[-1][2] is None

    # Non-punctuated ASR vocabulary still loads the optional final restorer.
    tokens.write_text("<blk> 0\n你 1\n好 2\n", encoding="utf-8")
    dictation._build_sherpa_engine()
    assert restorer_calls == 1
    assert captured[-1][2] is not None


def test_get_engine_is_a_singleton_and_failure_caches_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One engine per process; a failed load leaves the slot empty for retry."""
    monkeypatch.setattr(dictation, "_engine", None)
    # Unavailable (empty model dir) → raises and caches nothing.
    monkeypatch.setattr(dictation.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setenv(dictation.MODEL_DIR_ENV, str(tmp_path))
    with pytest.raises(RuntimeError):
        dictation.get_engine()
    assert dictation._engine is None
    # Becomes available (fake engine) → loads once, then reuses.
    monkeypatch.setenv(dictation.ENGINE_ENV, dictation.ENGINE_FAKE)
    first = dictation.get_engine()
    assert isinstance(first, dictation.FakeDictationEngine)
    assert dictation.get_engine() is first


def test_get_engine_rejects_unknown_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unregistered engine name is unavailable and raises on load."""
    monkeypatch.setattr(dictation, "_engine", None)
    monkeypatch.setenv(dictation.ENGINE_ENV, "does-not-exist")
    assert dictation.engine_availability() == (False, dictation.REASON_UNKNOWN_ENGINE)
    with pytest.raises(RuntimeError):
        dictation.get_engine()


def test_register_engine_is_selectable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registered engine is selected by name with no core edits.

    Mirrors what adding Whisper looks like: one register_engine call, then
    OMNIGENT_DICTATION_ENGINE picks it up.
    """
    monkeypatch.setattr(dictation, "_engine", None)
    monkeypatch.setitem(
        dictation._ENGINE_REGISTRY,
        "probe-engine",
        dictation._EngineEntry(
            factory=dictation.FakeDictationEngine,
            available=lambda: (True, None),
        ),
    )
    monkeypatch.setenv(dictation.ENGINE_ENV, "probe-engine")
    assert dictation.engine_availability() == (True, None)
    assert isinstance(dictation.get_engine(), dictation.FakeDictationEngine)


def test_fake_stream_reveals_script_by_bytes() -> None:
    """One script word per 100 ms of audio; sentence finalizes when done."""
    word = b"\x00" * (dictation.SAMPLE_RATE * 2 // 10)
    words = dictation.FAKE_SCRIPT.split()
    stream = dictation.FakeDictationEngine().create_stream()

    update = stream.feed_pcm16(word * 2)
    assert update.partial == " ".join(words[:2])
    assert update.finalized is None

    update = stream.feed_pcm16(word * (len(words) - 2))
    assert update.partial == ""
    assert update.finalized == dictation.FAKE_SCRIPT

    # After the script completes, the stream stays quiet.
    assert stream.feed_pcm16(word).partial == ""
    assert stream.finish() == ""


def test_fake_stream_finish_returns_tail() -> None:
    """finish() mid-script returns the revealed words."""
    word = b"\x00" * (dictation.SAMPLE_RATE * 2 // 10)
    words = dictation.FAKE_SCRIPT.split()
    stream = dictation.FakeDictationEngine().create_stream()
    stream.feed_pcm16(word * 3)
    assert stream.finish() == " ".join(words[:3])


def test_hotwords_from_word_list_builds_deduplicated_lines() -> None:
    raw = (
        "ExampleApp may be heard as example app, example app\n\n# comment\n"
        "语音识别\n语音识别\nAnotherTerm\n"
    )
    assert dictation.hotwords_from_word_list(raw) == ("ExampleApp\n语音识别\nAnotherTerm\n")
    assert dictation.hotwords_from_word_list("  \n") == ""


def _make_fake_sherpa_engine(
    asr_dir: Path, tokens: Path, recognizer: object
) -> dictation.SherpaDictationEngine:
    engine = object.__new__(dictation.SherpaDictationEngine)
    engine._lock = threading.Lock()
    engine._recognizer = recognizer
    engine._asr_dir = asr_dir
    engine._asr_files = {
        "tokens": tokens,
        "encoder": tokens,
        "decoder": tokens,
        "joiner": tokens,
    }
    engine._bpe_vocab = None
    engine._modeling_unit = "cjkchar"
    engine._hotword_recognizers = {}
    engine._hotword_order = []
    engine._hotword_files = {}
    engine._failed_hotwords = {}
    engine._hotword_build_lock = threading.Lock()
    engine._hotwords_dir = None
    engine._native_punctuation = False
    engine._punct = None
    engine._final_punctuation = None
    return engine


def test_sherpa_hotwords_use_modified_beam_search_and_hotwords_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tokens = tmp_path / "tokens.txt"
    tokens.touch()
    bpe_vocab = tmp_path / "bpe.vocab"
    bpe_vocab.touch()
    observed: list[dict[str, object]] = []

    class FakeRecognizer:
        @classmethod
        def from_transducer(
            cls,
            tokens: str,
            encoder: str,
            decoder: str,
            joiner: str,
            num_threads: int = 2,
            sample_rate: float = 16000,
            feature_dim: int = 80,
            low_freq: float = 20.0,
            high_freq: float = -400.0,
            dither: float = 0.0,
            normalize_samples: bool = True,
            snip_edges: bool = False,
            enable_endpoint_detection: bool = False,
            rule1_min_trailing_silence: float = 2.4,
            rule2_min_trailing_silence: float = 1.2,
            rule3_min_utterance_length: float = 20.0,
            decoding_method: str = "greedy_search",
            max_active_paths: int = 4,
            hotwords_score: float = 1.5,
            blank_penalty: float = 0.0,
            hotwords_file: str = "",
            model_type: str = "",
            modeling_unit: str = "cjkchar",
            bpe_vocab: str = "",
            lm: str = "",
            lm_scale: float = 0.1,
            lm_shallow_fusion: bool = True,
            temperature_scale: float = 2.0,
            reset_encoder: bool = False,
            debug: bool = False,
            rule_fsts: str = "",
            rule_fars: str = "",
            provider: str = "cpu",
            device: int = 0,
            cudnn_conv_algo_search: int = 1,
            trt_max_workspace_size: int = 2147483647,
            trt_max_partition_iterations: int = 10,
            trt_min_subgraph_size: int = 5,
            trt_fp16_enable: bool = True,
            trt_detailed_build_log: bool = False,
            trt_engine_cache_enable: bool = True,
            trt_timing_cache_enable: bool = True,
            trt_engine_cache_path: str = "",
            trt_timing_cache_path: str = "",
            trt_dump_subgraphs: bool = False,
            hr_dict_dir: str = "",
            hr_rule_fsts: str = "",
            hr_lexicon: str = "",
            lodr_fst: str = "",
            lodr_scale: float = 0.0,
        ) -> FakeRecognizer:
            if hotwords_file and decoding_method != "modified_beam_search":
                raise ValueError("hotwords_file requires modified_beam_search")
            if modeling_unit not in {"cjkchar", "bpe", "cjkchar+bpe"}:
                raise ValueError(f"unexpected modeling_unit: {modeling_unit}")
            if modeling_unit in {"bpe", "cjkchar+bpe"} and not bpe_vocab:
                raise ValueError("bpe_vocab required for bpe modeling_unit")
            observed.append(
                {
                    "tokens": tokens,
                    "encoder": encoder,
                    "decoder": decoder,
                    "joiner": joiner,
                    "num_threads": num_threads,
                    "sample_rate": sample_rate,
                    "feature_dim": feature_dim,
                    "enable_endpoint_detection": enable_endpoint_detection,
                    "rule1_min_trailing_silence": rule1_min_trailing_silence,
                    "rule2_min_trailing_silence": rule2_min_trailing_silence,
                    "rule3_min_utterance_length": rule3_min_utterance_length,
                    "decoding_method": decoding_method,
                    "max_active_paths": max_active_paths,
                    "hotwords_file": hotwords_file,
                    "hotwords_score": hotwords_score,
                    "modeling_unit": modeling_unit,
                    "bpe_vocab": bpe_vocab,
                    "provider": provider,
                }
            )
            return cls()

        def create_stream(self) -> object:
            return object()

    with pytest.raises(TypeError):
        FakeRecognizer.from_transducer(
            tokens=str(tokens),
            encoder=str(tokens),
            decoder=str(tokens),
            joiner=str(tokens),
            unknown_kwarg=True,  # type: ignore[call-arg]
        )

    engine = _make_fake_sherpa_engine(tmp_path, tokens, FakeRecognizer())
    real_sig: inspect.Signature | None = None
    if importlib.util.find_spec("sherpa_onnx") is not None:
        import sherpa_onnx  # type: ignore[import-not-found]

        real_sig = inspect.signature(sherpa_onnx.OnlineRecognizer.from_transducer)

    monkeypatch.setitem(
        sys.modules, "sherpa_onnx", SimpleNamespace(OnlineRecognizer=FakeRecognizer)
    )

    engine.create_stream(hotwords="语音识别\nExampleApp")
    engine.create_stream(hotwords="语音识别\nExampleApp")

    assert len(observed) == 1
    kwargs = observed[0]
    if real_sig is not None:
        real_sig.bind(**kwargs)
        with pytest.raises(TypeError):
            real_sig.bind(**{**kwargs, "unknown_kwarg": True})
    assert kwargs["decoding_method"] == "modified_beam_search"
    assert kwargs["hotwords_score"] == dictation._HOTWORDS_SCORE
    assert kwargs["modeling_unit"] == "cjkchar"
    assert kwargs["bpe_vocab"] == ""
    hotwords_file = Path(str(kwargs["hotwords_file"]))
    assert hotwords_file.read_text(encoding="utf-8") == "语音识别\nExampleApp"

    engine.create_stream(hotwords="第三词组")
    engine.create_stream(hotwords="第四词组")
    assert not hotwords_file.exists()

    engine._bpe_vocab = bpe_vocab
    engine._modeling_unit = "cjkchar+bpe"
    engine.create_stream(hotwords="ExampleApp")
    assert observed[-1]["modeling_unit"] == "cjkchar+bpe"
    assert observed[-1]["bpe_vocab"] == str(bpe_vocab)


def test_sherpa_hotwords_negative_cache_skips_rebuild_until_list_or_model_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tokens = tmp_path / "tokens.txt"
    tokens.touch()
    bpe_vocab = tmp_path / "bpe.vocab"
    bpe_vocab.touch()
    build_calls: list[tuple[str, str]] = []
    base_stream = object()
    hotword_stream = object()

    class BaseRecognizer:
        def create_stream(self) -> object:
            return base_stream

    class FlakyHotwordsRecognizer:
        @classmethod
        def from_transducer(cls, **kwargs: object) -> FlakyHotwordsRecognizer:
            hw_path = Path(str(kwargs["hotwords_file"]))
            hw_text = hw_path.read_text(encoding="utf-8")
            modeling_unit = str(kwargs["modeling_unit"])
            build_calls.append((modeling_unit, hw_text))
            if ":bad" in hw_text and modeling_unit == "cjkchar":
                raise RuntimeError("invalid hotword prefix")
            return cls()

        def create_stream(self) -> object:
            return hotword_stream

    engine = _make_fake_sherpa_engine(tmp_path, tokens, BaseRecognizer())
    monkeypatch.setitem(
        sys.modules, "sherpa_onnx", SimpleNamespace(OnlineRecognizer=FlakyHotwordsRecognizer)
    )

    with pytest.raises(RuntimeError, match="invalid hotword prefix"):
        engine.create_stream(hotwords=":bad")
    assert len(build_calls) == 1
    assert engine._hotword_files == {}
    assert engine._hotwords_dir is not None
    assert list(engine._hotwords_dir.iterdir()) == []

    # Same (model, hotwords) hits the negative cache: no rebuild and plain stream fallback.
    fallback = engine.create_stream(hotwords=":bad")
    assert fallback._stream is base_stream
    assert len(build_calls) == 1

    # Changing the word list retries and builds the hotwords recognizer.
    good = engine.create_stream(hotwords="GoodTerm")
    assert good._stream is hotword_stream
    assert len(build_calls) == 2

    # Switching back to the previously failed list still skips rebuilding.
    fallback_again = engine.create_stream(hotwords=":bad")
    assert fallback_again._stream is base_stream
    assert len(build_calls) == 2

    # Changing the model config clears the match and retries the failed hotwords.
    engine._bpe_vocab = bpe_vocab
    engine._modeling_unit = "cjkchar+bpe"
    retried = engine.create_stream(hotwords=":bad")
    assert retried._stream is hotword_stream
    assert len(build_calls) == 3


def test_sherpa_engine_transcribes_test_wav() -> None:
    """Real-model smoke test; skips unless the extra + models are installed.

    Hermetic on CI (always skipped there); on a developer machine with
    models fetched via ``scripts/fetch-dictation-models.sh`` it exercises
    the true engine: PCM in → partial/finalized text out.
    """
    pytest.importorskip("sherpa_onnx")
    asr_dir = dictation._asr_dir()
    if dictation._asr_files(asr_dir) is None:
        pytest.skip(f"no dictation ASR model in {asr_dir}")
    wavs = sorted(asr_dir.glob("test_wavs/*.wav"))
    if not wavs:
        pytest.skip("model dir has no test_wavs to decode")

    import wave

    engine = dictation.SherpaDictationEngine(asr_dir, dictation._punct_dir())
    stream = engine.create_stream()
    with wave.open(str(wavs[0])) as wav:
        assert wav.getframerate() == dictation.SAMPLE_RATE
        pcm = wav.readframes(wav.getnframes())

    texts: list[str] = []
    chunk = dictation.SAMPLE_RATE * 2 // 10  # 100 ms
    for i in range(0, len(pcm), chunk):
        update = stream.feed_pcm16(pcm[i : i + chunk])
        if update.finalized:
            texts.append(update.finalized)
    tail = stream.finish()
    if tail:
        texts.append(tail)
    transcript = " ".join(texts)
    assert len(transcript.split()) >= 3, transcript
