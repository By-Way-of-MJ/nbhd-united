"""Pinned LiquidAI PII detector running as a lazy CPU/FP32 singleton."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LIQUID_MODEL_REPO = "LiquidAI/LFM2.5-Encoder-350M-PII-Detector"
LIQUID_MODEL_REVISION = "b8c9cf3d2d6ae52501b35a27ba46f271449c9ce2"

_MODEL_ROOT = os.environ.get(
    "PII_MODEL_PATH",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "pii-model"),
)
_MODEL_PATH = os.path.join(_MODEL_ROOT, "liquid")

_pipeline: object | None = None
_pipeline_load_error: Exception | None = None


MODEL_TOKEN_LIMIT = 2048
WINDOW_OVERLAP_TOKENS = 256
WINDOW_DURATION_FACTOR = 1.25
REPLY_MARGIN_S = 0.25
# Reading several texts together shifts the model's raw numbers by about 0.0001
# (float rounding). A text is only answered from a batch when its closest call
# between two labels is far wider than that, so batching cannot flip a label.
MIN_BATCH_LABEL_MARGIN = 0.01


class _PreparedTokenizer:
    """Serve the pinned decoder an already-tokenized original-string window."""

    def __init__(self, text, encoding):
        self.text = text
        self.encoding = encoding

    def __call__(self, text, **kwargs):
        # This contract is pinned with the decoder revision. Never silently
        # ignore a changed tokenizer request after a future model upgrade.
        if text != self.text or kwargs != {
            "return_offsets_mapping": True,
            "return_tensors": "pt",
            "truncation": True,
            "max_length": MODEL_TOKEN_LIMIT,
        }:
            raise ValueError("Unexpected pinned Liquid tokenizer request")
        import torch

        return {key: torch.tensor([value]) for key, value in self.encoding.items()}


class _PrecomputedModel:
    """Give the pinned decoder logits that a batch run already produced."""

    def __init__(self, model, logits):
        self.config = model.config
        self.device = getattr(model, "device", None)
        self._logits = logits

    def __call__(self, input_ids=None, **_kwargs):
        from types import SimpleNamespace

        if tuple(input_ids.shape) != (1, self._logits.shape[0]):
            raise ValueError("Unexpected pinned Liquid model request")
        return SimpleNamespace(logits=self._logits[None])


def _token_windows(text, encoded, *, overlap=WINDOW_OVERLAP_TOKENS):
    """Reuse real token IDs and offsets; never decode or re-tokenize a slice."""
    mask = encoded["special_tokens_mask"]
    offsets = encoded["offset_mapping"]
    content = [i for i, special in enumerate(mask) if not special]
    prefix = [i for i, special in enumerate(mask) if special and i < content[0]]
    suffix = [i for i, special in enumerate(mask) if special and i > content[-1]]
    if len(prefix) + len(suffix) != sum(mask):
        raise ValueError("Unexpected Liquid special-token layout")
    capacity = MODEL_TOKEN_LIMIT - len(prefix) - len(suffix)
    if not 0 <= overlap < capacity:
        raise ValueError("Invalid Liquid token overlap")
    begin = 0
    while begin < len(content):
        end = min(begin + capacity, len(content))
        # Byte-level tokens can share a Unicode character. Keep all pieces of
        # that character in one window, including at the overlapping start.
        while end < len(content) and offsets[content[end]][0] < offsets[content[end - 1]][1]:
            end -= 1
        if end <= begin:
            raise ValueError("Liquid character exceeds token window")
        start_char = 0 if begin == 0 else offsets[content[begin]][0]
        end_char = len(text) if end == len(content) else offsets[content[end - 1]][1]
        indices = prefix + content[begin:end] + suffix
        window = {key: [value[i] for i in indices] for key, value in encoded.items() if key != "special_tokens_mask"}
        window["offset_mapping"] = [
            (0, 0) if mask[i] else (offsets[i][0] - start_char, offsets[i][1] - start_char) for i in indices
        ]
        yield start_char, text[start_char:end_char], window
        if end == len(content):
            break
        next_begin = max(begin + 1, end - overlap)
        while next_begin > begin and offsets[content[next_begin]][0] < offsets[content[next_begin - 1]][1]:
            next_begin -= 1
        if next_begin <= begin:
            next_begin = end
        begin = next_begin


def _check_window_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        from apps.pii.shared_client import SharedPiiError

        raise SharedPiiError("Liquid window deadline exceeded", outcome="timeout")


class _LongRead:
    """One over-length text, read a window per :meth:`step`.

    The caller decides when to take the next step, so other work can run between
    windows. The answer is the same however the steps are spread out.
    """

    def __init__(self, pipeline: _LiquidPiiPipeline, text: str, encoded: dict[str, Any], *, expect_s: float = 0.0):
        # Origin truncates the neural encoding, NOT the text passed to hybrid
        # rules. Preserve its exact first 2048 IDs (including a partial Unicode
        # character), and run full-text hybrid rules in this same inference.
        # The pinned tokenizer adds only a leading BOS, no trailing special.
        if encoded["special_tokens_mask"] != [1] + [0] * (len(encoded["input_ids"]) - 1):
            raise ValueError("Unexpected pinned Liquid special-token layout")
        self._pipeline = pipeline
        self._text = text
        self._first = {k: v[:MODEL_TOKEN_LIMIT] for k, v in encoded.items() if k != "special_tokens_mask"}
        self._windows = list(_token_windows(text, encoded))
        self._baseline: list[dict[str, Any]] = []
        self._spans: list[dict[str, Any]] = []
        self._slowest_s = expect_s
        self.completed = 0
        self.total = len(self._windows)

    @property
    def done(self) -> bool:
        return self.completed >= self.total

    def has_time(self, deadline: float | None) -> bool:
        """Whether another window fits before ``deadline``.

        Budgets for the slowest window so far, plus merge/serialization headroom.
        Equality is sufficient for admission.
        """
        return deadline is None or deadline - time.monotonic() >= (
            WINDOW_DURATION_FACTOR * self._slowest_s + REPLY_MARGIN_S
        )

    def step(self, remembered: Callable[[str, str, Callable[[], list[dict[str, Any]]]], Any] | None = None) -> None:
        """Read the next window. ``remembered(kind, key, read)`` may supply an earlier answer."""
        if self.completed == 0:
            kind, start, part, encoded = "first", 0, self._text, self._first
            key = part
        else:
            start, part, encoded = self._windows[self.completed]
            # The answer depends only on this window's own text and token ids, so
            # a note that grew at the end re-reads only the windows that changed.
            kind, key = "part", f"{part}\0{encoded['input_ids']}"
        started = time.monotonic()

        def read() -> list[dict[str, Any]]:
            return self._pipeline._predict(part, encoded)

        spans = read() if remembered is None else remembered(kind, key, read)
        self._slowest_s = max(self._slowest_s, time.monotonic() - started)
        for span in spans:
            if self.completed == 0:
                self._baseline.append({**span, "word": part[span["start"] : span["end"]]})
                continue
            if not 0 <= span["start"] < span["end"] <= len(part):
                raise ValueError("Invalid Liquid window span")
            self._spans.append(
                {
                    **span,
                    "word": part[span["start"] : span["end"]],
                    "start": start + span["start"],
                    "end": start + span["end"],
                    "_window": start,
                    "_context": min(span["start"], len(part) - span["end"]),
                }
            )
        self.completed += 1

    def result(self) -> list[dict[str, Any]]:
        """Spans from the windows read so far; complete only once :attr:`done`."""
        from apps.pii.span_merge import _preserve_baseline

        return _preserve_baseline(self._baseline, self._spans, self._text)


class _LiquidPiiPipeline:
    """Adapt Liquid's hybrid decoder to the existing HF-pipeline span shape."""

    def __init__(self, tokenizer: object, model: object, decoder: object):
        self._tokenizer = tokenizer
        self._model = model
        self._decoder = decoder

    def __call__(
        self,
        text: str,
        *,
        deadline: float | None = None,
        on_window_deadline: Callable[[int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        encoded = self._tokenizer(
            text,
            return_offsets_mapping=True,
            return_special_tokens_mask=True,
            truncation=False,
        )
        if len(encoded["input_ids"]) <= MODEL_TOKEN_LIMIT:
            # Exactly the original model IDs, masks, offsets and full-context
            # hybrid decoder, with no span assembly on fitting input.
            return self._predict(text, {k: v for k, v in encoded.items() if k != "special_tokens_mask"})
        read = _LongRead(self, text, encoded)
        _check_window_deadline(deadline)
        read.step()
        while not read.done and read.has_time(deadline):
            read.step()
        # Once origin's result exists, budget exhaustion must never discard it.
        # Only completed windows contribute; no new inference starts on expiry.
        result = read.result()
        if not read.done or (deadline is not None and time.monotonic() >= deadline):
            if on_window_deadline is not None:
                on_window_deadline(read.completed, read.total)
        return result

    def long_read(self, text: str, *, expect_s: float = 0.0) -> _LongRead | None:
        """Open ``text`` for reading one window at a time; ``None`` if it fits in one.

        ``expect_s`` is how long a window is known to take, for a read whose first
        windows are remembered and so say nothing about speed.
        """
        encoded = self._tokenizer(text, return_offsets_mapping=True, return_special_tokens_mask=True, truncation=False)
        if len(encoded["input_ids"]) <= MODEL_TOKEN_LIMIT:
            return None
        return _LongRead(self, text, encoded, expect_s=expect_s)

    def predict_batch(self, texts: list[str]) -> list[list[dict[str, Any]] | None]:
        """Answer several short texts from one model run.

        A run costs nearly the same for one short text as for many, because most
        of it is reading the weights. Each text is then decoded on its own, by the
        same rules as a single check. ``None`` means "check this one by itself":
        the text is too long, or two labels were too close to call.
        """
        answers: list[list[dict[str, Any]] | None] = [None] * len(texts)
        encodings = []
        for index, text in enumerate(texts):
            encoded = self._tokenizer(
                text, return_offsets_mapping=True, return_special_tokens_mask=True, truncation=False
            )
            if len(encoded["input_ids"]) <= MODEL_TOKEN_LIMIT:
                encodings.append((index, {k: v for k, v in encoded.items() if k != "special_tokens_mask"}))
        for (index, encoded), logits in zip(encodings, self._batch_logits([e for _, e in encodings]), strict=True):
            best_two = logits.topk(2, dim=-1).values
            if float((best_two[:, 0] - best_two[:, 1]).min()) >= MIN_BATCH_LABEL_MARGIN:
                answers[index] = self._predict(texts[index], encoded, model=_PrecomputedModel(self._model, logits))
        return answers

    def _batch_logits(self, encodings):
        import torch

        if not encodings:
            return []
        lengths = [len(encoded["input_ids"]) for encoded in encodings]
        width = max(lengths)
        # Padding is masked out by the model, except that transformers skips part
        # of that masking for a batch of one. A lone text is its own widest, so it
        # never gets padding here.
        ids = torch.tensor([e["input_ids"] + [0] * (width - n) for e, n in zip(encodings, lengths, strict=True)])
        mask = torch.tensor([[1] * n + [0] * (width - n) for n in lengths])
        with torch.no_grad():
            logits = self._model(input_ids=ids, attention_mask=mask).logits
        return [logits[row, :length] for row, length in enumerate(lengths)]

    def _predict(self, text, encoded, *, model=None):
        spans = self._decoder.predict(text, _PreparedTokenizer(text, encoded), model or self._model, hybrid=True)
        return [
            {
                "entity_group": str(span["type"]),
                "word": text[int(span["start"]) : int(span["end"])],
                # The pinned hybrid decoder exposes accepted spans, no scores.
                "score": 1.0,
                "start": int(span["start"]),
                "end": int(span["end"]),
            }
            for span in spans
        ]


def _load_decoder(model_source: str):
    if os.path.isdir(model_source):
        helper_path = Path(model_source) / "pii_hybrid_decode.py"
        context_path = Path(model_source) / "context_cued.py"
        if not helper_path.is_file() or not context_path.is_file():
            raise FileNotFoundError("Liquid model artifact is missing pii_hybrid_decode.py or context_cued.py")
    else:
        from huggingface_hub import hf_hub_download

        helper_path = Path(
            hf_hub_download(
                LIQUID_MODEL_REPO,
                "pii_hybrid_decode.py",
                revision=LIQUID_MODEL_REVISION,
            )
        )
        context_path = Path(
            hf_hub_download(
                LIQUID_MODEL_REPO,
                "context_cued.py",
                revision=LIQUID_MODEL_REVISION,
            )
        )

    helper_dir = str(helper_path.parent)
    if helper_dir not in sys.path:
        sys.path.insert(0, helper_dir)

    context_spec = importlib.util.spec_from_file_location("context_cued", context_path)
    if context_spec is None or context_spec.loader is None:
        raise RuntimeError(f"Could not load Liquid context helper from {context_path}")
    context_module = importlib.util.module_from_spec(context_spec)
    # pii_hybrid_decode.py imports this exact top-level name. Install the module
    # from the same pinned snapshot before executing the decoder so an unrelated
    # context_cued module elsewhere on sys.path can never win.
    sys.modules["context_cued"] = context_module
    context_spec.loader.exec_module(context_module)

    spec = importlib.util.spec_from_file_location(
        "pinned_liquid_pii_hybrid_decode",
        helper_path,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load Liquid decoder from {helper_path}")
    decoder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(decoder)
    return decoder


def _build_liquid_pii_pipeline() -> _LiquidPiiPipeline:
    import torch
    from transformers import AutoModelForTokenClassification, AutoTokenizer

    model_source = _MODEL_PATH if os.path.isdir(_MODEL_PATH) else LIQUID_MODEL_REPO
    remote_kwargs = {}
    if model_source == LIQUID_MODEL_REPO:
        remote_kwargs["revision"] = LIQUID_MODEL_REVISION

    decoder = _load_decoder(model_source)
    tokenizer = AutoTokenizer.from_pretrained(
        model_source,
        trust_remote_code=True,
        **remote_kwargs,
    )
    model = AutoModelForTokenClassification.from_pretrained(
        model_source,
        trust_remote_code=True,
        **remote_kwargs,
    )
    model = model.to(device="cpu", dtype=torch.float32).eval()
    logger.info("Liquid PII detection model loaded from %s", model_source)
    return _LiquidPiiPipeline(tokenizer, model, decoder)


def get_liquid_pii_pipeline():
    """Return the shared Liquid callable, caching success or load failure.

    The remote fallback pins weights, tokenizer, custom model code, and hybrid
    decode helpers to ``LIQUID_MODEL_REVISION``. Production uses the identically
    pinned artifact baked beneath ``PII_MODEL_PATH/liquid``.
    """
    global _pipeline, _pipeline_load_error
    if _pipeline_load_error is not None:
        raise _pipeline_load_error
    if _pipeline is not None:
        return _pipeline

    try:
        _pipeline = _build_liquid_pii_pipeline()
    except Exception as exc:
        logger.error(
            "Liquid PII model failed to initialize — disabling neural PII detection "
            "for this process; falling back to pattern recognizers only. Restart the "
            "container after fixing the dependency to retry.",
            exc_info=True,
        )
        _pipeline_load_error = exc
        raise
    return _pipeline
