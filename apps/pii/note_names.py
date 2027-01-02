"""Hide people's names in notes the assistant writes, for listed tenants only.

The hourly repair sweep never hides a NAME it has not seen before: read as one
text, a note mixes real names with junk and joins neighbours into one person.
Read line by line, the same model finds more names and far fewer wrong ones, so
for tenants in ``PII_NOTE_NAMES_TENANT_IDS`` the sweep also reads each note that
way and hides the people it finds. Places stay as they were: most detected
places in notes were wrong.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import replace

logger = logging.getLogger(__name__)

NOTE_STORES = frozenset({"journal.Document", "journal.DailyNote", "journal.JournalEntry", "journal.WeeklyReview"})
MAX_PIECE_CHARS = 250  # short enough to be read together, see PREPARE_MAX_CHARS
_PIECES_PER_RUN = 15
# Time for the full read plus the line reads. One more full read follows, of up to
# 90 seconds for a long note (started by second 20) and 30 for others (started by
# second 120), so the request stays under Azure's 240-second limit.
LONG_NOTE_LIMIT_S = 115.0
NOTE_LIMIT_S = 75.0
# Names that are also everyday words. Once hidden, a name is replaced wherever it
# appears, in any case, so hiding "Will" would turn "will share" into a person in
# every note. Alone they are left as they are; "Mark Chen" is still hidden.
_WORD_NAMES = frozenset(
    [
        "amber",
        "angel",
        "april",
        "art",
        "ash",
        "august",
        "autumn",
        "baker",
        "basil",
        "bay",
        "bill",
        "bishop",
        "blue",
        "bob",
        "brook",
        "buck",
        "buddy",
        "butler",
        "carpenter",
        "chance",
        "chase",
        "chip",
        "clay",
        "cliff",
        "cook",
        "crystal",
        "dawn",
        "dean",
        "destiny",
        "don",
        "drew",
        "duke",
        "eve",
        "faith",
        "fisher",
        "forest",
        "frank",
        "gene",
        "ginger",
        "grace",
        "grant",
        "guy",
        "harmony",
        "hazel",
        "honor",
        "hope",
        "hunter",
        "jade",
        "jewel",
        "joy",
        "june",
        "king",
        "knight",
        "lance",
        "lane",
        "lord",
        "lucky",
        "mark",
        "mason",
        "may",
        "melody",
        "mercy",
        "miles",
        "miller",
        "miracle",
        "norm",
        "olive",
        "page",
        "pat",
        "patience",
        "pearl",
        "penny",
        "pepper",
        "pierce",
        "pop",
        "poppy",
        "porter",
        "pride",
        "prince",
        "queen",
        "rain",
        "ray",
        "reed",
        "rich",
        "river",
        "rob",
        "rocky",
        "rod",
        "rose",
        "rusty",
        "sage",
        "sandy",
        "scout",
        "sky",
        "smith",
        "star",
        "stone",
        "storm",
        "sue",
        "summer",
        "sunny",
        "turner",
        "victory",
        "violet",
        "wade",
        "ward",
        "warren",
        "west",
        "will",
        "willow",
        "winter",
        "wolf",
        "woods",
        "young",
    ]
)
_BREAK_RE = re.compile(r"(?<=[.!?;])\s+|(?<=[。！？])")


def enabled(tenant, model_label: str | None) -> bool:
    from django.conf import settings

    return model_label in NOTE_STORES and str(getattr(tenant, "pk", "")) in settings.PII_NOTE_NAMES_TENANT_IDS


def pieces(text: str) -> list[tuple[int, str]]:
    """Return ``(offset, piece)`` for every line with letters, long lines cut at sentences."""
    out: list[tuple[int, str]] = []
    offset = 0
    for line in text.split("\n"):
        start = 0
        while start < len(line):
            end = len(line)
            if end - start > MAX_PIECE_CHARS:
                window = line[start : start + MAX_PIECE_CHARS]
                breaks = [match.end() for match in _BREAK_RE.finditer(window) if match.end()]
                space = window.rfind(" ") + 1
                end = start + (breaks[-1] if breaks else space or MAX_PIECE_CHARS)
            piece = line[start:end]
            if any(char.isalpha() for char in piece):
                out.append((offset + start, piece))
            start = end
        offset += len(line) + 1
    return out


def _starts_a_line_as_a_word(piece: str, hit) -> bool:
    """ "Mark the task done" on its own line: a verb, not a person called Mark."""
    from apps.pii.redactor import _at_sentence_start, _is_common_word_span

    return hit.entity_type == "PERSON" and _is_common_word_span(
        piece[hit.start : hit.end].strip().lower(), _at_sentence_start(piece, hit.start)
    )


def may_hide(name: str, note: str) -> bool:
    """Whether replacing ``name`` everywhere is safe for the owner's other words."""
    word = name.strip()
    if len(word.split()) != 1:
        return True
    lowered = re.sub(r"['’]s$", "", word.lower())
    if lowered in _WORD_NAMES:
        return False
    # Written in small letters elsewhere in this note: it is being used as a word.
    return word == word.lower() or not re.search(rf"\b{re.escape(word.lower())}\b", note)


def detect(text: str, entities: list[str], threshold: float) -> list:
    """Detect like ``_detect_pii``, but take people from line-by-line reads.

    Numbers, emails and the like still come from the full read too. If either
    read is unfinished the detector outcome says so, and the note is retried.
    """
    from apps.pii.engine import get_pii_pipeline
    from apps.pii.hygiene import mask_placeholders
    from apps.pii.redactor import (
        _detect_pii,
        _detection_scope,
        _neural_detector_available,
        _neural_detector_outcome,
    )
    from apps.pii.shared_client import SharedPiiPipeline, is_long_text

    started = time.monotonic()
    limit = LONG_NOTE_LIMIT_S if is_long_text(text) else NOTE_LIMIT_S
    whole = _detect_pii(text, entities, threshold, background=True)
    results = [hit for hit in whole if hit.entity_type not in ("PERSON", "LOCATION")]
    if _neural_detector_available() is not True:
        return results

    pipeline, scope = get_pii_pipeline(), _detection_scope.get()
    todo = pieces(text)
    found: dict[str, list] = {}
    complete = True
    unique = sorted(dict.fromkeys(piece for _, piece in todo), key=len)
    for first in range(0, len(unique), _PIECES_PER_RUN):
        if time.monotonic() - started > limit:
            complete = False
            break
        group = unique[first : first + _PIECES_PER_RUN]
        if scope and isinstance(pipeline, SharedPiiPipeline):
            pipeline.prepare([mask_placeholders(piece) for piece in group], scope=scope, background=True)
        for piece in group:
            found[piece] = [
                hit
                for hit in _detect_pii(piece, entities, threshold, background=True)
                if not _starts_a_line_as_a_word(piece, hit)
            ]
            if _neural_detector_available() is not True:
                complete = False
                break
        if not complete:
            break
    for offset, piece in todo:
        results.extend(replace(hit, start=hit.start + offset, end=hit.end + offset) for hit in found.get(piece, ()))
    _neural_detector_outcome.available = complete
    logger.info(
        "pii_note_names_read pieces=%d read=%d complete=%s seconds=%.1f",
        len(unique),
        len(found),
        complete,
        time.monotonic() - started,
    )
    return results
