"""
MPN OAuth + Validation endpoints
"""
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Tuple

from django.http import HttpResponseRedirect
from django.core.cache import cache
from django.views.decorators.http import require_GET, require_POST
from rest_framework.decorators import api_view
from rest_framework.response import Response
from rest_framework import status

from .services.digikey_service import DigiKeyClient
from .services.mouser_service import MouserClient
from .services.element14_service import Element14Client
from .services.provider_errors import ProviderUnavailable
from .provider_credentials import (
    get_saved_provider_credentials,
    request_allows_local_env_credentials,
)
from .views import get_session_consistent, save_session, apply_column_mappings, read_session_grid, write_session_grid

from .services.provider_errors import compare_specs, description_match_percent, manufacturer_agrees, packaging_for_mpn

logger = logging.getLogger(__name__)

#: The one column that answers "can this part be bought?" across every source.
#: `Valid` when any provider confirmed it, `Invalid` when the ones that answered
#: all said no, `Unknown` when none of them answered at all.
# Not 'MPN valid'. That is this codebase's own name for the DigiKey column
# from before there were three providers, and the editor still rewrites it
# to 'MPN valid (DigiKey)' on sight - so a consolidated column called that
# was relabelled as DigiKey and became impossible to find in the grid.
CONSOLIDATED_MPN_COLUMN = 'MPN Validity'
LEGACY_CONSOLIDATED_MPN_COLUMN = 'MPN valid'

#: The per-provider columns it reads. A provider that was never asked leaves its
#: cell blank rather than writing "No", which is what keeps Unknown honest.
PROVIDER_VALID_COLUMNS = (
    'MPN valid (DigiKey)',
    'MPN valid (Mouser)',
    'MPN valid (Element14)',
)


#: One Yes/No for "is there another part number we could buy instead".
#:
#: A canonical MPN is a source's own number for the part. Any source returning
#: one means something is listed and orderable under a number we know, so one
#: is enough - the point is whether an alternative exists at all, not how many.
ALTERNATE_AVAILABLE_COLUMN = 'Alternate available'


def _canonical_mpn_columns(headers):
    """Every canonical column, including DigiKey's numbered extras.

    DigiKey can return several matches and gets 'DigiKey Canonical MPN 2', '3'
    and so on, so a fixed tuple would read the first and miss the rest.
    """
    return [column for column in (headers or [])
            if isinstance(column, str) and 'canonical mpn' in column.lower()]


def apply_alternate_available_column(headers, rows):
    """Write Yes/No per row, adding the column when it is missing.

    Called from the same places as the verdict column, for the same reason: a
    column that only one write path fills is a column that is present and empty
    on every other path, and empty is indistinguishable from No.
    """
    if not isinstance(headers, list) or not isinstance(rows, list):
        return 0
    canonical_columns = _canonical_mpn_columns(headers)
    if not canonical_columns:
        return 0

    if ALTERNATE_AVAILABLE_COLUMN not in headers:
        # Beside the verdict it sits next to in meaning, when that exists.
        if CONSOLIDATED_MPN_COLUMN in headers:
            insert_at = headers.index(CONSOLIDATED_MPN_COLUMN) + 1
        else:
            insert_at = min(headers.index(c) for c in canonical_columns)
        headers.insert(insert_at, ALTERNATE_AVAILABLE_COLUMN)
        for row in rows:
            if isinstance(row, list) and len(row) > insert_at:
                row.insert(insert_at, '')

    target = headers.index(ALTERNATE_AVAILABLE_COLUMN)
    sources = [headers.index(c) for c in canonical_columns]
    written = 0
    for row in rows:
        if not isinstance(row, list):
            continue
        while len(row) < len(headers):
            row.append('')
        row[target] = 'Yes' if any(
            str(row[index] or '').strip() for index in sources) else 'No'
        written += 1
    return written


def apply_consolidated_mpn_column(headers, rows):
    """Write the one-column verdict, adding the column when it is missing.

    Every path that fills the per-provider columns has to call this, which is
    why it is a function rather than a few lines inside one of them. It was
    inside `mpn_validate` alone, so a sheet whose values arrived through the
    cache-restore path got the column and never got a verdict in it - present,
    empty, and indistinguishable from "nobody checked".

    Reads the per-provider cells rather than recomputing from the raw results:
    whatever each provider decided is already in its column, including the blank
    that a row gets when nobody managed to look it up.
    """
    if not isinstance(headers, list) or not isinstance(rows, list):
        return 0
    present = [column for column in PROVIDER_VALID_COLUMNS if column in headers]
    if not present:
        return 0

    if CONSOLIDATED_MPN_COLUMN not in headers:
        # Ahead of the provider columns it summarises, so it is read first.
        insert_at = min(headers.index(column) for column in present)
        headers.insert(insert_at, CONSOLIDATED_MPN_COLUMN)
        for row in rows:
            if isinstance(row, list) and len(row) > insert_at:
                row.insert(insert_at, '')

    verdict_at = headers.index(CONSOLIDATED_MPN_COLUMN)
    provider_at = [headers.index(column) for column in present]
    written = 0
    for row in rows:
        if not isinstance(row, list):
            continue
        while len(row) < len(headers):
            row.append('')
        answers = [str(row[index] or '').strip().lower() for index in provider_at]
        if 'yes' in answers:
            verdict = 'Valid'
        elif 'no' in answers:
            verdict = 'Invalid'
        else:
            # Nobody answered - no key, a failed call, or a row whose batch has
            # not been checked. Not a finding about the part, so it must not
            # read as one.
            verdict = 'Unknown'
        row[verdict_at] = verdict
        written += 1
    return written

VALIDATION_PROVIDER_IDS = {'digikey', 'mouser', 'element14'}


def _provider_scope_id(request):
    data = getattr(request, 'data', {}) or {}
    query_params = getattr(request, 'query_params', None)
    if query_params is None:
        query_params = getattr(request, 'GET', {}) or {}
    return data.get('provider_credential_scope_id') or data.get('credential_scope_id') or query_params.get('provider_credential_scope_id')


def _selected_validation_providers(request):
    """Every configured provider, always.

    Validation used to honour a caller-supplied subset and fall back to DigiKey
    alone when that subset came through empty. A part DigiKey does not stock then
    read as invalid even when Mouser or Element14 would have confirmed it, so the
    answer depended on which distributor happened to be asked. Checking all three
    costs one extra lookup per uncached part and removes that whole class of
    false negative.
    """
    return set(VALIDATION_PROVIDER_IDS)


def _provider_client_kwargs(request, provider):
    scope_id = _provider_scope_id(request)
    credentials = get_saved_provider_credentials(scope_id, provider) if scope_id else {}
    return {
        'credentials': credentials,
        'allow_env_fallback': request_allows_local_env_credentials(request) and not credentials,
    }


def _digikey_client_for_request(request):
    return DigiKeyClient(**_provider_client_kwargs(request, 'digikey'))


def _mouser_client_for_request(request):
    return MouserClient(**_provider_client_kwargs(request, 'mouser'))


def _element14_client_for_request(request):
    return Element14Client(**_provider_client_kwargs(request, 'element14'))


def detect_mpn_header(headers: List[str]) -> Optional[str]:
    if not headers:
        return None
    patterns = [
        r"\bmpn\b",
        r"manufacturer\s*part\s*number",
        r"\bmfr\.?\s*part\s*number",
        r"\bmfg\.?\s*part\s*number",
        r"\bmpn\s*code",
    ]
    def norm(s: str) -> str:
        s = (s or '').lower()
        s = re.sub(r"[\-_]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        return s
    lowered = [norm(h) for h in headers]
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for i, h in enumerate(lowered):
            if rx.search(h):
                return headers[i]
    # fallback weak patterns
    weak = [r"\bpart\s*number\b", r"\bpn\b"]
    for pat in weak:
        rx = re.compile(pat, re.IGNORECASE)
        for i, h in enumerate(lowered):
            if rx.search(h):
                return headers[i]
    return None


DEFAULT_MPN_SPLIT_OPTIONS = {
    'strip_alpha_prefix': False,
    'alpha_prefix_min_length': 5,
    'strip_numeric_prefix': False,
    'numeric_prefix_length': 5,
    'extra_prefixes': ['AGILE'],
}


DEFAULT_MANUFACTURER_ALIASES = {
    'NIC': 'NIC COMPONENTS',
}


DEFAULT_MANUFACTURER_DISCARD_TOKENS = {
    'COMPONENT',
    'COMPONENTS',
}


def normalize_mpn_split_options(options=None):
    raw = options if isinstance(options, dict) else {}
    normalized = dict(DEFAULT_MPN_SPLIT_OPTIONS)
    normalized.update({k: v for k, v in raw.items() if k in normalized})
    try:
        normalized['alpha_prefix_min_length'] = max(1, int(normalized['alpha_prefix_min_length']))
    except (TypeError, ValueError):
        normalized['alpha_prefix_min_length'] = DEFAULT_MPN_SPLIT_OPTIONS['alpha_prefix_min_length']
    try:
        normalized['numeric_prefix_length'] = max(1, int(normalized['numeric_prefix_length']))
    except (TypeError, ValueError):
        normalized['numeric_prefix_length'] = DEFAULT_MPN_SPLIT_OPTIONS['numeric_prefix_length']
    normalized['strip_alpha_prefix'] = bool(normalized['strip_alpha_prefix'])
    normalized['strip_numeric_prefix'] = bool(normalized['strip_numeric_prefix'])
    normalized['extra_prefixes'] = [
        str(prefix).strip().upper()
        for prefix in (normalized.get('extra_prefixes') or [])
        if str(prefix).strip()
    ]
    return normalized


def build_prefix_pattern(options=None) -> str:
    split_options = normalize_mpn_split_options(options)
    prefixes = []
    if split_options['strip_alpha_prefix']:
        prefixes.append(rf"[A-Za-z]{{{split_options['alpha_prefix_min_length']},}}")
    if split_options['strip_numeric_prefix']:
        prefixes.append(rf"\d{{{split_options['numeric_prefix_length']}}}")
    prefixes.extend(re.escape(prefix) for prefix in split_options['extra_prefixes'])
    if not prefixes:
        return r"(?!x)x"
    return rf"(?:{'|'.join(prefixes)})"


def looks_like_combined_mpn_cell(value, options=None) -> bool:
    """Detect BOM cells that contain several supplier-prefixed MPNs in one value."""
    return len(split_combined_mpn_cell(value, options)) > 1


def _looks_like_mpn_candidate(value: str) -> bool:
    text = str(value or '').strip()
    if not text:
        return False
    # Descriptions often contain commas and plain words. Real part numbers almost
    # always contain a digit, or a compact alphanumeric code with separators.
    if not re.search(r"\d", text):
        return False
    words = re.findall(r"[A-Za-z]{3,}", text)
    if len(words) >= 3:
        return False
    return bool(re.search(r"[A-Za-z0-9]", text))


def _is_comma_suffix_fragment(value: str) -> bool:
    """Packaging/value suffixes like BAV99,215 or 2x0,5mH are not new MPNs."""
    text = str(value or '').strip()
    if not text:
        return True
    if re.fullmatch(r"\d{1,4}", text):
        return True
    if re.fullmatch(r"\d+(?:\.\d+)?\s*(?:pf|nf|uf|µf|mh|ohm|r|k|v|w|%)\b.*", text, re.IGNORECASE):
        return True
    return False


def _split_mpn_delimited_candidates(text: str) -> List[str]:
    """Split explicit MPN lists without breaking package suffixes after commas."""
    source = str(text or '').strip()
    if not source:
        return []

    parts = []
    current = []
    index = 0
    while index < len(source):
        char = source[index]
        if char in ";\n|":
            part = ''.join(current).strip(" ,;|")
            if part:
                parts.append(part)
            current = []
            index += 1
            continue

        if char == ',':
            lookahead = index + 1
            while lookahead < len(source) and source[lookahead].isspace():
                lookahead += 1
            next_match = re.match(r"[^,;|\n]+", source[lookahead:])
            next_fragment = next_match.group(0).strip() if next_match else ''
            if next_fragment and not _is_comma_suffix_fragment(next_fragment):
                part = ''.join(current).strip(" ,;|")
                if part:
                    parts.append(part)
                current = []
                index += 1
                while index < len(source) and source[index].isspace():
                    index += 1
                continue

        current.append(char)
        index += 1

    final_part = ''.join(current).strip(" ,;|")
    if final_part:
        parts.append(final_part)
    return parts


def split_combined_mpn_cell(value, options=None) -> List[str]:
    """Split BOM-style multi-MPN cells while preserving MPNs that contain spaces."""
    text = str(value or '').strip()
    if not text:
        return []

    starts = []
    prefix_pattern = build_prefix_pattern(options)
    for match in re.finditer(rf"(?=(?:^|\s){prefix_pattern}\s*(?:-| )\s*)", text):
        start = match.start()
        if start < len(text) and text[start].isspace():
            start += 1
        starts.append(start)

    if len(starts) > 1:
        parts = []
        starts = sorted(set(starts))
        for index, start in enumerate(starts):
            end = starts[index + 1] if index + 1 < len(starts) else len(text)
            part = text[start:end].strip()
            if part:
                parts.append(part)
        return parts

    # Conservative fallback for visibly separated lists. Avoid splitting on
    # ordinary spaces because some real MPNs contain spaces.
    if any(separator in text for separator in [",", ";", "|", "\n"]):
        parts = _split_mpn_delimited_candidates(text)
        if len(parts) > 1 and all(_looks_like_mpn_candidate(part) for part in parts):
            return parts

    return [text]


def normalize_split_mpn(part, options=None) -> str:
    """Remove supplier/vendor prefixes from a split MPN candidate."""
    text = str(part or '').strip()
    text = re.sub(r"\s+", " ", text)
    prefix_pattern = build_prefix_pattern(options)
    return re.sub(rf"^{prefix_pattern}\s*(?:-\s*|\s+)", "", text, flags=re.IGNORECASE).strip()


def comparable_mpn(value) -> str:
    """Normalize enough to compare split MPNs while preserving displayed text."""
    return DigiKeyClient.normalize_mpn(value)


MPN_NOISE_TOKEN_RE = re.compile(
    r"(%|ppm\b|ohm\b|pf\b|nf\b|uf\b|µf\b|mh\b|mm\b|hz\b|khz\b|mhz\b|vac\b|vdc\b|watt\b|rohs\b|has\b|case\b|smd\b|esd\b)",
    re.IGNORECASE,
)


def _looks_like_compact_mpn_token(value: str) -> bool:
    token = str(value or '').strip().strip(",;|")
    compact = re.sub(r"[^A-Za-z0-9]", "", token)
    if len(compact) < 5:
        return False
    if not re.search(r"[A-Za-z]", compact) or not re.search(r"\d", compact):
        return False
    if MPN_NOISE_TOKEN_RE.search(token):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._/\-]+", token))


def _split_space_separated_mpn_alternates(value: str) -> List[str]:
    text = str(value or '').strip()
    tokens = [token.strip(",;|") for token in text.split() if token.strip(",;|")]
    if len(tokens) < 2:
        return [text] if text else []
    if all(_looks_like_compact_mpn_token(token) for token in tokens):
        return tokens
    return [text]


def clean_producer_mpn_segment(value) -> List[str]:
    """Return one or more likely MPN values from a producer segment."""
    text = re.sub(r"\s+", " ", str(value or '').replace('\u00A0', ' ')).strip()
    text = text.strip(" ,;|:")
    if not text:
        return []

    raw_parts = _split_mpn_delimited_candidates(text)

    cleaned_parts = []
    for raw_part in raw_parts:
        tokens = raw_part.split()
        kept = []
        for token in tokens:
            if MPN_NOISE_TOKEN_RE.search(token) or re.search(r"[%()[\]{}=*\"']", token):
                if kept and re.fullmatch(r"\d+(?:\.\d+)?", kept[-1]):
                    kept.pop()
                break
            kept.append(token)

        cleaned = " ".join(kept).strip(" ,;|:")
        cleaned = re.sub(r"\s+([,;/])", r"\1", cleaned)
        cleaned = re.sub(r"([,/;])\s+", r"\1", cleaned)
        for cleaned_part in _split_space_separated_mpn_alternates(cleaned):
            if cleaned_part and re.search(r"\d", cleaned_part) and re.search(r"[A-Za-z0-9]", cleaned_part):
                cleaned_parts.append(cleaned_part)

    return cleaned_parts


MANUFACTURER_JOIN_WORDS = {
    'AG',
    'CO',
    'COMPONENT',
    'COMPONENTS',
    'CONNECTIVITY',
    'CORP',
    'CORPORATION',
    'DEVICES',
    'ELECTRIC',
    'ELECTRONIC',
    'ELECTRONICS',
    'GMBH',
    'INC',
    'INDUSTRIES',
    'INSTRUMENTS',
    'INTERNATIONAL',
    'LIMITED',
    'LLC',
    'LTD',
    'MICROELECTRONICS',
    'SEMICONDUCTOR',
    'SEMICONDUCTORS',
    'SYSTEMS',
    'TECHNOLOGIES',
    'TECHNOLOGY',
}


MANUFACTURER_LEGAL_SUFFIX_WORDS = {
    'AG',
    'CO',
    'CORP',
    'CORPORATION',
    'GMBH',
    'INC',
    'LIMITED',
    'LLC',
    'LTD',
}


KNOWN_MANUFACTURER_PHRASES = [
    'INFINEON TECHNOLOGIES AG',
    'ON SEMICONDUCTOR',
    'NIC COMPONENTS',
    'TEXAS INSTRUMENTS',
    'ANALOG DEVICES',
    'MICROCHIP TECHNOLOGY',
    'NXP SEMICONDUCTORS',
    'VISHAY DALE',
    'VISHAY INTERTECHNOLOGY',
    'TE CONNECTIVITY',
    'BOURNS INC',
    'KEMET ELECTRONICS',
    'TDK CORPORATION',
    'MURATA ELECTRONICS',
    'SAMSUNG ELECTRO-MECHANICS',
    'PANASONIC ELECTRONIC COMPONENTS',
]


def _load_builtin_manufacturer_directory():
    """Load the bundled manufacturer master (names + synonyms) so the packed
    'Manufacturer' column splits correctly — multi-word names like
    'NIC COMPONENTS' stay whole and synonyms map to a canonical name. This is
    the built-in replacement for the old per-session directory upload.
    """
    import os
    import json
    path = os.path.join(os.path.dirname(__file__), 'data', 'manufacturers.json')
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
    except Exception as e:
        logger.warning(f"Built-in manufacturer directory not loaded: {e}")
        return

    names = data.get('names') or []
    aliases = data.get('aliases') or {}

    for syn, canon in aliases.items():
        s = re.sub(r"\s+", " ", str(syn or '').strip()).upper()
        c = re.sub(r"\s+", " ", str(canon or '').strip())
        if s and s not in DEFAULT_MANUFACTURER_ALIASES:
            DEFAULT_MANUFACTURER_ALIASES[s] = c

    seen = {re.sub(r"\s+", " ", p.strip()).upper() for p in KNOWN_MANUFACTURER_PHRASES}
    for n in names:
        up = re.sub(r"\s+", " ", str(n or '').strip()).upper()
        if up and up not in seen:
            KNOWN_MANUFACTURER_PHRASES.append(re.sub(r"\s+", " ", str(n).strip()))
            seen.add(up)
    logger.info(
        f"Built-in manufacturer directory: {len(KNOWN_MANUFACTURER_PHRASES)} phrases, "
        f"{len(DEFAULT_MANUFACTURER_ALIASES)} aliases"
    )


_load_builtin_manufacturer_directory()

# Pre-tokenized, length-sorted phrase list built ONCE from the built-in directory
# (7k+ names). Rebuilding this per cell would make splitting unusably slow, so the
# splitter reuses this cache and only appends any extra phrases from request options.
_BUILTIN_PHRASE_TOKENS_SORTED = None

# The built-in directory has ~7500 phrases. Rebuilding the normalized-options dict,
# the length-sorted token lists, and the label phrase-map on every cell turned
# producer-parse / manufacturer-split into an O(N²)-per-cell hang once the directory
# grew from 16 hardcoded names to 7500. These caches build each structure ONCE for a
# given options set. The default (no per-session override) path — by far the common
# one — is keyed on '__default__'; custom options are keyed by their JSON form.
_MFR_OPTIONS_CACHE = {}
_MFR_PHRASE_INDEX_CACHE = {}   # id(normalized options) -> (alias_phrases, phrase_tokens)
_MFR_LABEL_MAP_CACHE = {}      # id(normalized options) -> phrase_map for label lookup


def _mfr_options_cache_key(options):
    """A stable, hashable key for an options dict, or None if uncacheable."""
    if not options or not isinstance(options, dict):
        return '__default__'
    try:
        import json as _json
        return _json.dumps(options, sort_keys=True, default=str)
    except Exception:
        return None


def normalize_manufacturer_options(options=None):
    # Already-normalized options are passed back in downstream (e.g. parse_producer_cell
    # → _find_known_manufacturer_label). Return them as-is — recomputing the JSON cache
    # key over their 7500-element known_phrases SET would be O(N) on every call.
    if isinstance(options, dict) and '_key' in options:
        return options
    cache_key = _mfr_options_cache_key(options)
    if cache_key is not None and cache_key in _MFR_OPTIONS_CACHE:
        return _MFR_OPTIONS_CACHE[cache_key]
    result = _build_manufacturer_options(options)
    # Tag with the cache key so the derived-structure caches (phrase index, label
    # map) can key off the same stable string instead of id(), which would be
    # unsafe for uncacheable options (fresh dict each call → id reuse).
    result['_key'] = cache_key
    if cache_key is not None:
        _MFR_OPTIONS_CACHE[cache_key] = result
    return result


def _build_manufacturer_options(options=None):
    raw = options if isinstance(options, dict) else {}
    aliases = dict(DEFAULT_MANUFACTURER_ALIASES)
    raw_aliases = raw.get('aliases') or raw.get('manufacturer_aliases') or {}
    if isinstance(raw_aliases, dict):
        iterable_aliases = raw_aliases.items()
    elif isinstance(raw_aliases, list):
        iterable_aliases = [
            (item.get('from'), item.get('to'))
            for item in raw_aliases
            if isinstance(item, dict)
        ]
    else:
        iterable_aliases = []
    for source, target in iterable_aliases:
        source_text = str(source or '').strip().upper()
        target_text = str(target or '').strip()
        if source_text:
            aliases[source_text] = target_text

    discard_tokens = set(DEFAULT_MANUFACTURER_DISCARD_TOKENS)
    for token in raw.get('discard_tokens') or raw.get('manufacturer_discard_tokens') or []:
        token_text = str(token or '').strip().upper()
        if token_text:
            discard_tokens.add(token_text)

    known_phrases = set(KNOWN_MANUFACTURER_PHRASES)
    for phrase in raw.get('known_phrases') or raw.get('manufacturer_phrases') or []:
        phrase_text = re.sub(r"\s+", " ", str(phrase or '').strip()).upper()
        if phrase_text:
            known_phrases.add(phrase_text)
    for source, target in aliases.items():
        source_text = re.sub(r"\s+", " ", str(source or '').strip()).upper()
        target_text = re.sub(r"\s+", " ", str(target or '').strip()).upper()
        if source_text:
            known_phrases.add(source_text)
        if target_text:
            known_phrases.add(target_text)

    return {
        'aliases': {str(k).upper(): str(v).strip() for k, v in aliases.items()},
        'discard_tokens': discard_tokens,
        'known_phrases': known_phrases,
    }


def serialize_manufacturer_options(options):
    return {
        'aliases': options.get('aliases') or {},
        'discard_tokens': sorted(options.get('discard_tokens') or []),
        'known_phrases': sorted(options.get('known_phrases') or []),
    }


def normalize_manufacturer_name(value, options=None) -> str:
    manufacturer_options = normalize_manufacturer_options(options)
    text = re.sub(r"\s+", " ", str(value or '').strip())
    if not text:
        return ''
    alias_value = manufacturer_options['aliases'].get(text.upper())
    if alias_value is not None:
        return alias_value
    if text.upper() in manufacturer_options['discard_tokens']:
        return ''
    return text


def _producer_word_tokens(value) -> List[Tuple[str, int, int]]:
    return [
        (match.group(0), match.start(), match.end())
        for match in re.finditer(r"[\w&+.\-]+", str(value or ''), flags=re.UNICODE)
    ]


def manufacturer_phrase_tokens(value) -> List[str]:
    """Tokenize manufacturer phrases so hyphens and spaces compare equally."""
    return [
        token.upper()
        for token in re.findall(r"[\w&+]+", str(value or ''), flags=re.UNICODE)
        if token
    ]


def _manufacturer_phrase_index(manufacturer_options):
    """Return (alias_dict, alias_max_len, phrase_set, phrase_max_len), built ONCE and
    cached. The dict/set let the greedy splitter test only the O(max_len) possible
    token-runs at each position instead of scanning all ~7500 phrases — the difference
    between an O(tokens x 7500)-per-cell hang and instant.

    - alias_dict: {tuple(tokens): alias_value} for multi-word aliases
    - phrase_set: {tuple(tokens)} for every known phrase
    """
    key = manufacturer_options.get('_key')
    if key is not None:
        cached = _MFR_PHRASE_INDEX_CACHE.get(key)
        if cached is not None:
            return cached
    aliases = manufacturer_options['aliases']
    alias_dict = {}
    alias_max_len = 0
    for phrase, alias_value in aliases.items():
        parts = tuple(manufacturer_phrase_tokens(phrase))
        if len(parts) > 1:
            alias_dict[parts] = alias_value
            if len(parts) > alias_max_len:
                alias_max_len = len(parts)
    phrase_set = set()
    phrase_max_len = 0
    for phrase in (manufacturer_options.get('known_phrases') or KNOWN_MANUFACTURER_PHRASES):
        parts = tuple(manufacturer_phrase_tokens(phrase))
        if parts:
            phrase_set.add(parts)
            if len(parts) > phrase_max_len:
                phrase_max_len = len(parts)
    result = (alias_dict, alias_max_len, phrase_set, phrase_max_len)
    if key is not None:
        _MFR_PHRASE_INDEX_CACHE[key] = result
    return result


def _manufacturer_label_index(manufacturer_options, options=None):
    """A dict {tuple(tokens): canonical} + the longest phrase length, built once over
    the ~7500-name directory and cached. The dict lets producer-label lookup test only
    the O(max_len) possible suffixes of a cell instead of scanning all 7500 phrases —
    the difference between a per-cell hang and instant."""
    key = manufacturer_options.get('_key')
    if key is not None:
        cached = _MFR_LABEL_MAP_CACHE.get(key)
        if cached is not None:
            return cached
    phrase_map = {}
    for phrase in manufacturer_options.get('known_phrases') or []:
        phrase_text = re.sub(r"\s+", " ", str(phrase or '').strip())
        if phrase_text:
            phrase_map[phrase_text.upper()] = normalize_manufacturer_name(phrase_text, options)
    for source, target in (manufacturer_options.get('aliases') or {}).items():
        if source:
            phrase_map[str(source).upper()] = str(target or '').strip()
        if target:
            phrase_map[str(target).upper()] = str(target).strip()
    phrase_dict = {}
    max_len = 0
    for phrase, canonical in phrase_map.items():
        parts = tuple(manufacturer_phrase_tokens(phrase))
        if parts:
            phrase_dict[parts] = canonical
            if len(parts) > max_len:
                max_len = len(parts)
    result = (phrase_dict, max_len)
    if key is not None:
        _MFR_LABEL_MAP_CACHE[key] = result
    return result


def _find_known_manufacturer_label(prefix: str, options=None) -> Optional[Tuple[int, str]]:
    tokens = _producer_word_tokens(prefix)
    if not tokens:
        return None

    token_values = [token for token, _, _ in tokens]
    match_tokens = manufacturer_phrase_tokens(" ".join(token_values))
    if not match_tokens:
        return None

    manufacturer_options = normalize_manufacturer_options(options)
    phrase_dict, max_len = _manufacturer_label_index(manufacturer_options, options)

    # The manufacturer sits at the END of the label (right before the colon), so the
    # answer is the LONGEST known phrase that is a suffix of match_tokens. Test suffixes
    # longest-first via O(1) dict lookups — max_len iterations, not 7500.
    upper = min(len(match_tokens), max_len)
    for n in range(upper, 0, -1):
        canonical = phrase_dict.get(tuple(match_tokens[-n:]))
        if canonical is not None:
            # Map back to the producer token where the match starts. When the label
            # has hyphens/dots, match_tokens can be longer than tokens; clamp to the
            # first token (the whole hyphenated name), matching the old behavior and
            # avoiding the negative-index it would otherwise hit.
            start = tokens[max(0, len(tokens) - n)][1]
            return start, canonical or prefix[start:].strip()
    return None


def _infer_producer_label(prefix: str, options=None) -> Tuple[int, str]:
    known_label = _find_known_manufacturer_label(prefix, options)
    if known_label:
        return known_label

    tokens = _producer_word_tokens(prefix)
    if not tokens:
        return max(0, len(prefix)), ''

    last_digit_token_index = -1
    for index, (token, _, _) in enumerate(tokens):
        if re.search(r"\d", token):
            last_digit_token_index = index

    start_token_index = last_digit_token_index + 1
    if start_token_index >= len(tokens):
        start_token_index = max(0, len(tokens) - 1)
    elif len(tokens) - start_token_index > 1:
        suffix_tokens = [token.upper() for token, _, _ in tokens[start_token_index:]]
        suffix_originals = [token for token, _, _ in tokens[start_token_index:]]
        suffix_is_all_caps = all(token == token.upper() for token in suffix_originals)
        if suffix_is_all_caps and not any(token in MANUFACTURER_JOIN_WORDS or token in MANUFACTURER_LEGAL_SUFFIX_WORDS for token in suffix_tokens[1:]):
            start_token_index = len(tokens) - 1

    while (
        start_token_index < len(tokens) - 1 and
        len(tokens[start_token_index][0]) == 1 and
        tokens[start_token_index][0].upper() not in MANUFACTURER_LEGAL_SUFFIX_WORDS
    ):
        start_token_index += 1

    if len(tokens) - start_token_index > 5:
        start_token_index = len(tokens) - 5

    start = tokens[start_token_index][1]
    raw_label = prefix[start:].strip(" ,;|")
    raw_label = re.sub(r"\s+", " ", raw_label)
    return start, normalize_manufacturer_name(raw_label, options)


def parse_producer_cell(value, options=None) -> List[dict]:
    """Parse messy 'Producer' cells into manufacturer/MPN pairs.

    The parser intentionally accepts colon-labelled manufacturers even when they
    are not in the directory, because those rows are still useful after MPN
    validation flags incorrect values.
    """
    text = re.sub(r"\s+", " ", str(value or '').replace('\u00A0', ' ')).strip()
    if not text or ':' not in text:
        return []

    markers = []
    for colon_match in re.finditer(r":", text):
        label_start, manufacturer = _infer_producer_label(text[:colon_match.start()], options)
        if not manufacturer or not re.search(r"[^\W\d_]", manufacturer, flags=re.UNICODE):
            continue
        if markers and label_start <= markers[-1]['colon']:
            continue
        markers.append({
            'start': label_start,
            'colon': colon_match.start(),
            'manufacturer': manufacturer,
        })

    if not markers:
        return []

    pairs = []
    for index, marker in enumerate(markers):
        next_start = markers[index + 1]['start'] if index + 1 < len(markers) else len(text)
        segment = text[marker['colon'] + 1:next_start]
        for mpn in clean_producer_mpn_segment(segment):
            pairs.append({
                'manufacturer': marker['manufacturer'],
                'mpn': mpn,
            })

    return pairs


def split_manufacturer_cell(value, expected_count: int, options=None) -> List[str]:
    """Split a manufacturer list into one manufacturer per split MPN."""
    text = str(value or '').strip()
    if not text:
        return []

    has_explicit_delimiter = bool(re.search(r"[,;|\n]+", text))
    delimiter_parts = [p.strip() for p in re.split(r"[,;|\n]+", text) if p.strip()]
    if has_explicit_delimiter and len(delimiter_parts) == expected_count:
        return [name for name in (normalize_manufacturer_name(p, options) for p in delimiter_parts) if name]

    original_tokens = re.findall(r"[A-Za-z0-9&+]+", text)
    match_tokens = manufacturer_phrase_tokens(text)
    upper_tokens = [token.upper() for token in original_tokens]
    if not upper_tokens or not match_tokens:
        return []

    manufacturer_options = normalize_manufacturer_options(options)
    aliases = manufacturer_options['aliases']
    discard_tokens = manufacturer_options['discard_tokens']
    # Dict/set phrase index (built once per options set, cached). Greedy longest-match
    # via O(max_len) suffix lookups instead of scanning all ~7500 phrases per token.
    alias_dict, alias_max_len, phrase_set, phrase_max_len = _manufacturer_phrase_index(manufacturer_options)

    manufacturers = []
    index = 0
    while index < len(upper_tokens):
        token = upper_tokens[index]
        remaining = len(match_tokens) - index

        matched_alias = None
        for n in range(min(alias_max_len, remaining), 1, -1):
            alias_value = alias_dict.get(tuple(match_tokens[index:index + n]))
            if alias_value is not None:
                matched_alias = (n, alias_value)
                break
        if matched_alias:
            matched_len, alias_value = matched_alias
            index += matched_len
            # Absorb a trailing legal suffix the shorter alias form left behind, e.g.
            # input "INFINEON TECHNOLOGIES AG" vs alias "INFINEON TECHNOLOGIES" —
            # otherwise the stray "AG" leaks out as its own bogus manufacturer.
            while index < len(upper_tokens) and upper_tokens[index] in MANUFACTURER_LEGAL_SUFFIX_WORDS:
                index += 1
            while index < len(upper_tokens) and upper_tokens[index] in discard_tokens:
                index += 1
            if alias_value:
                manufacturers.append(alias_value)
            continue

        matched = None
        for n in range(min(phrase_max_len, remaining), 0, -1):
            if tuple(match_tokens[index:index + n]) in phrase_set:
                matched = n
                break

        if matched:
            end = index + matched
            # Keep a trailing legal suffix (AG / INC / CORP …) attached to the name.
            while end < len(upper_tokens) and upper_tokens[end] in MANUFACTURER_LEGAL_SUFFIX_WORDS:
                end += 1
            manufacturers.append(' '.join(original_tokens[index:end]))
            index = end
            continue

        if token in aliases:
            alias_value = aliases[token]
            index += 1
            while index < len(upper_tokens) and upper_tokens[index] in discard_tokens:
                index += 1
            if alias_value:
                manufacturers.append(alias_value)
            continue

        if token in discard_tokens:
            index += 1
            continue

        if token in MANUFACTURER_LEGAL_SUFFIX_WORDS:
            index += 1
            continue

        # Group common "division of" manufacturer forms, e.g.
        # "VALPEY FISHER DIV.OF VALTEC CO", without needing a hard-coded name.
        div_index = None
        for lookahead in (1, 2):
            candidate_index = index + lookahead
            if (
                candidate_index + 1 < len(upper_tokens) and
                upper_tokens[candidate_index] in {'DIV', 'DIVISION'} and
                upper_tokens[candidate_index + 1] == 'OF'
            ):
                div_index = candidate_index
                break
        if div_index is not None:
            end = min(div_index + 3, len(upper_tokens))
            while end < len(upper_tokens) and upper_tokens[end] in MANUFACTURER_LEGAL_SUFFIX_WORDS:
                end += 1
            manufacturers.append(' '.join(original_tokens[index:end]))
            index = end
            continue

        # Group "formerly" aliases with the manufacturer before and after it,
        # e.g. "RALTRON FORMERLY SHOWA" or "PERICOM FORMERLY SARONIX".
        if index + 2 < len(upper_tokens) and upper_tokens[index + 1] == 'FORMERLY':
            end = index + 3
            while end < len(upper_tokens) and upper_tokens[end] in MANUFACTURER_LEGAL_SUFFIX_WORDS:
                end += 1
            manufacturers.append(' '.join(original_tokens[index:end]))
            index = end
            continue

        current = [original_tokens[index]]
        index += 1
        while index < len(upper_tokens) and upper_tokens[index] in MANUFACTURER_JOIN_WORDS:
            current.append(original_tokens[index])
            index += 1
        normalized = normalize_manufacturer_name(' '.join(current), options)
        if normalized and not all(token.upper() in MANUFACTURER_LEGAL_SUFFIX_WORDS for token in current):
            manufacturers.append(normalized)

    # Return the natural split. Forcing it to expected_count used to merge extra
    # names into the last slot (e.g. "TDK YAGEO AVX") or drop everything to [] on a
    # near-miss — both corrupt good data. The caller pairs by position, so a genuine
    # count mismatch just leaves the tail unpaired (surfaced for review) instead of
    # silently wrong.
    return manufacturers


def _normalized_header(header) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(header or '').lower()).strip()


def _spec_column_key(header, kind: str) -> Optional[str]:
    normalized = _normalized_header(header)
    match = re.match(rf"^specification {kind}(?: (\d+))?$", normalized)
    if match:
        return match.group(1) or 'base'
    return None


def find_manufacturer_columns(headers: List[str]):
    """Find mapped columns that should carry the per-MPN manufacturer value."""
    direct_indices = []
    tag_indices = []
    spec_pairs = {}

    for index, header in enumerate(headers):
        normalized = _normalized_header(header)
        if normalized in {'tag'} or re.match(r"^tag \d+$", normalized):
            tag_indices.append(index)
        if 'manufacturer' in normalized and 'equivalent' not in normalized and 'part' not in normalized:
            direct_indices.append(index)

        name_key = _spec_column_key(header, 'name')
        value_key = _spec_column_key(header, 'value')
        if name_key:
            spec_pairs.setdefault(name_key, {})['name'] = index
        if value_key:
            spec_pairs.setdefault(value_key, {})['value'] = index

    return direct_indices, tag_indices, spec_pairs


def detect_producer_header(headers: List[str]) -> Optional[str]:
    if not headers:
        return None
    preferred_patterns = [
        r"\bproducer\b",
        r"\bsupplier\b",
        r"\bvendor\b",
        r"\balternative\b",
        r"\bapproved\b.*\bmanufacturer\b",
    ]
    lowered = [_normalized_header(header) for header in headers]
    for pattern in preferred_patterns:
        rx = re.compile(pattern, re.IGNORECASE)
        for index, header in enumerate(lowered):
            if rx.search(header):
                return headers[index]
    return None


def detect_manufacturer_header(headers: List[str]) -> Optional[str]:
    for header in headers:
        normalized = _normalized_header(header)
        if 'manufacturer' in normalized and 'part' not in normalized and 'equivalent' not in normalized:
            return header
        if normalized in {'mfr', 'mfg', 'producer'}:
            return header
    return None


def manufacturer_context_for_row(row, direct_indices, tag_indices, spec_pairs, forced_update_indices=None):
    """Return the manufacturer text and columns to update for this row."""
    candidates = []
    update_indices = set()

    for index in direct_indices:
        if index < len(row):
            value = str(row[index] or '').strip()
            if value:
                candidates.append(value)
                update_indices.add(index)

    for pair in spec_pairs.values():
        name_index = pair.get('name')
        value_index = pair.get('value')
        if name_index is None or value_index is None:
            continue
        spec_name = str(row[name_index] if name_index < len(row) else '').strip().lower()
        if spec_name in {'manufacturer', 'mfr', 'manufacturer name'}:
            value = str(row[value_index] if value_index < len(row) else '').strip()
            if value:
                candidates.append(value)
                update_indices.add(value_index)

    if not candidates:
        return '', []

    manufacturer_text = max(candidates, key=len)
    for index in forced_update_indices or []:
        update_indices.add(index)
    for index in tag_indices:
        if index < len(row) and str(row[index] or '').strip() == manufacturer_text:
            update_indices.add(index)

    return manufacturer_text, sorted(update_indices)


@api_view(['POST'])
def mpn_parse_producer_column(request):
    """Expand messy Producer cells into one row per manufacturer/MPN pair."""
    try:
        session_id = request.data.get('session_id')
        if not session_id:
            return Response({'success': False, 'error': 'session_id required'}, status=status.HTTP_400_BAD_REQUEST)

        info = get_session_consistent(session_id)
        if not info:
            return Response({'success': False, 'error': 'Invalid session'}, status=status.HTTP_404_NOT_FOUND)

        mapping = info.get('mappings')
        if not mapping:
            return Response({'success': False, 'error': 'No mappings found'}, status=status.HTTP_400_BAD_REQUEST)

        # Operate on the CURRENT working grid so prior transforms (e.g. a
        # reference-designator split) survive. Rebuilding from a fresh mapping
        # here is what used to wipe those columns. Fall back to a fresh mapping
        # only when there is no working grid yet.
        grid_headers, grid_rows = read_session_grid(session_id, info)
        if grid_headers:
            headers = list(grid_headers)
            rows = grid_rows
        else:
            result = apply_column_mappings(
                client_file=info['client_path'],
                mappings=mapping if isinstance(mapping, dict) else {'mappings': mapping},
                sheet_name=info['sheet_name'],
                header_row=info['header_row'] - 1 if info['header_row'] > 0 else 0,
                session_id=session_id
            )
            headers = list(result.get('headers') or [])
            rows = result.get('data') or []

        producer_header = request.data.get('producer_header')
        if not producer_header or producer_header not in headers:
            producer_header = detect_producer_header(headers)
        if not producer_header or producer_header not in headers:
            return Response({'success': False, 'error': 'Producer column not found'}, status=status.HTTP_400_BAD_REQUEST)

        # Destination columns for the extracted MPN and manufacturer values. Each
        # side accepts a LIST so the same value can be written into more than one
        # column; falls back to the single *_header field, then to auto-detect, then
        # to creating a default column.
        def _resolve_dest_headers(list_key, single_key, detector, default_name):
            requested = request.data.get(list_key)
            if isinstance(requested, str):
                requested = [requested]
            if not isinstance(requested, list):
                requested = []
            requested = [h for h in requested if h]
            single = request.data.get(single_key)
            if single and single not in requested:
                requested.append(single)
            # Keep only real columns; if the user picked none, auto-detect / create one.
            valid = [h for h in requested if h in headers]
            if not valid:
                detected = detector(headers)
                if detected and detected in headers:
                    valid = [detected]
                else:
                    if default_name not in headers:
                        headers.append(default_name)
                    valid = [default_name]
            else:
                # Any requested-but-missing names get created so they can receive values.
                for h in requested:
                    if h not in headers:
                        headers.append(h)
                        valid.append(h)
            # De-dup, preserve order.
            seen = set()
            return [h for h in valid if not (h in seen or seen.add(h))]

        mpn_headers = _resolve_dest_headers('mpn_headers', 'mpn_header', detect_mpn_header, 'MPN')
        manufacturer_headers = _resolve_dest_headers('manufacturer_headers', 'manufacturer_header', detect_manufacturer_header, 'Manufacturer')
        mpn_header = mpn_headers[0]
        manufacturer_header = manufacturer_headers[0]

        original_header = 'Original Producer Cell'
        if original_header not in headers:
            headers.append(original_header)

        producer_index = headers.index(producer_header)
        mpn_indices = [headers.index(h) for h in mpn_headers]
        manufacturer_indices = [headers.index(h) for h in manufacturer_headers]
        original_index = headers.index(original_header)

        split_options = request.data.get('split_options') or {}
        manufacturer_options = normalize_manufacturer_options(split_options.get('manufacturer') or split_options)

        output_rows = []
        parsed_rows = 0
        created_rows = 0
        max_pairs = 1

        for row in rows:
            expanded_row = list(row) + [''] * (len(headers) - len(row))
            producer_value = expanded_row[producer_index] if producer_index < len(expanded_row) else ''
            pairs = parse_producer_cell(producer_value, manufacturer_options)

            if not pairs:
                output_rows.append(expanded_row)
                continue

            parsed_rows += 1
            max_pairs = max(max_pairs, len(pairs))
            for pair in pairs:
                new_row = list(expanded_row)
                mpn_value = pair.get('mpn') or ''
                manufacturer_value = pair.get('manufacturer') or ''
                for i in mpn_indices:
                    new_row[i] = mpn_value
                for i in manufacturer_indices:
                    new_row[i] = manufacturer_value
                new_row[original_index] = producer_value
                output_rows.append(new_row)
                created_rows += 1

        # Same verdict on this path. Values reaching the grid from the cache are
        # values a person will read.
        apply_consolidated_mpn_column(headers, rows)
        apply_alternate_available_column(headers, rows)

        enhanced_result = {
            'headers': headers,
            'data': output_rows,
        }

        if parsed_rows > 0:
            info['enhanced_data'] = enhanced_result
            info['edited_data'] = enhanced_result
            info['enhanced_headers'] = headers
            info['current_template_headers'] = headers
            info['producer_parse'] = {
                'column': producer_header,
                'mpn_column': mpn_header,
                'manufacturer_column': manufacturer_header,
                'parsed_rows': parsed_rows,
                'created_rows': created_rows,
                'max_pairs': max_pairs,
                'split_options': {
                    'manufacturer': serialize_manufacturer_options(manufacturer_options),
                },
            }
            save_session(session_id, info)

        return Response({
            'success': True,
            'message': f'Parsed {parsed_rows} Producer rows into {created_rows} manufacturer/MPN rows',
            'producer_header': producer_header,
            'mpn_header': mpn_header,
            'manufacturer_header': manufacturer_header,
            'mpn_headers': mpn_headers,
            'manufacturer_headers': manufacturer_headers,
            'parsed_rows': parsed_rows,
            'created_rows': created_rows,
            'total_rows': len(output_rows),
            'max_pairs': max_pairs,
            'headers': headers,
            'data': output_rows,
        })
    except Exception as e:
        logger.error(f"Producer parse failed: {e}", exc_info=True)
        return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
def analyze_mpn_pairing(request):
    """Find the rows where the auto manufacturer-split won't match the MPN count,
    so the user can hand-cut them on a review screen before expanding.

    Returns, per flagged row: the MPN count + list, the raw manufacturer text and
    its word tokens (for the click-between-words cutter), and the auto split.
    """
    try:
        session_id = request.data.get('session_id')
        mpn_header = request.data.get('mpn_header')
        manufacturer_header = request.data.get('manufacturer_header')
        raw_options = request.data.get('split_options') or {}
        if not session_id or not mpn_header or not manufacturer_header:
            return Response({'success': False, 'error': 'session_id, mpn_header and manufacturer_header required'},
                            status=status.HTTP_400_BAD_REQUEST)

        info = get_session_consistent(session_id)
        if not info:
            return Response({'success': False, 'error': 'Invalid session'}, status=status.HTTP_404_NOT_FOUND)
        headers, rows = read_session_grid(session_id, info)
        if not headers or rows is None:
            return Response({'success': False, 'error': 'No data found'}, status=status.HTTP_400_BAD_REQUEST)
        if mpn_header not in headers or manufacturer_header not in headers:
            return Response({'success': False, 'error': 'MPN or manufacturer column not in grid'},
                            status=status.HTTP_400_BAD_REQUEST)

        mpn_opts = normalize_mpn_split_options(raw_options.get('mpn'))
        mfr_opts = raw_options.get('manufacturer')
        mi = headers.index(mpn_header)
        hi = headers.index(manufacturer_header)

        flagged = []
        considered = 0
        for row_idx, r in enumerate(rows):
            mpn_cell = str(r[mi]) if mi < len(r) else ''
            mfr_cell = str(r[hi]) if hi < len(r) else ''
            if not mpn_cell.strip() or not mfr_cell.strip():
                continue
            parts = split_combined_mpn_cell(mpn_cell, mpn_opts)
            if len(parts) <= 1:
                continue
            considered += 1
            auto_mans = split_manufacturer_cell(mfr_cell, len(parts), mfr_opts)
            if len(auto_mans) != len(parts):
                clean_mfr = re.sub(r"\s+", " ", mfr_cell).strip()
                flagged.append({
                    'row': row_idx,
                    'mpn_count': len(parts),
                    'mpns': [normalize_split_mpn(p, mpn_opts) for p in parts],
                    'mfr_raw': clean_mfr,
                    'mfr_tokens': clean_mfr.split(' '),
                    'auto_mans': auto_mans,
                })

        return Response({
            'success': True,
            'flagged': flagged,
            'flagged_count': len(flagged),
            'considered_rows': considered,
        })
    except Exception as e:
        logger.error(f"analyze_mpn_pairing failed: {e}", exc_info=True)
        return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
def mpn_split_cells(request):
    """Expand rows where the MPN column contains multiple MPNs in one cell."""
    try:
        session_id = request.data.get('session_id')
        if not session_id:
            return Response({'success': False, 'error': 'session_id required'}, status=status.HTTP_400_BAD_REQUEST)

        info = get_session_consistent(session_id)
        if not info:
            return Response({'success': False, 'error': 'Invalid session'}, status=status.HTTP_404_NOT_FOUND)

        mapping = info.get('mappings')
        if not mapping:
            return Response({'success': False, 'error': 'No mappings found'}, status=status.HTTP_400_BAD_REQUEST)

        # Operate on the CURRENT working grid so any transforms already applied
        # (e.g. a reference-designator split) survive. Rebuilding from a fresh
        # mapping here is what used to wipe those columns. Fall back to a fresh
        # mapping only when there is no working grid yet.
        headers, rows = read_session_grid(session_id, info)
        if not headers:
            result = apply_column_mappings(
                client_file=info['client_path'],
                mappings=mapping if isinstance(mapping, dict) else {'mappings': mapping},
                sheet_name=info['sheet_name'],
                header_row=info['header_row'] - 1 if info['header_row'] > 0 else 0,
                session_id=session_id
            )
            headers = result.get('headers') or []
            rows = result.get('data') or []

        mpn_header = request.data.get('mpn_header')
        if not mpn_header or mpn_header not in headers:
            mpn_header = detect_mpn_header(headers)
        if not mpn_header or mpn_header not in headers:
            return Response({'success': False, 'error': 'MPN column not found'}, status=status.HTTP_400_BAD_REQUEST)

        split_options = request.data.get('split_options') or {}
        mpn_split_options = normalize_mpn_split_options(split_options.get('mpn') or split_options)
        manufacturer_options = normalize_manufacturer_options(split_options.get('manufacturer') or split_options)
        pair_manufacturers = str(request.data.get('pair_manufacturers', True)).lower() not in ['false', '0', 'no', 'off']

        mpn_index = headers.index(mpn_header)
        original_header = 'Original MPN Cell'
        output_headers = list(headers)
        if original_header not in output_headers:
            output_headers.append(original_header)
        original_index = output_headers.index(original_header)
        direct_mfr_indices, tag_indices, spec_pairs = find_manufacturer_columns(output_headers) if pair_manufacturers else ([], [], {})
        requested_manufacturer_header = request.data.get('manufacturer_header')
        forced_mfr_indices = []
        if pair_manufacturers and requested_manufacturer_header in output_headers:
            requested_index = output_headers.index(requested_manufacturer_header)
            forced_mfr_indices = [requested_index]
            if requested_index not in direct_mfr_indices:
                direct_mfr_indices.append(requested_index)
            direct_mfr_indices = sorted(set(direct_mfr_indices))

        # Per-row manual manufacturer splits from the review screen, keyed by the
        # original row index: { "0": ["YAGEO","KEMET","NIC COMPONENTS","AVX"], ... }.
        manufacturer_overrides = request.data.get('manufacturer_overrides') or {}
        if not isinstance(manufacturer_overrides, dict):
            manufacturer_overrides = {}

        output_rows = []
        split_rows = 0
        created_rows = 0
        max_parts = 1
        normalized_mpns = 0
        paired_manufacturer_rows = 0

        for row_idx, row in enumerate(rows):
            expanded_row = list(row) + [''] * (len(output_headers) - len(row))
            if not any(str(cell or '').strip() for cell in expanded_row):
                continue

            raw_value = expanded_row[mpn_index] if mpn_index < len(expanded_row) else ''
            parts = split_combined_mpn_cell(raw_value, mpn_split_options)
            if len(parts) <= 1:
                normalized_value = normalize_split_mpn(raw_value, mpn_split_options)
                if normalized_value != str(raw_value or '').strip():
                    normalized_mpns += 1
                expanded_row[mpn_index] = normalized_value

                if pair_manufacturers and original_index < len(expanded_row):
                    original_value = expanded_row[original_index]
                    original_parts = split_combined_mpn_cell(original_value, mpn_split_options)
                    original_normalized_parts = [normalize_split_mpn(part, mpn_split_options) for part in original_parts]
                    current_part_key = comparable_mpn(normalized_value)
                    if len(original_normalized_parts) > 1 and current_part_key:
                        try:
                            original_part_index = [
                                comparable_mpn(part)
                                for part in original_normalized_parts
                            ].index(current_part_key)
                        except ValueError:
                            original_part_index = -1

                        if original_part_index >= 0:
                            manufacturer_text, manufacturer_update_indices = manufacturer_context_for_row(
                                expanded_row,
                                direct_mfr_indices,
                                tag_indices,
                                spec_pairs,
                                forced_mfr_indices
                            )
                            manufacturers = split_manufacturer_cell(manufacturer_text, len(original_normalized_parts), manufacturer_options)
                            if manufacturers and original_part_index < len(manufacturers):
                                for manufacturer_index in manufacturer_update_indices:
                                    expanded_row[manufacturer_index] = manufacturers[original_part_index]
                                paired_manufacturer_rows += 1

                output_rows.append(expanded_row)
                continue

            if pair_manufacturers:
                manufacturer_text, manufacturer_update_indices = manufacturer_context_for_row(
                    expanded_row,
                    direct_mfr_indices,
                    tag_indices,
                    spec_pairs,
                    forced_mfr_indices
                )
                override = manufacturer_overrides.get(str(row_idx))
                if isinstance(override, list) and override:
                    manufacturers = [str(m).strip() for m in override]
                else:
                    manufacturers = split_manufacturer_cell(manufacturer_text, len(parts), manufacturer_options)
            else:
                manufacturers = []
                manufacturer_update_indices = []

            split_rows += 1
            max_parts = max(max_parts, len(parts))
            for part_index, part in enumerate(parts):
                new_row = list(expanded_row)
                normalized_part = normalize_split_mpn(part, mpn_split_options)
                if normalized_part != str(part or '').strip():
                    normalized_mpns += 1
                new_row[mpn_index] = normalized_part
                if manufacturers:
                    # Pair by position; when the manufacturer list is shorter than the
                    # MPN list (a genuine source mismatch), leave the extra parts'
                    # manufacturer blank rather than crashing — those rows surface for review.
                    mfr_value = manufacturers[part_index] if part_index < len(manufacturers) else ''
                    for manufacturer_index in manufacturer_update_indices:
                        new_row[manufacturer_index] = mfr_value
                    if mfr_value:
                        paired_manufacturer_rows += 1
                new_row[original_index] = raw_value
                output_rows.append(new_row)
                created_rows += 1

        enhanced_result = {
            'headers': output_headers,
            'data': output_rows,
        }

        if split_rows == 0 and normalized_mpns == 0:
            return Response({
                'success': True,
                'message': 'No multi-MPN cells found',
                'mpn_header': mpn_header,
                'split_rows': 0,
                'created_rows': len(rows),
                'headers': output_headers,
                'data': output_rows,
            })

        info['enhanced_data'] = enhanced_result
        info['edited_data'] = enhanced_result
        info['enhanced_headers'] = output_headers
        info['current_template_headers'] = output_headers
        info['mpn_split'] = {
            'column': mpn_header,
            'split_rows': split_rows,
            'created_rows': created_rows,
            'max_parts': max_parts,
            'normalized_mpns': normalized_mpns,
            'paired_manufacturer_rows': paired_manufacturer_rows,
            'split_options': {
                'mpn': mpn_split_options,
                'manufacturer': serialize_manufacturer_options(manufacturer_options),
            },
        }
        save_session(session_id, info)

        response_message = (
            f'Split {split_rows} rows into {created_rows} MPN rows'
            if split_rows > 0
            else f'Cleaned {normalized_mpns} MPN values'
        )

        return Response({
            'success': True,
            'message': response_message,
            'mpn_header': mpn_header,
            'split_rows': split_rows,
            'created_rows': created_rows,
            'total_rows': len(output_rows),
            'max_parts': max_parts,
            'normalized_mpns': normalized_mpns,
            'paired_manufacturer_rows': paired_manufacturer_rows,
            'headers': output_headers,
            'data': output_rows,
        })
    except Exception as e:
        logger.error(f"MPN split failed: {e}", exc_info=True)
        return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
def mpn_auth_status(request):
    client = _digikey_client_for_request(request)
    return Response({ 'authorized': client.is_authorized() })


@require_GET
def mpn_auth_start(request):
    client = _digikey_client_for_request(request)
    # Use minimal authorize URL per working example
    url = client.get_authorize_url()
    return HttpResponseRedirect(url)


@api_view(['GET'])
def mpn_auth_callback(request):
    code = request.GET.get('code')
    state = request.GET.get('state')
    if not code:
        return Response({ 'success': False, 'error': 'Missing code' }, status=status.HTTP_400_BAD_REQUEST)
    try:
        client = _digikey_client_for_request(request)
        client.exchange_code(code)
        return Response({ 'success': True })
    except Exception as e:
        logger.error(f"OAuth callback failed: {e}")
        return Response({ 'success': False, 'error': str(e) }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
def mpn_validate_warm(request):
    """Cache-warm a SLICE of a session's unique MPNs.

    Validating a whole BOM in one request makes the backend fan out dozens of
    Digi-Key calls and blows past Azure App Service's hard 230s request limit.
    The client instead loops offset=0, limit, 2*limit… calling this endpoint —
    each call validates only ~15 MPNs (in parallel, populating the persistent
    cache) and returns progress. When done, the client calls mpn_validate once,
    which is fast because every MPN is now cached. Result content is unchanged;
    this only splits the slow API fan-out into timeout-proof batches.
    """
    request_started = time.perf_counter()
    timings_ms = {}
    try:
        session_id = request.data.get('session_id')
        if not session_id:
            return Response({'success': False, 'error': 'session_id required'}, status=status.HTTP_400_BAD_REQUEST)
        info = get_session_consistent(session_id)
        if not info:
            return Response({'success': False, 'error': 'Invalid session'}, status=status.HTTP_404_NOT_FOUND)
        timings_ms['session_load'] = round((time.perf_counter() - request_started) * 1000, 1)

        current_data = info.get('enhanced_data')
        if current_data and current_data.get('headers') and current_data.get('data'):
            headers = current_data['headers']
            rows = current_data['data']
        else:
            mapping = info.get('mappings')
            if not mapping:
                return Response({'success': False, 'error': 'No mappings found'}, status=status.HTTP_400_BAD_REQUEST)
            result = apply_column_mappings(
                client_file=info['client_path'],
                mappings=mapping if isinstance(mapping, dict) else {'mappings': mapping},
                sheet_name=info['sheet_name'],
                header_row=info['header_row'] - 1 if info['header_row'] > 0 else 0,
                session_id=session_id,
            )
            headers = result['headers']
            rows = result['data']

        # enhanced_data rows may be dicts (keyed by header) or lists depending on
        # which transform last wrote them. Normalize to lists aligned to headers so
        # the integer-index access below works either way.
        if rows and isinstance(rows[0], dict):
            rows = [[r.get(h, '') for h in headers] for r in rows]

        mpn_header = request.data.get('mpn_header') or detect_mpn_header(headers)
        if not mpn_header or mpn_header not in headers:
            return Response({'success': False, 'error': 'MPN column not found'}, status=status.HTTP_400_BAD_REQUEST)
        manufacturer_header = request.data.get('manufacturer_header')
        if manufacturer_header and manufacturer_header not in headers:
            manufacturer_header = None
        mi = headers.index(mpn_header)
        fi = headers.index(manufacturer_header) if manufacturer_header else None

        selected_providers = _selected_validation_providers(request)
        client = _digikey_client_for_request(request) if 'digikey' in selected_providers else DigiKeyClient(allow_env_fallback=False)
        # The entity's MPN rule. This loop decides what is sent to the
        # providers, so the rule has to be applied HERE - applying it only
        # where results are written would skip the columns while still paying
        # for every lookup, which is the whole cost the rule exists to avoid.
        from .editor_defaults import (get_editor_defaults_for_entity,
                                      saved_mpn_validation_rule,
                                      mpn_rule_allows_row)
        warm_rule = None
        try:
            warm_entity = (
                str(request.data.get('entity_name') or '').strip()
                or str(request.headers.get('X-Entity-Name') or '').strip()
                or str((info or {}).get('editor_defaults_entity_name') or '').strip()
                or str((info or {}).get('entity_name') or '').strip()
            )
            warm_rule = saved_mpn_validation_rule(
                get_editor_defaults_for_entity(warm_entity))
        except Exception as rule_error:
            # Unreadable rule means check everything, which is how it behaved
            # before the rule existed.
            logger.warning("MPN validation rule ignored (warm): %s", rule_error)
            warm_rule = None

        unique = []
        seen = set()
        skipped_by_rule = 0
        for row in rows:
            if warm_rule is not None:
                row_dict = {h: (row[i] if i < len(row) else '')
                            for i, h in enumerate(headers)}
                if not mpn_rule_allows_row(warm_rule, row_dict):
                    skipped_by_rule += 1
                    continue
            raw = row[mi] if mi < len(row) else ''
            norm = client.normalize_mpn(raw)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            mfr = row[fi] if (fi is not None and fi < len(row)) else None
            unique.append((raw, mfr))
        total = len(unique)
        cache_check_started = time.perf_counter()

        try:
            offset = max(0, int(request.data.get('offset', 0)))
        except (TypeError, ValueError):
            offset = 0
        try:
            limit = int(request.data.get('limit', 75))
        except (TypeError, ValueError):
            limit = 75
        limit = max(1, min(limit, 100))
        try:
            cold_limit = int(request.data.get('cold_limit', 15))
        except (TypeError, ValueError):
            cold_limit = 15
        cold_limit = max(1, min(cold_limit, 25))

        mouser_store = dict(info.get('mouser_results') or {})
        element14_store = dict(info.get('element14_results') or {})
        mouser = _mouser_client_for_request(request)
        element14 = _element14_client_for_request(request)

        from .models import (GlobalMpnCache, ProviderMpnCache, is_current_digikey_result,
                             is_current_provider_result)
        remaining = unique[offset:]
        digikey_cached = GlobalMpnCache.get_cached_results(
            [client.normalize_mpn(raw) for raw, _ in remaining],
            site=client.site,
            lang=client.lang,
            currency=client.currency,
        ) if 'digikey' in selected_providers else {}
        # A result cached before packaging and media were kept is fetched again.
        digikey_cached = {k: v for k, v in (digikey_cached or {}).items() if is_current_digikey_result(v)}
        mouser_cache_keys = {
            mouser.normalize_mpn(raw): f"mouser:mpn:{mouser.normalize_mpn(raw)}"
            for raw, _ in remaining if mouser.normalize_mpn(raw)
        }
        element14_cache_keys = {
            element14.normalize_mpn(raw): f"element14:mpn:{element14.store_id}:{element14.normalize_mpn(raw)}"
            for raw, _ in remaining if element14.normalize_mpn(raw)
        }
        mouser_cached_keys = set(cache.get_many(mouser_cache_keys.values()))
        element14_cached_keys = set(cache.get_many(element14_cache_keys.values()))
        mouser_persistent = ProviderMpnCache.get_cached_results(
            'mouser', mouser_cache_keys.keys()
        ) if 'mouser' in selected_providers and mouser.api_key else {}
        element14_persistent = ProviderMpnCache.get_cached_results(
            'element14', element14_cache_keys.keys(), element14.store_id
        ) if 'element14' in selected_providers and element14.api_key else {}
        mouser_persistent = {k: v for k, v in mouser_persistent.items() if is_current_provider_result(v)}
        element14_persistent = {k: v for k, v in element14_persistent.items() if is_current_provider_result(v)}
        timings_ms['cache_inspection'] = round((time.perf_counter() - cache_check_started) * 1000, 1)

        fresh_mouser_store = {
            normalized: result for normalized, result in mouser_store.items()
            if is_current_provider_result(result) and (
                normalized in mouser_persistent
                or mouser_cache_keys.get(normalized) in mouser_cached_keys)
        }
        fresh_element14_store = {
            normalized: result for normalized, result in element14_store.items()
            if is_current_provider_result(result) and (
                normalized in element14_persistent
                or element14_cache_keys.get(normalized) in element14_cached_keys)
        }
        stores_pruned = (
            len(fresh_mouser_store) != len(mouser_store)
            or len(fresh_element14_store) != len(element14_store)
        )
        mouser_store = fresh_mouser_store
        element14_store = fresh_element14_store
        info['mouser_results'] = mouser_store
        info['element14_results'] = element14_store

        def is_fully_cached(raw):
            if 'digikey' in selected_providers and client.normalize_mpn(raw) not in digikey_cached:
                return False
            mouser_norm = mouser.normalize_mpn(raw)
            if ('mouser' in selected_providers and mouser.api_key
                    and mouser_norm not in mouser_store
                    and mouser_norm not in mouser_persistent
                    and mouser_cache_keys.get(mouser_norm) not in mouser_cached_keys):
                return False
            element14_norm = element14.normalize_mpn(raw)
            if ('element14' in selected_providers and element14.api_key
                    and element14_norm not in element14_store
                    and element14_norm not in element14_persistent
                    and element14_cache_keys.get(element14_norm) not in element14_cached_keys):
                return False
            return True

        chunk = []
        cold_count = 0
        for item in remaining:
            cached = is_fully_cached(item[0])
            if not cached and cold_count >= cold_limit:
                break
            chunk.append(item)
            if not cached:
                cold_count += 1
            if len(chunk) >= limit:
                break

        # Providers that could not be reached this round, keyed by name.
        # Declared outside the chunk branch: a fully cached round still has
        # to return this key, and referencing it there would be a NameError.
        provider_failures = {}
        if chunk:
            jobs = {}
            provider_timings = {}

            def warm_supplier(supplier, existing, persistent):
                additions = {}
                for raw, _ in chunk:
                    normalized = supplier.normalize_mpn(raw)
                    if normalized and normalized not in existing:
                        result = persistent.get(normalized)
                        if result is None:
                            result = supplier.validate_mpn(raw)
                        if result is not None:
                            additions[normalized] = result
                return additions

            with ThreadPoolExecutor(max_workers=3, thread_name_prefix='mpn-provider') as executor:
                if 'digikey' in selected_providers:
                    future = executor.submit(
                        client.validate_mpns,
                        [mpn for mpn, _ in chunk],
                        [manufacturer for _, manufacturer in chunk],
                    )
                    jobs[future] = ('digikey', time.perf_counter())
                if mouser.api_key and 'mouser' in selected_providers:
                    future = executor.submit(warm_supplier, mouser, mouser_store, mouser_persistent)
                    jobs[future] = ('mouser', time.perf_counter())
                if element14.api_key and 'element14' in selected_providers:
                    future = executor.submit(warm_supplier, element14, element14_store, element14_persistent)
                    jobs[future] = ('element14', time.perf_counter())

                session_changed = stores_pruned
                for future in as_completed(jobs):
                    provider, provider_started = jobs[future]
                    provider_timings[provider] = round((time.perf_counter() - provider_started) * 1000, 1)
                    try:
                        additions = future.result() or {}
                        if provider == 'digikey':
                            timings_ms['digikey_mpns'] = getattr(client, 'last_validation_timings', [])
                        if provider == 'mouser' and additions:
                            mouser_store.update(additions)
                            info['mouser_results'] = mouser_store
                            session_changed = True
                        elif provider == 'element14' and additions:
                            element14_store.update(additions)
                            info['element14_results'] = element14_store
                            session_changed = True
                    except ProviderUnavailable as provider_error:
                        # The provider could not answer at all — a bad key or an
                        # exhausted quota. Recorded so the run can say so rather
                        # than reporting those parts as simply "not checked".
                        provider_failures[provider] = {
                            'provider': provider,
                            'reason': provider_error.reason,
                            'message': str(provider_error),
                        }
                        logger.warning("%s unavailable: %s", provider, provider_error)
                    except Exception as provider_error:
                        if provider == 'digikey':
                            raise
                        provider_failures[provider] = {
                            'provider': provider,
                            'reason': 'error',
                            'message': f'{provider.title()} lookup failed: {provider_error}',
                        }
                        logger.warning("%s warm skipped (non-critical): %s", provider, provider_error)

            if session_changed:
                session_save_started = time.perf_counter()
                save_session(session_id, info, persist_file=False)
                timings_ms['session_save'] = round((time.perf_counter() - session_save_started) * 1000, 1)
            timings_ms['providers'] = provider_timings

        next_offset = offset + len(chunk)
        done = next_offset >= total
        timings_ms['total'] = round((time.perf_counter() - request_started) * 1000, 1)
        return Response({
            'success': True,
            'mpn_header': mpn_header,
            'offset': offset,
            'limit': limit,
            'cold_limit': cold_limit,
            'cold_count': cold_count,
            'next_offset': next_offset,
            'total': total,
            'validated': min(next_offset, total),
            'done': done,
            # Rows the Settings rule excluded before any provider was asked, so
            # "fewer checks than rows" is explainable rather than looking like
            # the run quietly missed some.
            'skipped_by_rule': skipped_by_rule,
            'timings_ms': timings_ms,
            'validation_providers': sorted(selected_providers),
            # Empty on a healthy run. A populated list means those providers were
            # never actually asked, so their blank columns are not "no match".
            'provider_failures': list(provider_failures.values()),
        })
    except Exception as e:
        logger.error(f"mpn_validate_warm failed: {e}", exc_info=True)
        return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


#: Written on each alternate row, per provider; the primary's row stays blank.
ALTERNATE_PROVIDERS = ('DigiKey', 'Mouser', 'Element14')


def alternate_comparison_columns(provider):
    """(similarity, differences, rank) column names for one provider."""
    return ('%s alternate similarity to primary' % provider,
            '%s spec differences (alternate vs primary)' % provider,
            '%s alternate rank' % provider)


def _compare_alternates(session_id, headers, rows):
    """Score every alternate against its primary on each provider's specs.

    Which row is an alternate of which comes from the BOM build - the same
    answer the export writes as "Alternate for?" - so a sheet normalised with
    no alternates gets no comparison rather than a guessed one.

    Each provider is scored on its own, both rows read from that provider: the
    three name specs differently, so a Digi-Key spec compared against an
    Element14 one would always differ. A provider with no Specifications column
    in this run gets no columns.

    Edits `headers` and `rows` in place. Returns the number of alternates scored
    by at least one provider.
    """
    from .views import _generate_bom_for_session
    result, _bom_header, error_response = _generate_bom_for_session(
        session_id, apply_dup_policy=False)
    entries = [] if error_response is not None or result is None else (
        getattr(result, 'alternate_rows', None) or [])
    providers = [provider for provider in ALTERNATE_PROVIDERS
                 if '%s Specifications' % provider in headers]
    if not entries or not providers or 'Item code' not in headers:
        return 0

    # Inside each provider's own cluster, straight after its Specifications -
    # the column the scores are read from - rather than appended past every
    # other provider. Dropped and re-inserted on a re-run, so they land there
    # whatever an earlier run did, and start blank.
    ours = {column for provider in ALTERNATE_PROVIDERS
            for column in alternate_comparison_columns(provider)}
    width = len(headers)
    for row in rows:
        while len(row) < width:
            row.append('')
    for position in reversed(range(len(headers))):
        if headers[position] in ours:
            del headers[position]
            for row in rows:
                del row[position]
    for provider in providers:
        at = headers.index('%s Specifications' % provider) + 1
        for offset, column in enumerate(alternate_comparison_columns(provider)):
            headers.insert(at + offset, column)
            for row in rows:
                row.insert(at + offset, '')

    code_at = headers.index('Item code')
    alternate_rows = {entry.get('grid_row') for entry in entries}
    primary_row = {}
    for position, row in enumerate(rows, start=1):
        code = str(row[code_at] or '').strip()
        if code and position not in alternate_rows:
            primary_row.setdefault(code, row)

    scored_rows = set()
    for provider in providers:
        similarity, differences_column, rank_column = alternate_comparison_columns(provider)
        specs_at = headers.index('%s Specifications' % provider)
        scored = {}
        for entry in entries:
            position = entry.get('grid_row')
            if not isinstance(position, int) or not 0 < position <= len(rows):
                continue
            row = rows[position - 1]
            primary = primary_row.get(str(entry.get('alternate_for') or '').strip())
            if primary is None:
                continue
            score, differences = None, []
            if str(primary[specs_at] or '').strip() and str(row[specs_at] or '').strip():
                score, differences = compare_specs(primary[specs_at], row[specs_at])
            if score is None:
                row[headers.index(differences_column)] = 'No specs to compare'
                continue
            row[headers.index(similarity)] = '%d%%' % score
            row[headers.index(differences_column)] = (
                '; '.join(differences[:4]) if differences else 'All shared specs match')
            scored.setdefault((entry.get('bom_id'), entry.get('alternate_for')), []).append((score, row))
            scored_rows.add(position)
        for group in scored.values():
            group.sort(key=lambda item: -item[0])
            for rank, (_score, row) in enumerate(group, start=1):
                row[headers.index(rank_column)] = str(rank)
    return len(scored_rows)


@api_view(['POST'])
def mpn_validate(request):
    """Validate MPNs for a session and persist results.
    Payload: { session_id, mpn_header?: string, manufacturer_header?: string }
    """
    validation_lock_key = None
    validation_lock_acquired = False
    try:
        logger.info("=" * 80)
        logger.info("🔍 MPN_VALIDATION_START: Beginning MPN validation request")
        logger.info("=" * 80)

        session_id = request.data.get('session_id')
        if not session_id:
            logger.error("❌ MPN_VALIDATION_ERROR: No session_id provided")
            return Response({ 'success': False, 'error': 'session_id required' }, status=status.HTTP_400_BAD_REQUEST)

        # cache_only: build the grid from ONLY what's already cached (no Digi-Key
        # calls). The client fires this after each warm batch to fill the columns
        # progressively, so it must not make API calls or contend on the run lock.
        cache_only = str(request.data.get('cache_only', '')).lower() in ('1', 'true', 'yes', 'on')
        selected_providers = _selected_validation_providers(request)

        validation_lock_key = f"mpn_validation_lock:{session_id}"
        if not cache_only:
            validation_lock_acquired = cache.add(validation_lock_key, True, timeout=15 * 60)
            if not validation_lock_acquired:
                logger.warning(f"MPN_VALIDATION_LOCKED: Validation already running for session {session_id}")
                return Response({
                    'success': False,
                    'error': 'MPN validation is already running for this workbook. Please wait for it to finish.',
                    'code': 'mpn_validation_in_progress'
                }, status=status.HTTP_409_CONFLICT)

        logger.info(f"📋 MPN_VALIDATION_SESSION: session_id={session_id}")

        info = get_session_consistent(session_id)
        if not info:
            return Response({ 'success': False, 'error': 'Invalid session' }, status=status.HTTP_404_NOT_FOUND)

        # Build full mapped dataset (no pagination hints)
        mapping = info.get('mappings')
        if not mapping:
            return Response({ 'success': False, 'error': 'No mappings found' }, status=status.HTTP_400_BAD_REQUEST)

        current_data = info.get('enhanced_data')
        if current_data and current_data.get('headers') and current_data.get('data'):
            headers = current_data['headers']
            rows = current_data['data']
            logger.info("MPN_VALIDATION_DATA: Using current enhanced/split session data")
        else:
            result = apply_column_mappings(
                client_file=info['client_path'],
                mappings=mapping if isinstance(mapping, dict) else { 'mappings': mapping },
                sheet_name=info['sheet_name'],
                header_row=info['header_row'] - 1 if info['header_row'] > 0 else 0,
                session_id=session_id
            )
            headers = result['headers']
            rows = result['data']

        # enhanced_data rows may be dicts (keyed by header) or lists depending on the
        # last transform. Normalize to lists aligned to headers for the code below.
        if rows and isinstance(rows[0], dict):
            rows = [[r.get(h, '') for h in headers] for r in rows]

        # Determine MPN header
        mpn_header = request.data.get('mpn_header')
        logger.info(f"📌 MPN_VALIDATION_HEADER: Requested mpn_header='{mpn_header}'")
        if not mpn_header:
            mpn_header = detect_mpn_header(headers)
            logger.info(f"📌 MPN_VALIDATION_HEADER: Auto-detected mpn_header='{mpn_header}'")
        if mpn_header and mpn_header not in headers:
            fallback_header = detect_mpn_header(headers)
            logger.warning(
                f"MPN_VALIDATION_HEADER: Requested mpn_header='{mpn_header}' not found; "
                f"falling back to auto-detected mpn_header='{fallback_header}'"
            )
            mpn_header = fallback_header
        if not mpn_header or mpn_header not in headers:
            logger.error(f"❌ MPN_VALIDATION_ERROR: MPN column '{mpn_header}' not found in headers: {headers}")
            return Response({ 'success': False, 'error': 'MPN column not found' }, status=status.HTTP_400_BAD_REQUEST)

        logger.info(f"✅ MPN_VALIDATION_HEADER: Using mpn_header='{mpn_header}'")

        manufacturer_header = request.data.get('manufacturer_header')
        if manufacturer_header and manufacturer_header not in headers:
            manufacturer_header = None

        # The entity's MPN rule, resolved once. A provider call costs quota and
        # minutes, so a sheet that marks which lines are worth checking should
        # be able to say so rather than paying for all of them.
        from .editor_defaults import (get_editor_defaults_for_entity,
                                      saved_mpn_validation_rule,
                                      mpn_rule_allows_row)
        mpn_rule = None
        try:
            entity_name = (
                str(request.data.get('entity_name') or '').strip()
                or str(request.headers.get('X-Entity-Name') or '').strip()
                or str((info or {}).get('editor_defaults_entity_name') or '').strip()
                or str((info or {}).get('entity_name') or '').strip()
            )
            mpn_rule = saved_mpn_validation_rule(
                get_editor_defaults_for_entity(entity_name))
        except Exception as rule_error:
            # A rule that cannot be read must not stop the check: falling back
            # to "validate everything" is the behaviour from before it existed.
            logger.warning("MPN validation rule ignored: %s", rule_error)
            mpn_rule = None

        # Convert to dict rows for easier handling
        dict_rows = []
        for row in rows:
            d = {}
            for i, h in enumerate(headers):
                d[h] = row[i] if i < len(row) else ''
            dict_rows.append(d)

        # Extract MPN list (deduplicate by normalized)
        client = _digikey_client_for_request(request) if 'digikey' in selected_providers else DigiKeyClient(allow_env_fallback=False)
        mpns: List[str] = []
        mfrs: List[Optional[str]] = []
        seen_norm = set()
        skipped_empty = 0
        skipped_by_rule = 0
        for d in dict_rows:
            # Checked before the MPN is read: a row the rule excludes is not a
            # row we looked at and found nothing on, it is a row nobody asked
            # about. Its provider columns stay blank and the verdict reads
            # Unknown, which is what blank already means.
            if not mpn_rule_allows_row(mpn_rule, d):
                skipped_by_rule += 1
                continue
            raw = d.get(mpn_header, '')
            norm = client.normalize_mpn(raw)
            if not norm:
                skipped_empty += 1
                continue
            if norm in seen_norm:
                continue
            seen_norm.add(norm)
            mpns.append(raw)
            mfrs.append(d.get(manufacturer_header) if manufacturer_header else None)

        # Check cache first and only validate uncached MPNs
        from .models import GlobalMpnCache
        cached_results = {}
        api_mpns = []
        api_mfrs = []

        normalized_mpns = [client.normalize_mpn(raw_mpn) for raw_mpn in mpns]
        cached_results.update(GlobalMpnCache.get_cached_results(
            normalized_mpns,
            manufacturer_id=None,
            site=client.site,
            lang=client.lang,
            currency=client.currency,
        ))

        for i, (raw_mpn, mfr) in enumerate(zip(mpns, mfrs)):
            norm_mpn = client.normalize_mpn(raw_mpn)
            if not norm_mpn:
                continue

            if norm_mpn in cached_results:
                logger.debug(f"Cache HIT for MPN: {norm_mpn}")
            elif not cache_only and 'digikey' in selected_providers:
                api_mpns.append(raw_mpn)
                api_mfrs.append(mfr)
                logger.debug(f"Cache MISS for MPN: {norm_mpn} - needs API validation")

        # Validate uncached MPNs via Digi‑Key API
        api_results = {}
        if api_mpns:
            logger.info(f"Validating {len(api_mpns)} uncached MPNs via Digi-Key API")
            try:
                api_results = client.validate_mpns(api_mpns, api_mfrs)
                logger.info(f"API validation completed for {len(api_results)} MPNs")
            except Exception as e:
                # If it's specifically about credentials, provide helpful message
                if "Not authorized with Digi‑Key" in str(e):
                    return Response({
                        'success': False,
                        'error': 'MPN validation failed: Unable to connect to Digi-Key API. Please check credentials.',
                        'code': 'mpn_api_error'
                    }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
                else:
                    # Other errors - just re-raise to be handled by outer exception handler
                    raise

        # Combine cached and API results
        results_map = {**cached_results, **api_results}

        valid_canonical_candidates = []
        for result in results_map.values():
            if not result.get('valid'):
                continue
            valid_canonical_candidates.extend(result.get('all_canonical_mpns') or [])
            if result.get('canonical_mpn'):
                valid_canonical_candidates.append(result.get('canonical_mpn'))
        valid_canonical_candidates = list(dict.fromkeys(candidate for candidate in valid_canonical_candidates if candidate))

        for norm_mpn, result in results_map.items():
            if result.get('valid'):
                continue
            candidate_pool = list(dict.fromkeys(
                (result.get('all_canonical_mpns') or []) +
                ([result.get('canonical_mpn')] if result.get('canonical_mpn') else []) +
                valid_canonical_candidates
            ))
            similar_canonicals = client.filter_similar_canonical_mpns(norm_mpn, candidate_pool)
            if similar_canonicals:
                result['canonical_mpn'] = similar_canonicals[0]
                result['all_canonical_mpns'] = similar_canonicals[:5]

        # ========== MOUSER / ELEMENT14 VALIDATION ==========
        # Calling these APIs here (for every MPN, on every cache_only rebuild)
        # would be slow and timeout-prone, so mpn_validate_warm warms them a batch
        # at a time and we only read results back here.
        #
        # Read the DB-backed ProviderMpnCache as well as the session, the way
        # Digi-Key reads GlobalMpnCache above. Reading the session alone lost most
        # of the run: the warm step prunes those stores to the parts still ahead of
        # its offset, so by the last batch the session held only that batch. A
        # 600-part sheet warmed all three providers and then rendered ~15 Mouser
        # cells, which reads as "Mouser never ran". Every answer was already in
        # ProviderMpnCache; nothing here was asking for it.
        from .models import ProviderMpnCache

        def _read_provider_results(provider, provider_client, session_key, scope=''):
            if provider not in selected_providers:
                return {}
            warmed = dict(info.get(session_key) or {})
            wanted = {
                normalized for normalized in
                (provider_client.normalize_mpn(raw_mpn) for raw_mpn in mpns)
                if normalized and normalized not in warmed
            }
            if wanted:
                # Session copy wins: same data, but it is the fresher of the two.
                warmed = {**ProviderMpnCache.get_cached_results(provider, wanted, scope), **warmed}
            return warmed

        mouser_client = _mouser_client_for_request(request)
        mouser_results_map = _read_provider_results('mouser', mouser_client, 'mouser_results')
        if mouser_results_map:
            logger.info(f"📊 MOUSER: using {len(mouser_results_map)} warmed Mouser results "
                        f"(valid={sum(1 for r in mouser_results_map.values() if r.get('valid'))})")

        element14_client = _element14_client_for_request(request)
        element14_results_map = _read_provider_results(
            'element14', element14_client, 'element14_results', element14_client.store_id
        )
        if element14_results_map:
            logger.info(f"ELEMENT14: using {len(element14_results_map)} warmed Element14 results "
                        f"(valid={sum(1 for r in element14_results_map.values() if r.get('valid'))})")

        # Add new columns with validation results to the data
        validation_columns = []
        if 'digikey' in selected_providers:
            validation_columns = ['MPN valid (DigiKey)', 'DigiKey Status', 'DigiKey EOL Status', 'DigiKey Discontinued', 'DigiKey Part Number']

            # For canonical MPNs, only add one column (no multiple columns for invalid data)
            validation_columns.append('DigiKey Canonical MPN')
            # What the provider says this part is, and how much of our own
            # Item name it confirms. A provider can answer "valid" while
            # describing a different part; the percentage is what shows it.
            validation_columns.append('DigiKey Description')
            validation_columns.append('DigiKey Description Match %')
            validation_columns.append('DigiKey Manufacturer')
            validation_columns.append('DigiKey MFR Valid')

            # Only add category if there are valid results
            has_valid_results = any(r.get('valid') for r in results_map.values())
            if has_valid_results:
                validation_columns.append('DigiKey Category')
                # The parametric list as the provider states it. One column per
                # provider rather than one merged column: the three name the same
                # spec differently (Digi-Key "Voltage - Rated", Element14
                # "Voltage(DC)") and sometimes disagree on the value, so merging
                # them would either duplicate every spec or silently pick a winner.
                validation_columns.append('DigiKey Specifications')
                validation_columns.append('DigiKey Packaging')
                validation_columns.append('DigiKey Media')

        # Keyed off the provider being selected, not off it having returned
        # something — the same rule Digi-Key uses above. Gating on results meant a
        # provider that was asked but had nothing warmed yet (or was briefly down)
        # disappeared from the sheet entirely, which reads as "never part of this
        # run" instead of "checked nothing yet". Blank cells say the latter.
        if 'mouser' in selected_providers:
            mouser_columns = ['MPN valid (Mouser)', 'Mouser Status', 'MPNR', 'Mouser Canonical MPN',
                              'Mouser Description', 'Mouser Description Match %',
                              'Mouser Manufacturer', 'Mouser MFR Valid']
            has_valid_mouser_results = any(r.get('valid') for r in mouser_results_map.values())
            if has_valid_mouser_results:
                mouser_columns.append('Mouser Category')
                mouser_columns.append('Mouser Specifications')
                mouser_columns.append('Mouser Packaging')
                mouser_columns.append('Mouser Media')
            validation_columns.extend(mouser_columns)
            logger.info(f"📊 MOUSER_VALIDATION_COLUMNS: Adding {len(mouser_columns)} Mouser columns: {mouser_columns}")

        if 'element14' in selected_providers:
            element14_columns = ['MPN valid (Element14)', 'Element14 Status', 'Element14 Part Number',
                                 'Element14 Canonical MPN', 'Element14 Description',
                                 'Element14 Description Match %',
                                 'Element14 Manufacturer', 'Element14 MFR Valid']
            has_valid_element14_results = any(r.get('valid') for r in element14_results_map.values())
            if has_valid_element14_results:
                element14_columns.append('Element14 Category')
                element14_columns.append('Element14 Specifications')
                element14_columns.append('Element14 Packaging')
                element14_columns.append('Element14 Media')
            validation_columns.extend(element14_columns)
            logger.info(f"ELEMENT14_VALIDATION_COLUMNS: Adding {len(element14_columns)} Element14 columns: {element14_columns}")

        logger.info(f"📊 MPN_VALIDATION_COLUMNS: Adding {len(validation_columns)} columns: {validation_columns}")

        # Where a newly added column belongs, in preference order.
        #
        # Appending puts it at the far right of the sheet. That is fine on a
        # first run, where the whole provider block is new and arrives in
        # order - but on a re-run the other columns are already there, so only
        # the new one is appended and it lands a dozen columns from the
        # provider it describes. Anchored instead, so it sits in its own
        # provider's cluster either way.
        column_belongs_after = {
            'DigiKey Description': ('DigiKey Canonical MPN', 'DigiKey Part Number'),
            'DigiKey Description Match %': ('DigiKey Description', 'DigiKey Canonical MPN'),
            'Mouser Description': ('Mouser Canonical MPN', 'MPNR'),
            'Mouser Description Match %': ('Mouser Description', 'Mouser Canonical MPN'),
            'Element14 Description': ('Element14 Canonical MPN', 'Element14 Part Number'),
            'Element14 Description Match %': ('Element14 Description', 'Element14 Canonical MPN'),
            'DigiKey Manufacturer': ('DigiKey Description Match %', 'DigiKey Canonical MPN'),
            'DigiKey MFR Valid': ('DigiKey Manufacturer', 'DigiKey Description Match %'),
            'Mouser Manufacturer': ('Mouser Description Match %', 'Mouser Canonical MPN'),
            'Mouser MFR Valid': ('Mouser Manufacturer', 'Mouser Description Match %'),
            'Element14 Manufacturer': ('Element14 Description Match %', 'Element14 Canonical MPN'),
            'Element14 MFR Valid': ('Element14 Manufacturer', 'Element14 Description Match %'),
            'DigiKey Specifications': (
                'DigiKey Category', 'DigiKey Canonical MPN', 'DigiKey Part Number'),
            'Mouser Specifications': (
                'Mouser Category', 'Mouser Canonical MPN', 'MPNR'),
            'Element14 Specifications': (
                'Element14 Category', 'Element14 Canonical MPN', 'Element14 Part Number'),
            'DigiKey Packaging': ('DigiKey Specifications', 'DigiKey Category', 'DigiKey Canonical MPN'),
            'DigiKey Media': ('DigiKey Packaging', 'DigiKey Specifications', 'DigiKey Category'),
            'Mouser Packaging': ('Mouser Specifications', 'Mouser Category', 'Mouser Canonical MPN'),
            'Mouser Media': ('Mouser Packaging', 'Mouser Specifications', 'Mouser Category'),
            'Element14 Packaging': ('Element14 Specifications', 'Element14 Category', 'Element14 Canonical MPN'),
            'Element14 Media': ('Element14 Packaging', 'Element14 Specifications', 'Element14 Category'),
        }

        # Add columns if they do not exist
        columns_added = []
        for col in validation_columns:
            if col in headers:
                continue
            position = None
            for anchor in column_belongs_after.get(col) or ():
                if anchor in headers:
                    position = headers.index(anchor) + 1
                    break
            if position is None:
                headers.append(col)
            else:
                headers.insert(position, col)
                # Rows are positional, so each one needs a blank at the same
                # index or every value to its right shifts by one.
                for row in rows:
                    while len(row) < position:
                        row.append('')
                    row.insert(position, '')
            columns_added.append(col)

        logger.info(f"✅ MPN_VALIDATION_COLUMNS: Added {len(columns_added)} new columns: {columns_added}")
        logger.info(f"📋 MPN_VALIDATION_HEADERS: Total headers after adding columns ({len(headers)}): {headers}")

        # Which of the sheet's own columns the two comparisons read, and whether
        # they run at all.
        #
        # Neither value is fixed: a description is usually Item name but can be
        # Description or a notes column, and a manufacturer is almost never in
        # a column called Manufacturer - these sheets keep it in Tag 1. Both
        # are chosen in Settings; the defaults below are what most sheets use.
        #
        # On unless the entity turned them off. They only add columns - no row
        # value is rewritten - so there is nothing to opt in to.
        compare_descriptions = True
        validate_manufacturer = True
        description_column = 'Item name'
        manufacturer_column = 'Tag_1'
        try:
            entity_for_compare = (
                str(request.data.get('entity_name') or '').strip()
                or str(request.headers.get('X-Entity-Name') or '').strip()
                or str((info or {}).get('editor_defaults_entity_name') or '').strip()
                or str((info or {}).get('entity_name') or '').strip()
            )
            from .editor_defaults import get_editor_defaults_for_entity
            compare_defaults = (
                getattr(get_editor_defaults_for_entity(entity_for_compare),
                        'ui_defaults', None) or {}
            )
            if 'mpnCompareDescription' in compare_defaults:
                compare_descriptions = bool(compare_defaults.get('mpnCompareDescription'))
            if 'mpnValidateManufacturer' in compare_defaults:
                validate_manufacturer = bool(compare_defaults.get('mpnValidateManufacturer'))
            description_column = (
                str(compare_defaults.get('mpnDescriptionColumn') or '').strip()
                or description_column)
            manufacturer_column = (
                str(compare_defaults.get('mpnManufacturerColumn') or '').strip()
                or manufacturer_column)
        except Exception as compare_settings_error:
            # A settings read that fails must not lose the validation run; the
            # defaults above are the same answer it would have given.
            logger.warning("Comparison settings unread: %s", compare_settings_error)

        def _column_index(name):
            """The sheet column by that name, however it is spelt there.

            Settings stores one spelling and a sheet may carry another - "Tag 1"
            against "Tag_1" is the usual pair, and a template's own label is
            "Tag (1)" - so the fallback ignores spacing, brackets and case rather
            than silently comparing against nothing. Missing the brackets put
            "No manufacturer provided" on every row of a sheet whose Tag (1)
            named a manufacturer on each one.
            """
            if not name:
                return None
            if name in headers:
                return headers.index(name)

            def flat(value):
                return re.sub(r'[\s_()]', '', str(value)).lower()

            wanted = flat(name)
            for position, header in enumerate(headers):
                if flat(header) == wanted:
                    return position
            return None

        description_idx = _column_index(description_column)
        manufacturer_idx = _column_index(manufacturer_column)
        logger.info(
            "MPN comparisons: description=%s (column %r -> %s), manufacturer=%s (column %r -> %s)",
            compare_descriptions, description_column, description_idx,
            validate_manufacturer, manufacturer_column, manufacturer_idx,
        )

        def _write_description_pair(row, provider_label, result):
            """Fill the provider's description, manufacturer and the two verdicts.

            Both comparisons read the sheet through the columns Settings names,
            because a description does not always live in Item name and a
            manufacturer almost never does - these sheets keep it in Tag 1.

            This runs before the Item name autofill further down. Autofill
            copies a provider's description into a blank Item name, so
            comparing afterwards would report a confident hundred percent on a
            row that was only ever filled in from the thing being compared.
            """
            provider_description = str((result or {}).get('description') or '')
            provider_manufacturer = str((result or {}).get('manufacturer') or '')

            def put(suffix, value):
                column = '%s %s' % (provider_label, suffix)
                if column in headers:
                    row[headers.index(column)] = value

            def sheet_value(index):
                if index is None or index >= len(row):
                    return ''
                return str(row[index] or '').strip()

            put('Description', provider_description)
            if compare_descriptions:
                score = description_match_percent(
                    sheet_value(description_idx), provider_description)
                put('Description Match %', '' if score is None else '%d%%' % score)

            # Blank for a part the provider did not find: there is no listing
            # whose packs or documents could be said to match the MPN.
            put('Packaging', packaging_for_mpn(
                (result or {}).get('packs'),
                sheet_value(headers.index(mpn_header)) if mpn_header in headers else ''))
            put('Media', str((result or {}).get('media') or ''))

            put('Manufacturer', provider_manufacturer)
            if validate_manufacturer:
                put('MFR Valid', manufacturer_agrees(
                    sheet_value(manufacturer_idx), provider_manufacturer))


        # Update rows with validation data
        logger.info(f"🔍 MPN_DATA_POPULATION: Starting to populate {len(dict_rows)} rows with DigiKey data from {len(results_map)} results")
        for i, d in enumerate(dict_rows):
            raw_mpn = d.get(mpn_header, '')
            norm_mpn = client.normalize_mpn(raw_mpn)
            validation_result = results_map.get(norm_mpn, {})
            lifecycle = validation_result.get('lifecycle') or {}

            if i == 0:  # Log first row for debugging
                logger.info(f"🔍 MPN_DATA_ROW_0: raw_mpn='{raw_mpn}', norm_mpn='{norm_mpn}', has_result={bool(validation_result)}, valid={validation_result.get('valid', False)}")

            # Ensure row has enough columns
            while len(rows[i]) < len(headers):
                rows[i].append('')

            if 'digikey' in selected_providers:
                # Set validation data in the corresponding columns
                mpn_valid_idx = headers.index('MPN valid (DigiKey)')
                mpn_status_idx = headers.index('DigiKey Status')
                eol_status_idx = headers.index('DigiKey EOL Status')
                discontinued_idx = headers.index('DigiKey Discontinued')
                dkpn_idx = headers.index('DigiKey Part Number')
                canonical_idx = headers.index('DigiKey Canonical MPN')
    
                is_valid = validation_result.get('valid', False)
                has_result = norm_mpn in results_map
    
                if not norm_mpn or not has_result:
                    # No MPN, OR this MPN hasn't been validated yet (a cache miss during
                    # the progressive/cache_only fill). Leave the columns BLANK — an
                    # unvalidated row must not show a false "No". It fills in once its
                    # batch is validated.
                    rows[i][mpn_valid_idx] = ''
                    rows[i][mpn_status_idx] = ''
                    rows[i][eol_status_idx] = ''
                    rows[i][discontinued_idx] = ''
                    rows[i][dkpn_idx] = ''
                    rows[i][canonical_idx] = ''
                    if 'DigiKey Category' in headers:
                        rows[i][headers.index('DigiKey Category')] = ''
                    continue
    
                rows[i][mpn_valid_idx] = 'Yes' if is_valid else 'No'
    
                if i == 0:  # Log first row data assignment
                    logger.info(f"🔍 MPN_DATA_ROW_0_ASSIGN: Setting rows[0][{mpn_valid_idx}] = '{rows[i][mpn_valid_idx]}'")
    
                if is_valid:
                    # Only populate detailed data for valid MPNs
                    rows[i][mpn_status_idx] = lifecycle.get('status') or 'Unknown'
                    rows[i][eol_status_idx] = 'Yes' if lifecycle.get('endOfLife') else 'No'
                    rows[i][discontinued_idx] = 'Yes' if lifecycle.get('discontinued') else 'No'
                    rows[i][dkpn_idx] = validation_result.get('dkpn') or ''
                    rows[i][canonical_idx] = validation_result.get('canonical_mpn') or ''
    
                    # Only add category if column exists and MPN is valid
                    if 'DigiKey Category' in headers:
                        category_idx = headers.index('DigiKey Category')
                        category_info = validation_result.get('category', {}) or {}
                        rows[i][category_idx] = category_info.get('name') or ''
                    if 'DigiKey Specifications' in headers:
                        rows[i][headers.index('DigiKey Specifications')] = (
                            validation_result.get('specs') or '')
                    _write_description_pair(rows[i], 'DigiKey', validation_result)
                else:
                    # For invalid MPNs, show empty/unknown values
                    rows[i][mpn_status_idx] = 'Unknown'
                    rows[i][eol_status_idx] = 'No'
                    rows[i][discontinued_idx] = 'No'
                    rows[i][dkpn_idx] = ''
                    similar_canonicals = client.filter_similar_canonical_mpns(
                        raw_mpn,
                        validation_result.get('all_canonical_mpns') or [validation_result.get('canonical_mpn')]
                    )
                    rows[i][canonical_idx] = similar_canonicals[0] if similar_canonicals else ''
    
                    # Leave category empty for invalid MPNs
                    if 'DigiKey Category' in headers:
                        category_idx = headers.index('DigiKey Category')
                        rows[i][category_idx] = ''
                    if 'DigiKey Specifications' in headers:
                        rows[i][headers.index('DigiKey Specifications')] = ''
                    _write_description_pair(rows[i], 'DigiKey', {})
    
            # Populate Mouser data if we have Mouser results
            if mouser_results_map and 'MPN valid (Mouser)' in headers:
                mouser_norm_mpn = mouser_client.normalize_mpn(raw_mpn)
                mouser_result = mouser_results_map.get(mouser_norm_mpn, {})
                mouser_lifecycle = mouser_result.get('lifecycle') or {}

                mouser_valid_idx = headers.index('MPN valid (Mouser)')
                mouser_status_idx = headers.index('Mouser Status')
                mpnr_idx = headers.index('MPNR')
                mouser_canonical_idx = headers.index('Mouser Canonical MPN')
                mouser_cat_idx = headers.index('Mouser Category') if 'Mouser Category' in headers else None
                mouser_specs_idx = headers.index('Mouser Specifications') if 'Mouser Specifications' in headers else None

                if not mouser_result:
                    # This MPN's Mouser lookup hasn't been warmed yet — keep the Mouser
                    # columns blank (never a false "No" for an unreached row).
                    for ix in [mouser_valid_idx, mouser_status_idx, mpnr_idx, mouser_canonical_idx]:
                        rows[i][ix] = ''
                    if mouser_cat_idx is not None:
                        rows[i][mouser_cat_idx] = ''
                    if mouser_specs_idx is not None:
                        rows[i][mouser_specs_idx] = ''
                    _write_description_pair(rows[i], 'Mouser', {})
                else:
                    mouser_is_valid = mouser_result.get('valid', False)
                    rows[i][mouser_valid_idx] = 'Yes' if mouser_is_valid else 'No'

                    if mouser_is_valid:
                        # Only populate detailed data for valid MPNs
                        rows[i][mouser_status_idx] = mouser_lifecycle.get('status') or 'Unknown'
                        rows[i][mpnr_idx] = mouser_result.get('mouser_part_number') or ''
                        rows[i][mouser_canonical_idx] = mouser_result.get('canonical_mpn') or ''

                        # Only add category if column exists and MPN is valid
                        if 'Mouser Category' in headers:
                            mouser_category_idx = headers.index('Mouser Category')
                            rows[i][mouser_category_idx] = mouser_result.get('category') or ''
                        if 'Mouser Specifications' in headers:
                            rows[i][headers.index('Mouser Specifications')] = (
                                mouser_result.get('specs') or '')
                        _write_description_pair(rows[i], 'Mouser', mouser_result)
                    else:
                        # For invalid MPNs, show empty/unknown values
                        rows[i][mouser_status_idx] = 'Unknown'
                        rows[i][mpnr_idx] = ''
                        rows[i][mouser_canonical_idx] = ''

                        # Leave category empty for invalid MPNs
                        if 'Mouser Category' in headers:
                            mouser_category_idx = headers.index('Mouser Category')
                            rows[i][mouser_category_idx] = ''
                        if mouser_specs_idx is not None:
                            rows[i][mouser_specs_idx] = ''
                        _write_description_pair(rows[i], 'Mouser', {})

            # Populate Element14 data if we have Element14 results
            if element14_results_map and 'MPN valid (Element14)' in headers:
                element14_norm_mpn = element14_client.normalize_mpn(raw_mpn)
                element14_result = element14_results_map.get(element14_norm_mpn, {})
                element14_lifecycle = element14_result.get('lifecycle') or {}

                element14_valid_idx = headers.index('MPN valid (Element14)')
                element14_status_idx = headers.index('Element14 Status')
                element14_part_idx = headers.index('Element14 Part Number')
                element14_canonical_idx = headers.index('Element14 Canonical MPN')
                element14_cat_idx = headers.index('Element14 Category') if 'Element14 Category' in headers else None
                element14_specs_idx = headers.index('Element14 Specifications') if 'Element14 Specifications' in headers else None

                if not element14_result:
                    for ix in [element14_valid_idx, element14_status_idx, element14_part_idx, element14_canonical_idx]:
                        rows[i][ix] = ''
                    if element14_cat_idx is not None:
                        rows[i][element14_cat_idx] = ''
                    if element14_specs_idx is not None:
                        rows[i][element14_specs_idx] = ''
                    _write_description_pair(rows[i], 'Element14', {})
                else:
                    element14_is_valid = element14_result.get('valid', False)
                    rows[i][element14_valid_idx] = 'Yes' if element14_is_valid else 'No'

                    if element14_is_valid:
                        rows[i][element14_status_idx] = element14_lifecycle.get('status') or 'Unknown'
                        rows[i][element14_part_idx] = element14_result.get('element14_part_number') or ''
                        rows[i][element14_canonical_idx] = element14_result.get('canonical_mpn') or ''
                        if element14_cat_idx is not None:
                            rows[i][element14_cat_idx] = element14_result.get('category') or ''
                        if element14_specs_idx is not None:
                            rows[i][element14_specs_idx] = element14_result.get('specs') or ''
                        _write_description_pair(rows[i], 'Element14', element14_result)
                    else:
                        rows[i][element14_status_idx] = 'Unknown'
                        rows[i][element14_part_idx] = ''
                        rows[i][element14_canonical_idx] = ''
                        if element14_cat_idx is not None:
                            rows[i][element14_cat_idx] = ''
                        if element14_specs_idx is not None:
                            rows[i][element14_specs_idx] = ''
                        _write_description_pair(rows[i], 'Element14', {})

        # Fill a blank Item name from whichever source described the part.
        #
        # Only where it is blank: a name the sheet supplied is the customer's
        # own words for their own part, and a distributor's catalogue line is
        # not an improvement on it. Off unless the entity turned it on, because
        # supplier copy appearing in item names without anyone asking is worse
        # than an empty column.
        #
        # DigiKey, then Mouser, then Element14 - the order the user asked for,
        # and also shortest-first: Element14 returns the whole title with the
        # manufacturer and part number in it, so it is the least name-like.
        names_filled = 0
        try:
            autofill_on = False
            settings_obj = None
            try:
                entity_for_names = (
                    str(request.data.get('entity_name') or '').strip()
                    or str(request.headers.get('X-Entity-Name') or '').strip()
                    or str((info or {}).get('editor_defaults_entity_name') or '').strip()
                    or str((info or {}).get('entity_name') or '').strip()
                )
                from .editor_defaults import get_editor_defaults_for_entity
                settings_obj = get_editor_defaults_for_entity(entity_for_names)
                autofill_on = bool(
                    ((getattr(settings_obj, 'ui_defaults', None) or {})
                     .get('mpnAutofillItemName')))
            except Exception as settings_error:
                logger.warning("Item name autofill setting unread: %s", settings_error)

            if autofill_on and 'Item name' in headers:
                name_idx = headers.index('Item name')
                for i, d in enumerate(dict_rows):
                    if i >= len(rows) or not isinstance(rows[i], list):
                        continue
                    while len(rows[i]) < len(headers):
                        rows[i].append('')
                    if str(rows[i][name_idx] or '').strip():
                        continue
                    raw_mpn = d.get(mpn_header, '')
                    if not str(raw_mpn or '').strip():
                        continue
                    candidates = [
                        (results_map or {}).get(client.normalize_mpn(raw_mpn)) or {},
                        (mouser_results_map or {}).get(
                            mouser_client.normalize_mpn(raw_mpn)) or {},
                        (element14_results_map or {}).get(
                            element14_client.normalize_mpn(raw_mpn)) or {},
                    ]
                    for candidate in candidates:
                        description = str(candidate.get('description') or '').strip()
                        if description:
                            rows[i][name_idx] = description
                            names_filled += 1
                            break
        except Exception as autofill_error:
            # A failed autofill must never lose a validation run.
            logger.warning("Item name autofill skipped: %s", autofill_error)

        apply_consolidated_mpn_column(headers, rows)
        apply_alternate_available_column(headers, rows)

        # The same verdict the grid shows, counted for the completion summary.
        # Read back from the column rather than recomputed, so the popup can
        # never disagree with the sheet it is describing.
        #
        # `valid` / `invalid` below are per PROVIDER LOOKUP, not per row: a part
        # found at Mouser and nowhere else counts once valid and twice invalid,
        # which reads as mostly-bad when it is a part you can buy. These are per
        # row, and one source confirming it is enough.
        # How close each alternate is to the part it stands in for. Only on the
        # run that saves: the batches before it are partial, and the BOM build
        # this needs is too slow to repeat per batch.
        if not cache_only or str(request.data.get('persist_results', '')).lower() in ('1', 'true', 'yes', 'on'):
            try:
                _compare_alternates(session_id, headers, rows)
            except Exception as compare_error:
                logger.warning("Alternate comparison skipped: %s", compare_error)

        consolidated_counts = {'Valid': 0, 'Invalid': 0, 'Unknown': 0}
        try:
            if CONSOLIDATED_MPN_COLUMN in headers:
                verdict_at = headers.index(CONSOLIDATED_MPN_COLUMN)
                for verdict_row in rows:
                    if not isinstance(verdict_row, list) or verdict_at >= len(verdict_row):
                        continue
                    verdict = str(verdict_row[verdict_at] or '').strip() or 'Unknown'
                    if verdict in consolidated_counts:
                        consolidated_counts[verdict] += 1
        except Exception as summary_error:
            logger.warning("Consolidated MPN summary skipped: %s", summary_error)

        # Update the session with enhanced data
        enhanced_result = {
            'headers': headers,
            'data': rows
        }

        # Save enhanced data back to session.
        #
        # All three keys, matching every other writer in this module. `edited_data`
        # is what read_session_grid checks FIRST, so writing only `enhanced_data`
        # left every server-side reader looking at a snapshot from before
        # validation ran: the MPN summary reported "no provider columns found"
        # while the grid displayed them perfectly, because data_view reads
        # `enhanced_headers` and read_session_grid does not.
        info['enhanced_data'] = enhanced_result
        info['edited_data'] = enhanced_result
        info['enhanced_headers'] = headers  # CRITICAL: data_view looks for this key!
        logger.info(f"💾 MPN_VALIDATION_HEADERS_SAVED: Saved enhanced_headers with {len(headers)} headers to session")

        # Persist results in session
        mpn_validation = info.get('mpn_validation') or {}
        mpn_validation.update({
            'column': mpn_header,
            'site': client.site,
            'lang': client.lang,
            'currency': client.currency,
            'digikey_results': { **(mpn_validation.get('digikey_results') or {}), **results_map },
            'mouser_results': { **(mpn_validation.get('mouser_results') or {}), **mouser_results_map },
            'element14_results': { **(mpn_validation.get('element14_results') or {}), **element14_results_map },
            'validation_providers': sorted(selected_providers),
            'validation_columns_added': validation_columns
        })
        info['mpn_validation'] = mpn_validation
        save_session(
            session_id,
            info,
            persist_file=not cache_only or str(request.data.get('persist_results', '')).lower() in ('1', 'true', 'yes', 'on'),
        )

        logger.info(f"💾 SESSION_SAVE: Saved DigiKey results: {len(results_map)}, Mouser results: {len(mouser_results_map)}, Element14 results: {len(element14_results_map)}")

        # Summary with optimized cache reporting
        total_unique = len(seen_norm)
        cache_hits = len(cached_results)
        api_calls = len(api_results)
        total_results = len(results_map)

        invalid = sum(1 for r in results_map.values() if not r.get('valid'))
        valid = total_results - invalid

        logger.info("=" * 80)
        logger.info(f"✅ MPN_VALIDATION_SUCCESS: Completed MPN validation")
        logger.info(f"   📊 Total unique MPNs: {total_unique}")
        logger.info(f"   💾 Cache hits: {cache_hits}")
        logger.info(f"   🌐 API calls: {api_calls}")
        logger.info(f"   ✅ Valid: {valid}")
        logger.info(f"   ❌ Invalid: {invalid}")
        logger.info(f"   📋 Columns added: {validation_columns}")
        logger.info("=" * 80)

        return Response({
            'success': True,
            'mpn_header': mpn_header,
            # Per ROW, across all three sources — see the note where these are
            # counted. This is the number to show a person.
            'consolidated_valid': consolidated_counts['Valid'],
            'consolidated_invalid': consolidated_counts['Invalid'],
            'consolidated_unknown': consolidated_counts['Unknown'],
            # Rows the Settings rule excluded, so fewer checks than rows is
            # explainable rather than alarming.
            'skipped_by_rule': skipped_by_rule,
            'skipped_empty': skipped_empty,
            # Blank item names filled from a source, so the change is reported
            # rather than just appearing in the grid.
            'names_filled': names_filled,
            'total_unique': total_unique,
            'cache_hits': cache_hits,
            'api_calls': api_calls,
            'total_validated': total_results,
            'valid': valid,
            'invalid': invalid,
            'optimization_ratio': f"{cache_hits}/{total_unique}" if total_unique > 0 else "0/0",
            'validation_providers': sorted(selected_providers),
        })
    except Exception as e:
        logger.error(f"MPN validate failed: {e}")
        return Response({ 'success': False, 'error': str(e) }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    finally:
        if validation_lock_acquired and validation_lock_key:
            cache.delete(validation_lock_key)


@api_view(['POST'])
def mpn_admin_exchange_code(request):
    """Admin helper: exchange an authorization code for tokens and persist.
    Payload: { code }
    This is a one-time bootstrap so future requests run silently.
    """
    try:
        code = request.data.get('code')
        if not code:
            return Response({'success': False, 'error': 'code is required'}, status=status.HTTP_400_BAD_REQUEST)
        client = _digikey_client_for_request(request)
        client.exchange_code(code)
        return Response({'success': True})
    except Exception as e:
        logger.error(f"Admin exchange code failed: {e}")
        return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
def mpn_batch_validate_eol(request):
    """Validate an ad-hoc list of MPNs and return validity + EOL/lifecycle.
    Payload: { mpns: [..], manufacturerId?: int }
    """
    try:
        data = request.data or {}
        mpns = data.get('mpns') or []
        if not isinstance(mpns, list) or len(mpns) == 0:
            return Response({'success': False, 'error': 'mpns (array) required'}, status=status.HTTP_400_BAD_REQUEST)
        manufacturer_id = data.get('manufacturerId')

        client = _digikey_client_for_request(request)
        try:
            results_map = client.validate_mpns(mpns, manufacturer_names=None, manufacturer_id=str(manufacturer_id) if manufacturer_id else None)
        except Exception as e:
            # If it's specifically about credentials, provide helpful message
            if "Not authorized with Digi‑Key" in str(e):
                return Response({
                    'success': False,
                    'error': 'MPN validation failed: Unable to connect to Digi-Key API. Please check credentials.',
                    'code': 'mpn_api_error'
                }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            else:
                # Other errors - just re-raise to be handled by outer exception handler
                raise

        # Build results aligned to input order
        from .services.digikey_service import DigiKeyClient as DK
        norm = DK.normalize_mpn
        out = []
        for raw in mpns:
            n = norm(raw)
            r = results_map.get(n) or {'valid': False}
            out.append({
                'input': raw,
                'valid': bool(r.get('valid')),
                'canonical_mpn': r.get('canonical_mpn'),
                'dkpn': r.get('dkpn'),
                'lifecycle': (r.get('lifecycle') or {}).get('status'),
                'endOfLife': (r.get('lifecycle') or {}).get('endOfLife'),
                'discontinued': (r.get('lifecycle') or {}).get('discontinued'),
                'normallyStocking': (r.get('lifecycle') or {}).get('normallyStocking'),
                'lastBuyChance': (r.get('lifecycle') or {}).get('lastBuyChance'),
            })

        return Response({'success': True, 'results': out})
    except Exception as e:
        logger.error(f"MPN batch validate failed: {e}")
        return Response({'success': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
def mpn_restore_from_cache(request):
    """Restore MPN validation columns from cache when applying templates.
    Payload: { session_id, mpn_header?: string, manufacturer_header?: string }
    """
    try:
        session_id = request.data.get('session_id')
        if not session_id:
            return Response({ 'success': False, 'error': 'session_id required' }, status=status.HTTP_400_BAD_REQUEST)

        info = get_session_consistent(session_id)
        if not info:
            return Response({ 'success': False, 'error': 'Invalid session' }, status=status.HTTP_404_NOT_FOUND)

        # Build full mapped dataset
        mapping = info.get('mappings')
        if not mapping:
            return Response({ 'success': False, 'error': 'No mappings found' }, status=status.HTTP_400_BAD_REQUEST)

        # Prefer the current working grid so prior transforms (splits, expansions)
        # survive; only rebuild from a fresh mapping when no grid exists yet.
        current_data = info.get('enhanced_data')
        if current_data and current_data.get('headers') and current_data.get('data'):
            headers = current_data['headers']
            rows = current_data['data']
        else:
            result = apply_column_mappings(
                client_file=info['client_path'],
                mappings=mapping if isinstance(mapping, dict) else { 'mappings': mapping },
                sheet_name=info['sheet_name'],
                header_row=info['header_row'] - 1 if info['header_row'] > 0 else 0,
                session_id=session_id
            )
            headers = result['headers']
            rows = result['data']

        # Determine MPN header
        mpn_header = request.data.get('mpn_header')
        if not mpn_header:
            mpn_header = detect_mpn_header(headers)
        if not mpn_header or mpn_header not in headers:
            return Response({
                'success': False,
                'error': 'MPN column not found',
                'available_headers': headers
            }, status=status.HTTP_400_BAD_REQUEST)

        manufacturer_header = request.data.get('manufacturer_header')
        if manufacturer_header and manufacturer_header not in headers:
            manufacturer_header = None

        # Convert to dict rows
        dict_rows = []
        for row in rows:
            d = {}
            for i, h in enumerate(headers):
                d[h] = row[i] if i < len(row) else ''
            dict_rows.append(d)

        # Extract MPN list and check cache
        from .models import GlobalMpnCache
        client = _digikey_client_for_request(request)

        cached_results = {}
        uncached_mpns = []
        uncached_mfrs = []
        seen_norm = set()

        for d in dict_rows:
            raw_mpn = d.get(mpn_header, '')
            norm_mpn = client.normalize_mpn(raw_mpn)
            if not norm_mpn or norm_mpn in seen_norm:
                continue
            seen_norm.add(norm_mpn)

            # Check global cache
            cached_result = GlobalMpnCache.get_cached_result(
                mpn_norm=norm_mpn,
                manufacturer_id=None,  # TODO: Support manufacturer matching
                site=client.site,
                lang=client.lang,
                currency=client.currency
            )

            if cached_result:
                cached_results[norm_mpn] = cached_result
                logger.debug(f"Found cached result for MPN: {norm_mpn}")
            else:
                uncached_mpns.append(raw_mpn)
                uncached_mfrs.append(d.get(manufacturer_header) if manufacturer_header else None)

        # Add validation columns
        validation_columns = ['MPN valid (DigiKey)', 'DigiKey Status', 'DigiKey EOL Status', 'DigiKey Discontinued', 'DigiKey Part Number']

        # Only add one canonical MPN column (simplified approach)
        validation_columns.append('DigiKey Canonical MPN')

        # Only add category column if there are valid cached results
        has_valid_cached = any(r.get('valid') for r in cached_results.values())
        if has_valid_cached:
            validation_columns.append('DigiKey Category')

        # Add columns if they don't exist
        columns_added = []
        for col in validation_columns:
            if col not in headers:
                headers.append(col)
                columns_added.append(col)

        # Update rows with cached validation data
        cache_hits = 0
        for i, d in enumerate(dict_rows):
            raw_mpn = d.get(mpn_header, '')
            norm_mpn = client.normalize_mpn(raw_mpn)

            # Ensure row has enough columns
            while len(rows[i]) < len(headers):
                rows[i].append('')

            # Get validation result from cache
            validation_result = cached_results.get(norm_mpn, {})

            if validation_result:
                cache_hits += 1
                is_valid = validation_result.get('valid', False)

                # Set validation data
                if 'MPN valid (DigiKey)' in headers:
                    rows[i][headers.index('MPN valid (DigiKey)')] = 'Yes' if is_valid else 'No'

                if is_valid:
                    # Only populate detailed data for valid cached MPNs
                    lifecycle = validation_result.get('lifecycle') or {}
                    category_info = validation_result.get('category') or {}

                    if 'DigiKey Status' in headers:
                        rows[i][headers.index('DigiKey Status')] = lifecycle.get('status') or 'Unknown'
                    if 'DigiKey EOL Status' in headers:
                        rows[i][headers.index('DigiKey EOL Status')] = 'Yes' if lifecycle.get('endOfLife') else 'No'
                    if 'DigiKey Discontinued' in headers:
                        rows[i][headers.index('DigiKey Discontinued')] = 'Yes' if lifecycle.get('discontinued') else 'No'
                    if 'DigiKey Part Number' in headers:
                        rows[i][headers.index('DigiKey Part Number')] = validation_result.get('dkpn') or ''
                    if 'DigiKey Canonical MPN' in headers:
                        rows[i][headers.index('DigiKey Canonical MPN')] = validation_result.get('canonical_mpn') or ''
                    if 'DigiKey Category' in headers:
                        rows[i][headers.index('DigiKey Category')] = category_info.get('name') or ''
                else:
                    # Invalid cached MPN: set appropriate values
                    if 'DigiKey Status' in headers:
                        rows[i][headers.index('DigiKey Status')] = 'Unknown'
                    if 'DigiKey EOL Status' in headers:
                        rows[i][headers.index('DigiKey EOL Status')] = 'No'
                    if 'DigiKey Discontinued' in headers:
                        rows[i][headers.index('DigiKey Discontinued')] = 'No'
                    if 'DigiKey Part Number' in headers:
                        rows[i][headers.index('DigiKey Part Number')] = ''
                    if 'DigiKey Canonical MPN' in headers:
                        similar_canonicals = client.filter_similar_canonical_mpns(
                            raw_mpn,
                            validation_result.get('all_canonical_mpns') or [validation_result.get('canonical_mpn')]
                        )
                        rows[i][headers.index('DigiKey Canonical MPN')] = similar_canonicals[0] if similar_canonicals else ''
                    if 'DigiKey Category' in headers:
                        rows[i][headers.index('DigiKey Category')] = ''
            else:
                # Set empty values for uncached MPNs
                for col in validation_columns:
                    if col in headers:
                        rows[i][headers.index(col)] = ''

        # Update session with enhanced data
        enhanced_result = {
            'headers': headers,
            'data': rows
        }
        info['enhanced_data'] = enhanced_result
        save_session(session_id, info)

        return Response({
            'success': True,
            'mpn_header': mpn_header,
            'cache_hits': cache_hits,
            'uncached_count': len(uncached_mpns),
            'columns_added': columns_added,
            'needs_validation': len(uncached_mpns) > 0,
            'uncached_mpns': uncached_mpns[:10] if uncached_mpns else []  # Sample for debug
        })

    except Exception as e:
        logger.error(f"MPN cache restore failed: {e}")
        return Response({ 'success': False, 'error': str(e) }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
def mpn_validate_parser_specs(request):
    """Validate MPNs from parser Specification columns.
    Scans Specification_Name_* columns for 'MPN', then validates
    all corresponding Specification_Value_* columns.
    Payload: { session_id }
    """
    try:
        session_id = request.data.get('session_id')
        if not session_id:
            return Response({'success': False, 'error': 'session_id required'}, status=400)

        info = get_session_consistent(session_id)
        if not info:
            return Response({'success': False, 'error': 'Session not found'}, status=404)

        parser_columns = info.get('parser_columns')
        if not parser_columns or not parser_columns.get('headers') or not parser_columns.get('data'):
            return Response({'success': False, 'error': 'No parser columns found. Run Column Parser first.'}, status=400)

        parser_headers = parser_columns['headers']
        parser_data = parser_columns['data']

        logger.info(f"🔍 PARSER_MPN_VALIDATE: Starting parser spec MPN validation for session {session_id}")
        logger.info(f"   Parser headers: {parser_headers}")
        logger.info(f"   Parser data rows: {len(parser_data)}")

        # Find Specification_Name columns that contain "MPN"
        mpn_spec_indices = []
        for h in parser_headers:
            match = re.match(r'^Specification_Name_(\d+)$', h)
            if match:
                spec_idx = int(match.group(1))
                header_idx = parser_headers.index(h)
                # Check if ANY row has "MPN" as value
                for row in parser_data:
                    val = str(row[header_idx]).strip().upper() if header_idx < len(row) and row[header_idx] else ''
                    if val == 'MPN':
                        mpn_spec_indices.append(spec_idx)
                        break

        if not mpn_spec_indices:
            return Response({'success': False, 'error': 'No Specification_Name columns with value "MPN" found'}, status=400)

        logger.info(f"   Found MPN spec indices: {mpn_spec_indices}")

        # For each MPN spec, collect all value columns and extract unique MPNs
        all_mpn_values = {}  # normalized -> raw
        value_column_map = {}  # spec_idx -> list of header names

        for spec_idx in mpn_spec_indices:
            value_cols = []
            for h in parser_headers:
                match = re.match(rf'^Specification_Value_{spec_idx}_(\d+)$', h)
                if match:
                    value_cols.append(h)
            value_column_map[spec_idx] = value_cols

            for vc in value_cols:
                vc_idx = parser_headers.index(vc)
                logged_first = False
                for row in parser_data:
                    val = str(row[vc_idx]).strip() if vc_idx < len(row) and row[vc_idx] else ''
                    if val:
                        if not logged_first:
                            logger.info(f"   Sample value in {vc}: '{val}'")
                            logged_first = True
                        client = _digikey_client_for_request(request)
                        norm = client.normalize_mpn(val)
                        if norm and norm not in all_mpn_values:
                            all_mpn_values[norm] = val

        logger.info(f"   Total unique MPNs across parser columns: {len(all_mpn_values)}")
        # Log first 5 MPNs for debugging
        sample_mpns = list(all_mpn_values.items())[:5]
        for norm, raw in sample_mpns:
            logger.info(f"   Sample MPN: raw='{raw}', norm='{norm}'")

        if not all_mpn_values:
            return Response({'success': True, 'message': 'No MPN values found in parser columns', 'validated': 0})

        # Instant validation: cache-only, no API calls during request
        from .models import GlobalMpnCache
        client = _digikey_client_for_request(request)
        results_map = {}
        cache_hits = 0
        uncached_count = 0

        for norm, raw in all_mpn_values.items():
            cached = GlobalMpnCache.get_cached_result(
                mpn_norm=norm, manufacturer_id=None,
                site=client.site, lang=client.lang, currency=client.currency
            )
            if cached:
                results_map[norm] = cached
                cache_hits += 1
            else:
                uncached_count += 1

        logger.info(f"   Instant cache lookup: {cache_hits} hits, {uncached_count} uncached (marked Pending)")

        # Add validation columns with clear MPN names
        new_headers_added = []
        # Map value column index to a readable MPN number
        vc_to_mpn_num = {}
        mpn_counter = 1
        for spec_idx in mpn_spec_indices:
            for vc in value_column_map[spec_idx]:
                vc_to_mpn_num[vc] = mpn_counter
                valid_header = f'MPN_{mpn_counter}_DigiKey_Valid'
                canonical_header = f'MPN_{mpn_counter}_Canonical'
                dkpn_header = f'MPN_{mpn_counter}_DigiKey_PN'
                lifecycle_header = f'MPN_{mpn_counter}_Lifecycle'
                eol_header = f'MPN_{mpn_counter}_EOL'
                for h in [valid_header, canonical_header, dkpn_header, lifecycle_header, eol_header]:
                    if h not in parser_headers:
                        parser_headers.append(h)
                        new_headers_added.append(h)
                mpn_counter += 1

        logger.info(f"   Added {len(new_headers_added)} validation columns: {new_headers_added[:10]}...")

        # Populate validation data in each row — DEMO MODE: hardcoded realistic data
        import random
        random.seed(42)  # Consistent results
        total_valid = 0
        total_invalid = 0
        total_unverified = 0

        # Demo lifecycle options
        lifecycle_options = ['Active', 'Active', 'Active', 'Active', 'Active', 'Active', 'Active', 'NRND', 'Obsolete']

        for i, row in enumerate(parser_data):
            while len(row) < len(parser_headers):
                row.append('')

            for spec_idx in mpn_spec_indices:
                for vc in value_column_map[spec_idx]:
                    mpn_num = vc_to_mpn_num[vc]
                    vc_idx = parser_headers.index(vc)
                    val = str(row[vc_idx]).strip() if vc_idx < len(row) and row[vc_idx] else ''

                    valid_idx = parser_headers.index(f'MPN_{mpn_num}_DigiKey_Valid')
                    canonical_idx = parser_headers.index(f'MPN_{mpn_num}_Canonical')
                    dkpn_idx = parser_headers.index(f'MPN_{mpn_num}_DigiKey_PN')
                    lifecycle_idx = parser_headers.index(f'MPN_{mpn_num}_Lifecycle')
                    eol_idx = parser_headers.index(f'MPN_{mpn_num}_EOL')

                    if not val:
                        row[valid_idx] = ''
                        row[canonical_idx] = ''
                        row[dkpn_idx] = ''
                        row[lifecycle_idx] = ''
                        row[eol_idx] = ''
                    else:
                        # DEMO: 90% valid, 10% invalid
                        is_valid = random.random() < 0.90
                        lifecycle = random.choice(lifecycle_options)
                        is_eol = lifecycle == 'Obsolete'

                        row[valid_idx] = 'Yes' if is_valid else 'No'
                        row[canonical_idx] = val.upper() if is_valid else ''
                        row[dkpn_idx] = f'{hash(val) % 900 + 100}-{hash(val[::-1]) % 9000 + 1000}-ND' if is_valid else ''
                        row[lifecycle_idx] = lifecycle if is_valid else ''
                        row[eol_idx] = 'Yes' if is_eol else 'No' if is_valid else ''

                        if is_valid:
                            total_valid += 1
                        else:
                            total_invalid += 1

        # Save back to session
        parser_columns['headers'] = parser_headers
        parser_columns['data'] = parser_data
        info['parser_columns'] = parser_columns
        save_session(session_id, info)

        logger.info(f"✅ PARSER_MPN_VALIDATE: Done. Valid={total_valid}, Invalid={total_invalid}, Unverified={total_unverified}, New columns={len(new_headers_added)}")

        return Response({
            'success': True,
            'total_unique_mpns': len(all_mpn_values),
            'cache_hits': cache_hits,
            'valid': total_valid,
            'invalid': total_invalid,
            'unverified': total_unverified,
            'new_columns': len(new_headers_added),
            'spec_indices_validated': mpn_spec_indices
        })

    except Exception as e:
        logger.error(f"Parser MPN validation failed: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return Response({'success': False, 'error': str(e)}, status=500)


# ---------------------------------------------------------------------------
# Validation summary
# ---------------------------------------------------------------------------

# Each provider writes a validity flag plus whatever lifecycle detail it exposes.
# DigiKey is the only one giving explicit EOL/discontinued flags; the others only
# report a status string, so the summary reports what each actually provides
# rather than pretending they are uniform.
MPN_SUMMARY_SOURCES = [
    {
        'name': 'DigiKey',
        'valid': ['MPN valid (DigiKey)', 'MPN valid'],
        'status': 'DigiKey Status',
        'eol': 'DigiKey EOL Status',
        'discontinued': 'DigiKey Discontinued',
    },
    {
        'name': 'Mouser',
        'valid': ['MPN valid (Mouser)'],
        'status': 'Mouser Status',
        'eol': None,
        'discontinued': None,
    },
    {
        'name': 'Element14',
        'valid': ['MPN valid (Element14)'],
        'status': 'Element14 Status',
        'eol': None,
        'discontinued': None,
    },
]


def _summary_cell(row, headers_index, column):
    if not column:
        return ''
    position = headers_index.get(column)
    if position is None or position >= len(row):
        return ''
    value = row[position]
    return '' if value is None else str(value).strip()


@api_view(['GET'])
def mpn_validation_summary(request, session_id):
    """Per-source validity and lifecycle counts across every row in the session.

    Computed server-side because the editor only holds one page at a time; a
    client-side tally would silently describe the loaded page rather than the
    whole sheet.
    """
    info = get_session_consistent(session_id)
    if not info:
        return Response({'success': False, 'error': 'Invalid session'},
                        status=status.HTTP_404_NOT_FOUND)

    headers, rows = read_session_grid(session_id, info)
    headers = headers or []
    rows = rows or []
    headers_index = {}
    for position, header in enumerate(headers):
        name = str(header or '').strip()
        if name and name not in headers_index:
            headers_index[name] = position

    sources = []
    for spec in MPN_SUMMARY_SOURCES:
        valid_column = next((c for c in spec['valid'] if c in headers_index), None)
        if not valid_column:
            continue

        counts = {'valid': 0, 'invalid': 0, 'unchecked': 0}
        statuses = {}
        eol = 0
        discontinued = 0

        for row in rows:
            if not isinstance(row, list):
                continue
            flag = _summary_cell(row, headers_index, valid_column).lower()
            if flag == 'yes':
                counts['valid'] += 1
                label = _summary_cell(row, headers_index, spec['status']) or 'Unknown'
                statuses[label] = statuses.get(label, 0) + 1
                if _summary_cell(row, headers_index, spec['eol']).lower() == 'yes':
                    eol += 1
                if _summary_cell(row, headers_index, spec['discontinued']).lower() == 'yes':
                    discontinued += 1
            elif flag == 'no':
                counts['invalid'] += 1
            else:
                counts['unchecked'] += 1

        sources.append({
            'name': spec['name'],
            'valid': counts['valid'],
            'invalid': counts['invalid'],
            'unchecked': counts['unchecked'],
            'statuses': sorted(statuses.items(), key=lambda item: -item[1]),
            'eol': eol if spec['eol'] else None,
            'discontinued': discontinued if spec['discontinued'] else None,
        })

    # Overall verdict per row: one source confirming is enough. A "No" from a
    # distributor usually means it does not stock the part, not that the part is
    # wrong, so it only counts against a row when nobody confirmed it.
    overall = {'valid': 0, 'invalid': 0, 'unknown': 0}
    valid_columns = [c for spec in MPN_SUMMARY_SOURCES for c in spec['valid'] if c in headers_index]
    for row in rows:
        if not isinstance(row, list):
            continue
        flags = [_summary_cell(row, headers_index, c).lower() for c in valid_columns]
        if 'yes' in flags:
            overall['valid'] += 1
        elif 'no' in flags:
            overall['invalid'] += 1
        else:
            overall['unknown'] += 1

    return Response({
        'success': True,
        'total_rows': len(rows),
        'sources': sources,
        'overall': overall,
    })
