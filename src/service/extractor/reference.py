import re
from typing import List, Dict, Optional
from tqdm import tqdm
from pathlib import Path
from src.core.paths import *
from src.core.utils import load_json, save_json
from src.service.doimeta.fetcher import get_reference_info
from src.service.document.load_document import parse_path_info, update_document_metadata


# ============================================================================
# Reference section identification
# ============================================================================

# MinerU often emits "## References" (2+ hashes); allow one or more.
REF_HEADER = re.compile(
    r'^\s*#+\s*(?:references|bibliography)(?:\s+and\s+notes?)?\s*:?\s*$',
    re.IGNORECASE,
)

# A chunk that *starts* with a numbered reference entry.
# HTML/LaTeX superscripts are checked separately (need year + non-affiliation).
REF_ENTRY = re.compile(
    r'^(?:'
    r'\[\d+\]\s+'                          # [1]
    r'|\(\d+\)\s+'                         # (1)
    r'|\d{1,3}\.\s+'                       # 1.
    r'|\d{1,3}\)\s+'                       # 1)
    # OCR-garbled bracket: <sup>w</sup> <sup>x</sup> 1 Author
    r'|<sup>\s*[wx]\s*</sup>(?:\s*<sup>\s*[wx]\s*</sup>)*\s*\d+\s+'
    r')',
    re.IGNORECASE,
)

_SUP_ENTRY_START_RE = re.compile(
    r'^(?:<sup>\s*\d+\s*</sup>|\$\^\{\d+\}\$)',
    re.IGNORECASE,
)

_AFFILIATION_RE = re.compile(
    r'(?i)\b(?:department|university|laboratory|institute|school of|'
    r'faculty|centro|centre|center for|affiliation)\b'
)

# Line-start patterns used to count multiple entries inside one chunk.
_ENTRY_LINE_PATTERNS = [
    r'^\s*[\*†‡§¶#]*\s*\[\d+\]\s+',
    r'^\s*\(\d+\)\s+',
    r'^\s*\d{1,3}\.\s+',
    r'^\s*\d{1,3}\)\s+',
    r'^\s*<sup>\s*\d+\s*</sup>\s+',
    r'^\s*\$\^\{\d+\}\$\s+',
    r'^\s*\d{1,3}\s+[A-Z][A-Za-z]',  # bare "1 Author"
    r'^\s*<sup>\s*[wx]\s*</sup>(?:\s*<sup>\s*[wx]\s*</sup>)*\s*\d+',
]

_ENTRY_LINE_RE = re.compile(
    '|'.join(f'(?:{p})' for p in _ENTRY_LINE_PATTERNS),
    re.MULTILINE | re.IGNORECASE,
)

# Author-year bibliography lines: "COBLE, R. L., 1963, ..." / "Smith, J. (2020)"
_AUTHOR_YEAR_LINE_RE = re.compile(
    r'^\s*[A-Z][A-Za-z\'\-]{1,40},\s+.+\b(?:18|19|20)\d{2}\b',
    re.MULTILINE,
)


def _has_multiple_refs(chunk: str, min_count: int = 3) -> bool:
    """
    Check if chunk contains multiple reference entries across multiple lines.

    Supports bracket/paren/dot/journal-paren/HTML-LaTeX superscript/bare-number
    entries, plus author-year bibliography lines. Ambiguous ``N.`` / bare
    ``N Author`` lines must contain a year so chapter headings like
    ``23. Den Bedingungen...`` are not counted.

    Args:
        chunk (str): Markdown chunk text.
        min_count (int): Minimum number of reference entries.

    Returns:
        bool: True if chunk contains >= min_count reference-like lines.
    """
    numbered = 0
    for line in chunk.splitlines():
        if not _ENTRY_LINE_RE.match(line):
            continue
        # Ambiguous numeric forms need a year token.
        if re.match(r'^\s*\d{1,3}\.\s+', line) or re.match(r'^\s*\d{1,3}\s+[A-Z]', line):
            if not re.search(r'(?:18|19|20)\d{2}', line):
                continue
        numbered += 1

    if numbered >= min_count and chunk.count('\n') >= min_count - 1:
        return True

    author_year = _AUTHOR_YEAR_LINE_RE.findall(chunk)
    if len(author_year) >= min_count and chunk.count('\n') >= min_count - 1:
        return True

    return False


def _looks_like_bare_ref_entry(chunk: str) -> bool:
    """
    Bare ``1 Author...`` entry: require a publication year so that section
    headings like ``1 Introduction`` are not treated as references.
    """
    if not re.match(r'^\d{1,3}\s+[A-Z]', chunk.strip()):
        return False
    return bool(re.search(r'\b(?:18|19|20)\d{2}\b', chunk))


def _looks_like_sup_ref_entry(chunk: str) -> bool:
    """
    ``<sup>N</sup>Author...`` / ``$^{N}$ Author...`` bibliographic entry.

    Requires a year-like token and rejects affiliation lines
    (``<sup>1</sup>Department of ...``).
    """
    text = chunk.strip()
    if not _SUP_ENTRY_START_RE.match(text):
        return False
    if _AFFILIATION_RE.search(text):
        return False
    # Normal years, plus MinerU-garbled forms like (1987) / ~1987! / 1987-
    if not re.search(r'(?:18|19|20)\d{2}', text):
        return False
    return True


def _looks_like_author_year_entry(chunk: str) -> bool:
    """Single author-year bibliography line/block."""
    return bool(_AUTHOR_YEAR_LINE_RE.match(chunk.strip()))


def identify_references(chunk: str) -> bool:
    """
    Check if a markdown chunk is a reference section / reference entry.

    Detection priority:
    1. REF_HEADER: ``#`` / ``## References`` / ``## Bibliography``
    2. REF_ENTRY: numbered entry at chunk start ([N], (N), N., N),
       garbled ``<sup>w</sup><sup>x</sup> N``)
    3. HTML/LaTeX superscript entry with year (non-affiliation)
    4. Bare ``N Author`` with a year, or author-year surname line
    5. ``_has_multiple_refs``: >=3 reference-like lines in one chunk

    Args:
        chunk (str): Markdown chunk text.

    Returns:
        bool: True if the chunk is identified as a reference section/entry.
    """
    if not chunk or not chunk.strip():
        return False

    text = chunk.strip()
    # Header may be the whole chunk, or the first line of a larger chunk.
    first_line = text.split('\n', 1)[0].strip()
    if REF_HEADER.match(text) or REF_HEADER.match(first_line):
        return True
    if REF_ENTRY.match(text):
        return True
    if _looks_like_sup_ref_entry(text):
        return True
    if _looks_like_bare_ref_entry(text):
        return True
    if _looks_like_author_year_entry(text):
        return True
    return _has_multiple_refs(text)


# ============================================================================
# Reference splitting
# ============================================================================

_HEADER_STRIP_RE = re.compile(
    r'^\s*#+\s*references?(?:\s+and\s+notes)?\s*:?\s*',
    re.IGNORECASE,
)

# Numbered entry marker at line start (after normalization).
_SPLIT_NUMBERED_RE = re.compile(
    r'(?:(?<=\n)|(?<=^))(?='
    r'\[\d+\]'           # [1]
    r'|\(\d+\)'          # (1)
    r'|\d{1,3}\.'        # 1.
    r'|\d{1,3}\)'        # 1)
    r')'
)

_NUMBERED_ENTRY_MATCH_RE = re.compile(
    r'^\[(\d+)\]\s*(.*)'
    r'|^\((\d+)\)\s*(.*)'
    r'|^(\d{1,3})\.\s*(.*)'
    r'|^(\d{1,3})\)\s*(.*)',
    re.DOTALL,
)


def _normalize_reference_markers(reference_text: str) -> str:
    """
    Rewrite MinerU / journal numbering variants into ``[N]`` form.

    Handles ``$^{N}$``, ``<sup>N</sup>``, garbled ``<sup>w</sup><sup>x</sup> N``,
    and bare ``N Author`` at line start.
    """
    text = reference_text

    # $^{1}$ / $^{12}$ → [1]
    text = re.sub(r'\$\^\{(\d+)\}\$', r'[\1]', text)

    # <sup>1</sup> / <sup> 12 </sup> → [1]
    text = re.sub(
        r'<sup>\s*(\d+)\s*</sup>',
        r'[\1]',
        text,
        flags=re.IGNORECASE,
    )

    # <sup>w</sup> <sup>x</sup> 1 Author → [1] Author
    text = re.sub(
        r'<sup>\s*[wx]\s*</sup>(?:\s*<sup>\s*[wx]\s*</sup>)*\s*(\d+)\s+',
        r'[\1] ',
        text,
        flags=re.IGNORECASE,
    )

    # Bare "1 Author" / "12 Smith" at line start → [1] Author
    # (only when a year appears later on the same line — reduces false splits)
    def _bare_repl(m: re.Match) -> str:
        num, rest = m.group(1), m.group(2)
        if re.search(r'\b(?:18|19|20)\d{2}\b', rest):
            return f'[{num}] {rest}'
        return m.group(0)

    text = re.sub(
        r'(?m)^(\d{1,3})\s+([A-Z].*)$',
        _bare_repl,
        text,
    )

    return text


def _split_numbered_references(reference_text: str, characters: int) -> List[str]:
    """Split a block that uses numeric markers into individual reference strings."""
    text = _normalize_reference_markers(reference_text)

    # Remove leftover inline math (degrees, etc.) after superscript normalization.
    text = re.sub(r'\$.*?\$', '', text)

    # Promote jammed consecutive entries like "...done. 5. Next Author"
    # onto new lines. Require a sentence end before the number so page
    # numbers like "26, 583." are not treated as entry markers.
    text = re.sub(
        r'(?<=[.!?])\s+(\d{1,3}\.\s+)(?=[A-Z\[])',
        r'\n\1',
        text,
    )
    text = re.sub(
        r'(?<=[.!?])\s+(\d{1,3}\)\s+)(?=[A-Z\[])',
        r'\n\1',
        text,
    )

    parts = _SPLIT_NUMBERED_RE.split(text)
    references: List[str] = []

    for part in parts:
        part = part.strip()
        if not part:
            continue

        match = _NUMBERED_ENTRY_MATCH_RE.match(part)
        if not match:
            continue

        groups = match.groups()
        # groups: [n], content, (n), content, n., content, n), content
        if groups[0]:
            content = groups[1]
        elif groups[2]:
            content = groups[3]
        elif groups[4]:
            content = groups[5]
        else:
            content = groups[7]

        content_clean = (content or '').strip()
        # Drop residual HTML noise inside names (e.g. B<sup>askes</sup>).
        content_clean = re.sub(
            r'</?sup>', '', content_clean, flags=re.IGNORECASE
        ).strip()

        # Reject page-number / fragment false positives.
        if not re.search(r'[A-Za-z]{2,}', content_clean):
            continue
        if len(content_clean) >= characters:
            references.append(content_clean)

    return references


def _split_author_year_references(reference_text: str, characters: int) -> List[str]:
    """
    Split unnumbered author-year bibliographies.

    Prefers blank-line separated blocks; falls back to lines that look like
    ``SURNAME, I., year, ...``.
    """
    text = reference_text.strip()
    text = _HEADER_STRIP_RE.sub('', text).strip()
    # Soft-strip HTML tags that only wrap name fragments.
    text = re.sub(r'</?sup>', '', text, flags=re.IGNORECASE)

    blocks = [b.strip() for b in re.split(r'\n\s*\n+', text) if b.strip()]
    refs: List[str] = []
    for block in blocks:
        if REF_HEADER.match(block.split('\n', 1)[0].strip()):
            continue
        if not re.search(r'\b(?:18|19|20)\d{2}\b', block):
            continue
        if len(block) >= characters:
            refs.append(block)

    if len(refs) >= 2:
        return refs

    # Fallback: one reference per surname-year line, then any line with a year
    # (covers Phil. Mag. style: "Andrews P V, West M B ... 1969 Phil. Mag.").
    refs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or REF_HEADER.match(line):
            continue
        if _AUTHOR_YEAR_LINE_RE.match(line) and len(line) >= characters:
            refs.append(line)
    if len(refs) >= 2:
        return refs

    refs = []
    for line in text.splitlines():
        line = line.strip()
        if not line or REF_HEADER.match(line):
            continue
        if not re.search(r'\b(?:18|19|20)\d{2}\b', line):
            continue
        if len(line) < characters:
            continue
        # Skip figure captions / short headings.
        if re.match(r'(?i)^(fig\.|figure|table|eq\.)\b', line):
            continue
        refs.append(line)
    return refs


def split_references(reference_text: str, characters: int = 20) -> List[str]:
    """
    Split a reference block into individual references.

    Supports numbering styles:
        [1] ... , (1) ... , 1. ... , 1) ... ,
        ``$^{1}$`` / ``<sup>1</sup>`` / garbled ``<sup>w</sup><sup>x</sup> 1``,
        bare ``1 Author...`` (year-required),
        and unnumbered author-year blocks.

    Only keeps references with at least ``characters`` characters.

    Args:
        reference_text (str): Raw reference text.
        characters (int): Minimum characters to keep a reference.

    Returns:
        List[str]: Clean reference content strings.
    """
    if not reference_text:
        return []

    reference_text = reference_text.strip()
    reference_text = _HEADER_STRIP_RE.sub('', reference_text).strip()
    # Also strip a plain "REFERENCES" first line without hashes.
    reference_text = re.sub(
        r'^\s*references?(?:\s+and\s+notes)?\s*:?\s*\n',
        '',
        reference_text,
        flags=re.IGNORECASE,
    )

    numbered = _split_numbered_references(reference_text, characters)
    if numbered:
        return numbered

    return _split_author_year_references(reference_text, characters)


def process_references(file_data: dict, reidentify: bool = False) -> dict:
    """
    Process references for a given file.

    When ``reidentify`` is False, files already marked as done / Not_Found are
    skipped to avoid redundant re-processing (aligned with citation extraction).

    Args:
        file_data (dict): The metadata of the file.
        reidentify (bool): Force re-extraction even if already processed.

    Returns:
        dict: Updated file_data.
    """
    if not reidentify:
        if "reference_state" not in file_data:
            file_data['reference_state'] = 'None'
        elif file_data["reference_state"] in ("done", "Not_Found"):
            return file_data

    username, dataset_name = parse_path_info(file_data["file_path"])

    label_path = clean_label_cleaned_json(username, dataset_name, file_data['file_id'])

    references_path = clean_references_json(username, dataset_name, file_data['file_id'])

    label_structure = load_json(label_path)
    raw_references: List[str] = []

    # Extract raw reference strings
    for chunk in label_structure:
        if chunk.get("category") == "reference":
            content = chunk.get("content", "")
            if content.strip():
                raw_references.extend(split_references(content))

    processed_references: Dict[str, Dict] = {}
    with tqdm(
        total=len(raw_references),
        desc=f"agent ref_info [{file_data['file_name'][:8]}..]",
        unit="ref",
        ncols=100,
        position=0,
        leave=False,
        bar_format="{l_bar}{bar}| {n_fmt}/{total_fmt} [{elapsed}<{remaining}, {rate_fmt}]"
    ) as pbar:
        for ref in raw_references:
            ref_info = get_reference_info(ref)
            # doi = ref_info.get("doi", ref)  # fallback to raw ref if DOI missing
            processed_references[ref] = ref_info
            pbar.update(1)

    if processed_references:
        file_data["reference_state"] = 'done'
        update_document_metadata(username, dataset_name, file_data, info=False)
        save_json(processed_references, references_path)
    else:
        file_data["reference_state"] = 'Not_Found'
        update_document_metadata(username, dataset_name, file_data, info=False)
    return file_data
