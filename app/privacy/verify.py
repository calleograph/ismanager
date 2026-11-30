"""Independently detect and remove residual values before releasing the result."""
from __future__ import annotations

from bisect import bisect_right
from typing import TYPE_CHECKING

from . import faceless
from .guard import MASK
from .patterns import find_structured
from .secrets import Found, _LINE_BREAK, credential_cells, explicit_fields, find_secrets, shadow

if TYPE_CHECKING:
    from .engine import Policy

STRICT_CATEGORIES = ("email", "phone", "ip", "id_number", "bank")
OMITTED = "[фрагмент скрыт]"
OMISSION_WARNING = "Небезопасные фрагменты скрыты целиком при дополнительной проверке."


def independent_findings(text: str, policy: Policy) -> list[Found]:
    leaks = find_secrets(text)
    normalized = shadow(text)
    leaks.extend(explicit_fields(normalized))
    leaks.extend(Found(start, end, "secret", "credential_cell")
                 for group in credential_cells(normalized) for start, end in group)
    if policy.use_faceless:
        leaks.extend(faceless.find(text, secrets_only=True))
    want = {c for c in STRICT_CATEGORIES if policy.action(c) != "keep"}
    if want:
        leaks.extend(find_structured(text, internal_domains=policy.internal_domains,
                                     public_domains=policy.public_domains, categories=want))
    return leaks


def independent_check(text: str, policy: Policy) -> list[str]:
    return [hit.category for hit in independent_findings(text, policy)]


def _mask_lines(text, mark):
    # Keep physical line boundaries for tabular results and timestamped protocols.
    chunks, start = [], 0
    for ending in _LINE_BREAK.finditer(text):
        chunks.extend((mark, ending[0]))
        start = ending.end()
    if start < len(text):
        chunks.append(mark)
    return "".join(chunks)


def _mask_ranges(text, findings, *, whole_lines=False):
    ranges = []
    if whole_lines:
        endings = [(ending.start(), ending.end()) for ending in _LINE_BREAK.finditer(text)]
        starts = [0, *(end for _, end in endings)]
        stops = [*(start for start, _ in endings), len(text)]
    for hit in sorted(findings, key=lambda item: (item.start, item.end)):
        start, end = hit.start, hit.end
        if whole_lines:
            start = starts[bisect_right(starts, start) - 1]
            end = max(end, stops[bisect_right(starts, end - 1) - 1])
        if ranges and start < ranges[-1].end:
            previous = ranges[-1]
            category = "secret" if "secret" in (previous.category, hit.category) else previous.category
            ranges[-1] = Found(previous.start, max(previous.end, end), category, "residual")
        else:
            ranges.append(Found(start, end, hit.category, hit.rule))
    chunks, changes, position = [], [], 0
    for hit in ranges:
        original = text[hit.start:hit.end]
        marker = OMITTED if whole_lines else MASK
        replacement = _mask_lines(original, marker)
        chunks.extend((text[position:hit.start], replacement))
        if replacement != original:
            changes.append((hit, original, replacement))
        position = hit.end
    chunks.append(text[position:])
    return "".join(chunks), changes


def clean_residuals(text, detect):
    """Repair reported spans, then suppress suspect lines if a mask still matches."""
    findings = detect(text)
    changes, omitted = [], False
    for whole_lines in (False, False, True, True):
        if not findings:
            return text, changes, omitted
        if any(not 0 <= hit.start < hit.end <= len(text) for hit in findings):
            break
        masked, corrected = _mask_ranges(text, findings, whole_lines=whole_lines)
        if masked == text:
            continue
        text = masked
        changes.extend(corrected)
        omitted |= whole_lines
        findings = detect(text)
    if findings:
        # Only a fixed marker and line separators survive an unresolved finding.
        text = _mask_lines(text, OMITTED)
        omitted = True
    return text, changes, omitted
