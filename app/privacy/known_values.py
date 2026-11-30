"""Remove repeated credential values, including mentions before the labelled field."""
import time

import regex

MASK = "[секрет удалён]"
_TOKEN_START = regex.compile(r"(?<!\w)(?=[\s\S])|\[секрет удалён\]")
_WORD = regex.compile(r"\w")


def _mask_many(text, values, prefix_size, timeout):
    deadline = time.monotonic() + timeout
    buckets = {}
    for value in values:
        bucket = buckets.setdefault(value[:prefix_size], {})
        bucket.setdefault(len(value), set()).add(value)
    lengths = {prefix: sorted(bucket, reverse=True) for prefix, bucket in buckets.items()}
    pieces, pos, scan_end, count = [], 0, 0, 0
    for index, match in enumerate(_TOKEN_START.finditer(text)):
        if index % 16384 == 0 and time.monotonic() >= deadline:
            raise TimeoutError("Credential repeat matching timed out")
        start = match.start()
        if start < scan_end:
            continue
        if text.startswith(MASK, start):
            scan_end = start + len(MASK)
            continue
        prefix = text[start:start + prefix_size]
        if bucket := buckets.get(prefix):
            for length in lengths[prefix]:
                end = start + length
                if end <= len(text) and text[start:end] in bucket[length] and not _WORD.match(text, end):
                    pieces.extend((text[pos:start], MASK))
                    pos, count = end, count + 1
                    scan_end = end
                    break
    if not count:
        return text, 0
    pieces.append(text[pos:])
    return "".join(pieces), count


def mask_known_values(text, values):
    if not values:
        return text, 0
    timeout = max(15, len(text) / 250000)
    if len(values) >= 2048 and (prefix_size := min(4, min(map(len, values)))):
        # Exact prefix buckets avoid testing thousands of alternatives at the same position.
        return _mask_many(text, values, prefix_size, timeout)
    pattern = regex.compile(r"\[секрет удалён\]|(?<!\w)\L<values>(?!\w)", values=values, cache_pattern=False)
    count = 0

    def replace(match):
        nonlocal count
        if match.group() != MASK:
            count += 1
        return MASK

    return pattern.sub(replace, text, timeout=timeout), count
