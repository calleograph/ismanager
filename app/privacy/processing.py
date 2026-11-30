"""One verified privacy policy for interactive text, uploaded batches and watched folders."""
from collections import Counter
import re
import time

from .engine import Anonymizer, Policy, PrivacyError, Result, Term
from .files import MAX_TEXT
from .verify import OMITTED, OMISSION_WARNING, _mask_lines, independent_findings
from .guard import MASK
from .known_values import mask_known_values
from .secrets import mask_explicit_fields

PROFILES = {"faceless": "Полный (максимальная строгость)", "strict": "Строгий", "basic": "Базовый"}

EMPTY_SOURCE = "Вставьте текст в поле «Исходный текст» или выберите файлы для обезличивания."
LONG_SOURCE = "В тексте больше 60 000 знаков. Разделите его на части или сохраните в TXT и выберите этот файл."

GROUPS = {
    "personal": ("Люди, контакты и документы", ("person", "location", "address", "phone", "email", "id_number", "health", "bank")),
    "business": ("Организации и коммерческие сведения", ("organization", "doc_number", "money", "marker", "project")),
    "network": ("Учётные записи и инфраструктура", ("ip", "host", "url", "login")),
}


class SettingsError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def policy_for(profile, glossary="", groups=None):
    if profile not in PROFILES:
        raise SettingsError("profile", "Выберите профиль в разделе «Настройки обработки» и повторите обработку.")
    words = [s.strip() for s in glossary.splitlines() if s.strip()]
    if len(words) > 48 or any(len(w) > 96 or w.startswith("re:") for w in words):
        raise SettingsError("glossary", "В списке дополнительных слов оставьте до 48 строк по 96 знаков. Вводите слова без префикса re: и регулярных выражений.")
    policy = Policy.from_profile("strict" if profile == "faceless" else profile,
                                 use_faceless=profile == "faceless", terms=[Term(w) for w in words])
    if groups is not None:
        if set(groups) - GROUPS.keys():
            raise SettingsError("groups", "Выберите категории из списка в разделе «Настройки обработки» и повторите обработку.")
        for key, (_, categories) in GROUPS.items():
            if key not in groups:
                policy.actions.update(dict.fromkeys(categories, "keep"))
    return policy


def verified(engine, source):
    result = engine.process(source)
    result.remove_residuals(lambda text: independent_findings(text, engine.policy))
    return result


def _known_secrets(result):
    return {
        hit.original for hit in result.replacements
        if hit.category == "secret" and len(hit.original.strip()) >= 4
        and MASK not in hit.original and not hit.replacement.startswith(OMITTED)
    }


def analyze(source, profile="faceless", glossary="", groups=None):
    if not source.strip():
        raise ValueError(EMPTY_SOURCE)
    if len(source) > MAX_TEXT:
        raise ValueError(LONG_SOURCE)
    policy = policy_for(profile, glossary, groups)
    source, n = mask_explicit_fields(source)
    result = verified(Anonymizer(policy), source)
    result.field_secret_count += n
    for _ in range(3):
        result.text, repeated = mask_known_values(result.text, _known_secrets(result))
        if not repeated:
            return result
        result.field_secret_count += repeated
        if not result.remove_residuals(lambda text: independent_findings(text, policy)):
            return result
    result.text = OMITTED
    if OMISSION_WARNING not in result.warnings:
        result.warnings.append(OMISSION_WARNING)
    return result


# Keep multiline keys intact across NLP windows, including a truncated final key.
_PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----|\Z)")
WINDOW = 12000


def sections(text, engine=None):
    start = 0
    while len(text) - start > WINDOW:
        end = start + WINDOW
        newline = text.rfind("\n", start + WINDOW // 2, end)
        if newline >= 0:
            end = newline + 1
        else:
            # Prefer a complete sentence. Whitespace keeps long single-line exports processable.
            middle = start + WINDOW // 2
            region = text[middle:end]
            breaks = list(re.finditer(r"(?<=[.!?])\s+", region)) or list(re.finditer(r"\s+", region))
            if breaks:
                end = middle + breaks[-1].end()
            else:
                boundary = re.search(r"\s", text[end:start + MAX_TEXT])
                if boundary:
                    end += boundary.end()
                elif len(text) - start <= MAX_TEXT:
                    end = len(text)
                else:
                    raise PrivacyError("record_size", "Непрерывная строка превысила предел для разбора.")
            if engine and end < len(text):
                # Look across the cut so a name or structured field spanning it is given to one pass.
                offset = max(start, end - 512)
                for hit, _ in engine.find(text[offset:end + 512]):
                    if offset + hit.start < end < offset + hit.end:
                        end = offset + hit.end
        yield text[start:end]
        start = end
    if start < len(text):
        yield text[start:]


def _append_checked(parts, text, detect):
    if parts and detect(parts[-1][-1024:] + text[:1024]):
        previous = parts[-1]
        reviewed = Result(previous + text, [])
        if reviewed.remove_residuals(detect):
            parts[-1] = reviewed.text[:len(previous)]
            if rest := reviewed.text[len(previous):]:
                parts.append(rest)
            return reviewed
    parts.append(text)
    return None


def analyze_document(text, policy, table_secrets=0, note="", timeout=1800, *,
                     on_progress=None, check_active=None):
    deadline = time.monotonic() + timeout

    def check_deadline():
        if check_active is not None:
            check_active()
        if time.monotonic() >= deadline:
            raise PrivacyError("verification_timeout", "Обработка заняла слишком много времени. Разделите документ на части.")

    check_deadline()
    text, keys = _PRIVATE_KEY.subn(lambda hit: _mask_lines(hit[0], MASK), text)
    text, fields = mask_explicit_fields(text)
    counts = Counter()
    if keys or fields or table_secrets:
        counts["secret"] = keys + fields + table_secrets
    notes = [note] if note else []
    engine = Anonymizer(policy)
    parts = []
    known_secrets = set()

    def detect(text):
        return independent_findings(text, policy)

    def collect(result):
        counts.update(result.stats())
        known_secrets.update(_known_secrets(result))
        notes.extend(n for n in result.warnings if n not in notes)

    boundary_changed = False
    progress = processed = 0
    for section in sections(text, engine):
        check_deadline()
        result = verified(engine, section)
        collect(result)
        if change := _append_checked(parts, result.text, detect):
            collect(change)
            boundary_changed = True
        if on_progress:
            processed += len(section)
            percent = 95 * processed // len(text)
            if percent >= progress + 5:
                on_progress(percent)
                progress = percent
    check_deadline()
    del text
    combined = "".join(parts)
    parts.clear()
    # Repeat masking and a renewed boundary check only run when the output was changed.
    for _ in range(3):
        combined, repeated = mask_known_values(combined, known_secrets)
        if not repeated and not boundary_changed:
            return combined, dict(counts), notes
        if repeated:
            counts["secret"] += repeated
        boundary_changed = False
        for part in sections(combined):
            check_deadline()
            reviewed = Result(part, [])
            if reviewed.remove_residuals(detect):
                collect(reviewed)
                boundary_changed = True
            if change := _append_checked(parts, reviewed.text, detect):
                collect(change)
                boundary_changed = True
        combined = "".join(parts)
        parts.clear()
        if not boundary_changed:
            check_deadline()
            return combined, dict(counts), notes
    return OMITTED, dict(counts), [*notes, OMISSION_WARNING] if OMISSION_WARNING not in notes else notes


def redact_file(path, ext, *, on_extracted=None, on_progress=None, check_active=None, scratch_dir=None):
    from .files import BATCH_MAX_TEXT, extract_isolated

    options = {"check_active": check_active} if check_active is not None else {}
    if scratch_dir is not None:
        options["scratch_dir"] = scratch_dir
    text, note, table_secrets = extract_isolated(path, ext, with_counts=True, **options)
    if check_active is not None:
        check_active()
    if on_extracted:
        on_extracted()
    timeout = 3600 if len(text) > BATCH_MAX_TEXT else 1800
    return analyze_document(text, policy_for("faceless"), table_secrets, note, timeout,
                            on_progress=on_progress, check_active=check_active)
