"""Locale packs for the clinical question library (pure data: no network, no LLM).

The English library ``config/question-library/core.v1.yaml`` stays the single source
of structure: item ids, option ids, ``red_flag`` / ``flag_clinician`` flags and
``discloses_result``. A locale pack in ``config/question-library/locales/<tag>.yaml``
may replace only human-readable strings, and it must keep every ``{slot}`` of the
English template. A pack can therefore change wording, never safety behaviour.

A locale is served only when it is listed in ``supported_locales`` of the core
library AND its pack carries a completed clinical review (``review.status: approved``
with ``approved_by`` and ``approved_on``). Everything else is held and is loaded only
for tests or translation review with ``allow_held=True``.

Red-flag free-text screening is the one place where packs widen behaviour: the
screen matches the union of the English terms and every *enabled* pack's terms,
because a patient may type in any language the institution serves.
"""

from __future__ import annotations

import re
import string
import unicodedata
from copy import deepcopy
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
LIBRARY_DIR = ROOT / "config/question-library"
CORE_PATH = LIBRARY_DIR / "core.v1.yaml"
PACKS_DIR = LIBRARY_DIR / "locales"
INSTITUTION_PATH = ROOT / "config/institution.yaml"
BASE_LOCALE = "en"
# The English copy in core.v1.yaml spells this number out in its text (for example "Call 911 now").
BASE_EMERGENCY_NUMBER = "911"
# Emergency numbers a translation may wrongly carry over from another country.
KNOWN_EMERGENCY_NUMBERS = ("911", "119", "112", "999", "000", "110")
# Items whose wording must name the pack's own emergency number.
EMERGENCY_TEXT_FIELDS = (("sn.emergency_now", "title"), ("sn.emergency_now", "button_label"))
LOCALE_TAG = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")

# Top-level library sections a pack may translate. Structural and clinician-side
# sections (record templates, order cautions, receipt template) stay English until
# the clinician surface is localized in a later step.
TRANSLATABLE = (
    "items",
    "free_text_screen",
    "ems_summary_card",
    "companion_banners",
    "patient_ui",
    "regulatory_notice",
    "synthetic_badge",
    "replay_badge",
    "chaos_offline_badge",
)
# Lists whose whole content a pack replaces instead of matching element by element.
REPLACEABLE_LISTS = {("free_text_screen", "terms")}
PACK_META = {"locale", "base_library", "base_version", "emergency_number", "review"}
# Text read by English-speaking US staff, never by the patient: it must stay English.
# The EMS card is shown or read aloud to the 911 dispatcher.
ENGLISH_ONLY_PATHS = {("ems_summary_card", "field_templates")}
APPROVED = "approved"


# Shortest red-flag term after normalization. Latin-script terms need more letters because
# every enabled pack's terms screen every patient's text, whatever language it is in.
MIN_TERM_CHARS_LATIN = 5
MIN_TERM_CHARS_OTHER = 2


def normalize_for_screen(text: str) -> str:
    """Red-flag screen normalization shared by the patient gateway and the locale checks.

    NFKC, lowercase, then NFKD and removal of combining marks, so accents, Vietnamese tones,
    Arabic hamza and harakat, and Thai vowel marks do not decide a match ("coracao" matches
    "coração"). Apostrophes and soft hyphens are dropped, punctuation and spaces removed.
    The relay (hilum/relay/policy.py) and the phone (apps/patient/src/safety.ts) do the same.
    """
    text = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text).lower())
    text = "".join(char for char in text if not unicodedata.category(char).startswith("M"))
    text = text.translate(str.maketrans("", "", "'‘’ʼ\u00ad"))
    text = "".join(" " if unicodedata.category(char).startswith("P") else char for char in text)
    return "".join(text.split())


def _is_latin(text: str) -> bool:
    return all(not ch.isalpha() or unicodedata.name(ch, "").startswith("LATIN ") for ch in text)


class LocalePackError(ValueError):
    """A locale pack is missing, held, or does not match the core library."""


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_core(path: Path = CORE_PATH) -> dict:
    return _read(path)


def slot_names(template: str) -> set:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


def _overlay(base, pack, path, errors):
    """Return ``base`` with pack strings applied; record every structural mismatch."""
    where = ".".join(map(str, path)) or "<root>"
    if tuple(path) in ENGLISH_ONLY_PATHS:
        errors.append(f"{where}: stays English for US staff and cannot be translated")
        return base
    if isinstance(base, str):
        if not isinstance(pack, str) or not pack.strip():
            errors.append(f"{where}: expected non-empty text")
            return base
        if slot_names(pack) != slot_names(base):
            errors.append(f"{where}: slots {sorted(slot_names(pack))} differ from English {sorted(slot_names(base))}")
        return pack
    if isinstance(base, dict):
        if not isinstance(pack, dict):
            errors.append(f"{where}: expected a mapping")
            return base
        merged = deepcopy(base)
        for key, value in pack.items():
            if key not in base:
                errors.append(f"{where}.{key}: not in the English library")
            elif key == "id":
                if value != base["id"]:
                    errors.append(f"{where}.id: {value!r} differs from English {base['id']!r}")
            else:
                merged[key] = _overlay(base[key], value, (*path, key), errors)
        return merged
    if isinstance(base, list):
        if tuple(path) in REPLACEABLE_LISTS:
            if not isinstance(pack, list) or not pack or not all(isinstance(t, str) and t.strip() for t in pack):
                errors.append(f"{where}: expected a non-empty list of text")
                return base
            if len(set(pack)) != len(pack):
                errors.append(f"{where}: duplicate entries")
            return list(pack)
        if not isinstance(pack, list) or len(pack) != len(base):
            errors.append(f"{where}: expected {len(base)} entries in English order")
            return base
        return [_overlay(b, p, (*path, i), errors) for i, (b, p) in enumerate(zip(base, pack))]
    # Booleans, numbers and nulls are structure. A pack may never set them.
    errors.append(f"{where}: {type(base).__name__} values are structural and cannot be translated")
    return base


def validate_pack(core: dict, pack: dict, locale: str) -> list:
    errors = []
    if not isinstance(pack, dict):
        return [f"{locale}: pack is not a mapping"]
    if pack.get("locale") != locale:
        errors.append(f"locale: expected {locale!r}")
    if pack.get("base_library") != core["library_id"] or pack.get("base_version") != core["version"]:
        errors.append("base_library/base_version: pack was written for a different core library")
    number = pack.get("emergency_number")
    if not isinstance(number, str) or not re.fullmatch(r"[0-9]{3}", number):
        errors.append("emergency_number: expected a 3-digit string such as '911'")
    review = pack.get("review")
    if not isinstance(review, dict) or not isinstance(review.get("status"), str):
        errors.append("review.status: required")
    for key in pack:
        if key not in PACK_META and key not in TRANSLATABLE:
            errors.append(f"{key}: section is not translatable")
    if isinstance(number, str):
        errors.extend(_emergency_number_errors(pack, number))
    terms = (pack.get("free_text_screen") or {}).get("terms") or []
    for term in terms if isinstance(terms, list) else []:
        if not isinstance(term, str):
            continue
        folded = normalize_for_screen(term)
        shortest = MIN_TERM_CHARS_LATIN if _is_latin(folded) else MIN_TERM_CHARS_OTHER
        if len(folded) < shortest:
            errors.append(f"free_text_screen.terms: {term!r} is too short to screen every patient's text safely")
    return errors


# Patient-facing copy every enabled pack must translate (English would otherwise show through).
COPY_SECTIONS = ("items", "companion_banners", "patient_ui")
COPY_SCALARS = ("regulatory_notice", "synthetic_badge", "replay_badge", "chaos_offline_badge")


def untranslated(core: dict, pack: dict) -> list:
    """Paths of English copy that the pack leaves untranslated."""
    missing = []

    def walk(base, over, path):
        if isinstance(base, str):
            if path[-1] != "id" and not isinstance(over, str):
                missing.append(".".join(map(str, path)))
        elif isinstance(base, dict):
            for key, value in base.items():
                walk(value, over.get(key) if isinstance(over, dict) else None, (*path, key))
        elif isinstance(base, list) and all(isinstance(entry, dict) for entry in base):
            for index, value in enumerate(base):
                other = over[index] if isinstance(over, list) and index < len(over) else None
                walk(value, other, (*path, index))

    for section in COPY_SECTIONS:
        walk(core.get(section, {}), pack.get(section), (section,))
    for key in COPY_SCALARS:
        if not isinstance(pack.get(key), str):
            missing.append(key)
    if not isinstance((pack.get("ems_summary_card") or {}).get("button_label"), str):
        missing.append("ems_summary_card.button_label")
    if not (pack.get("free_text_screen") or {}).get("terms"):
        missing.append("free_text_screen.terms")
    return missing


def _strings(node, path=()):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, (*path, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _strings(value, (*path, index))


def _emergency_number_errors(pack, number):
    """Catch copy that tells a patient to dial another country's emergency number."""
    errors = []
    items = pack.get("items") or {}
    for item_id, field in EMERGENCY_TEXT_FIELDS:
        text = (items.get(item_id) or {}).get(field)
        if isinstance(text, str) and number not in text:
            errors.append(f"items.{item_id}.{field}: must name emergency number {number}")
    foreign = set(KNOWN_EMERGENCY_NUMBERS) - {number}
    for path, text in _strings({k: pack[k] for k in TRANSLATABLE if k in pack}):
        if path[:2] == ("free_text_screen", "terms"):
            continue
        for other in foreign:
            if re.search(rf"(?<![0-9]){other}(?![0-9])", text):
                errors.append(f"{'.'.join(map(str, path))}: mentions {other}, expected {number}")
    return errors


def is_approved(pack: dict) -> bool:
    review = pack.get("review") or {}
    return review.get("status") == APPROVED and bool(review.get("approved_by")) and bool(review.get("approved_on"))


def enabled_locales(core: dict | None = None) -> list:
    core = load_core() if core is None else core
    return list(core.get("supported_locales", [BASE_LOCALE]))


def load_pack(locale: str, *, core: dict | None = None, allow_held: bool = False,
              packs_dir: Path = PACKS_DIR) -> dict:
    """Return the validated raw pack for ``locale``."""
    core = load_core() if core is None else core
    if not LOCALE_TAG.fullmatch(locale) or locale == BASE_LOCALE:
        raise LocalePackError(f"{locale!r} has no locale pack")
    path = packs_dir / f"{locale}.yaml"
    if not path.is_file():
        raise LocalePackError(f"{locale}: missing {path.name}")
    pack = _read(path)
    errors = validate_pack(core, pack, locale)
    if errors:
        raise LocalePackError(f"{locale}: " + "; ".join(errors))
    if not allow_held:
        if locale not in enabled_locales(core):
            raise LocalePackError(f"{locale}: held, not in supported_locales")
        if not is_approved(pack):
            raise LocalePackError(f"{locale}: listed as supported but clinical review is not approved")
        missing = untranslated(core, pack)
        if missing:
            raise LocalePackError(f"{locale}: untranslated patient copy: {', '.join(missing[:5])}")
    return pack


def load_library(locale: str = BASE_LOCALE, *, core: dict | None = None, allow_held: bool = False,
                 packs_dir: Path = PACKS_DIR) -> dict:
    """Return the full library with ``locale`` strings applied over the English structure."""
    core = load_core() if core is None else core
    if locale == BASE_LOCALE:
        return deepcopy(core)
    pack = load_pack(locale, core=core, allow_held=allow_held, packs_dir=packs_dir)
    errors = []
    merged = deepcopy(core)
    for section in TRANSLATABLE:
        if section in pack:
            if section not in core:
                errors.append(f"{section}: not in the English library")
                continue
            merged[section] = _overlay(core[section], pack[section], (section,), errors)
    if errors:
        raise LocalePackError(f"{locale}: " + "; ".join(errors))
    merged["locale"] = locale
    merged["emergency_number"] = pack["emergency_number"]
    return merged


def emergency_numbers(core: dict | None = None, *, packs_dir: Path = PACKS_DIR) -> dict:
    """``{locale: emergency number}`` for every enabled locale."""
    core = load_core() if core is None else core
    return {loc: lib.get("emergency_number", BASE_EMERGENCY_NUMBER)
            for loc, lib in check_enabled_locales(core, packs_dir=packs_dir).items()}


def institution_emergency_number(path: Path = INSTITUTION_PATH) -> str:
    """The number the patient phone dials: set by where the facility is, not by language.

    The app is used in the United States, so this is 911 for every language. Every
    enabled non-English pack must name this same number in its copy.
    """
    number = str(_read(path)["emergency_number"])
    if not re.fullmatch(r"[0-9]{3}", number):
        raise LocalePackError("institution emergency_number: expected a 3-digit string")
    return number


def check_institution_emergency_number(core: dict | None = None, *, packs_dir: Path = PACKS_DIR,
                                       institution_path: Path = INSTITUTION_PATH) -> str:
    number = institution_emergency_number(institution_path)
    for locale, pack_number in emergency_numbers(core, packs_dir=packs_dir).items():
        if locale != BASE_LOCALE and pack_number != number:
            raise LocalePackError(f"{locale}: emergency_number {pack_number} differs from institution {number}")
    return number


def check_enabled_locales(core: dict | None = None, *, packs_dir: Path = PACKS_DIR) -> dict:
    """Load every enabled locale or fail closed. Returns ``{locale: library}``."""
    core = load_core() if core is None else core
    locales = enabled_locales(core)
    if BASE_LOCALE not in locales:
        raise LocalePackError("supported_locales must include 'en'")
    return {loc: load_library(loc, core=core, packs_dir=packs_dir) for loc in locales}


def locale_red_flag_terms(core: dict | None = None, *, packs_dir: Path = PACKS_DIR) -> list:
    """Red-flag terms of every enabled non-English pack, without duplicates."""
    core = load_core() if core is None else core
    terms = []
    for locale, library in check_enabled_locales(core, packs_dir=packs_dir).items():
        if locale != BASE_LOCALE:
            terms.extend(library["free_text_screen"]["terms"])
    return list(dict.fromkeys(terms))


def red_flag_terms(core: dict | None = None, *, packs_dir: Path = PACKS_DIR) -> list:
    """English terms followed by every enabled pack's terms, without duplicates."""
    core = load_core() if core is None else core
    english = list(core["free_text_screen"]["terms"])
    return list(dict.fromkeys(english + locale_red_flag_terms(core, packs_dir=packs_dir)))
