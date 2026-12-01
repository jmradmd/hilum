"""Locale packs may change wording, never safety structure; held packs never ship."""
import copy
import functools
import json
import shutil
import subprocess
import sys

import pytest
import yaml
from jsonschema import Draft202012Validator

from hilum.protocol import locales

ER = {"nearest_er_name": "Lakeside Memorial Emergency Department",
      "nearest_er_address": "250 E Superior St, Chicago, IL 60611"}


@pytest.fixture()
def core():
    return locales.load_core()


@pytest.fixture()
def ja_pack():
    return yaml.safe_load((locales.PACKS_DIR / "ja.yaml").read_text(encoding="utf-8"))


def write_pack(tmp_path, pack):
    (tmp_path / f"{pack['locale']}.yaml").write_text(yaml.safe_dump(pack, allow_unicode=True), encoding="utf-8")
    return tmp_path


def approve(pack):
    return {**pack, "review": {"status": "approved", "approved_by": "Test Reviewer, MD", "approved_on": "2026-12-01"}}


def test_english_and_approved_japanese_are_the_enabled_locales(core, ja_pack):
    # Japanese approved by Norio Nakata, MD on 2026-12-01. Every other pack is still held.
    assert locales.enabled_locales(core) == ["en", "ja"]
    assert "ja" not in core["disabled_locales"]
    assert ja_pack["review"] == {**ja_pack["review"], "status": "approved", "approved_by": "Norio Nakata, MD",
                                 "approved_on": "2026-12-01"}
    assert locales.red_flag_terms(core) == core["free_text_screen"]["terms"] + ja_pack["free_text_screen"]["terms"]
    assert locales.locale_red_flag_terms(core) == ja_pack["free_text_screen"]["terms"]


def test_held_packs_are_refused_without_allow_held(core):
    with pytest.raises(locales.LocalePackError, match="held"):
        locales.load_library("fr", core=core)
    assert locales.load_library("ja", core=core)["emergency_number"] == "911"


def test_japanese_draft_keeps_every_safety_structure(core):
    ja = locales.load_library("ja", core=core, allow_held=True)
    assert ja["emergency_number"] == "911"  # used in the United States
    for item_id, item in core["items"].items():
        merged = ja["items"][item_id]
        assert merged["discloses_result"] is False
        for english, translated in zip(item.get("options", []), merged.get("options", [])):
            assert translated["id"] == english["id"]
            assert translated.get("red_flag") == english.get("red_flag")
            assert translated.get("flag_clinician") == english.get("flag_clinician")
    assert ja["ems_summary_card"]["include_imaging_results"] is False
    assert ja["ems_summary_card"]["require_verified_facts"] is True
    assert ja["free_text_screen"]["suppress_negation"] is False
    assert "119" not in json.dumps(ja["items"], ensure_ascii=False)  # Japan's number must not leak in


@pytest.mark.parametrize("mutate, message", [
    (lambda p: p["items"]["sn.emergency_now"].__setitem__("discloses_result", True), "structural"),
    (lambda p: p["items"]["pe.symptom_check"]["options"][0].__setitem__("red_flag", False), "structural"),
    (lambda p: p["items"]["pe.symptom_check"]["options"][0].__setitem__("id", "x"), "differs"),
    (lambda p: p["items"]["pe.symptom_check"]["options"].pop(), "entries"),
    (lambda p: p["items"]["instr.go_to_ed_now"].__setitem__("instruction", "{nearest_er_name}へ"), "slots"),
    (lambda p: p["items"].__setitem__("instr.new", {"instruction": "x"}), "not in the English"),
    (lambda p: p.__setitem__("order_cautions", {}), "not translatable"),
    (lambda p: p.__setitem__("emergency_number", "1-1-9"), "emergency_number"),
    (lambda p: p["free_text_screen"].__setitem__("terms", []), "non-empty"),
])
def test_pack_cannot_change_structure(core, ja_pack, tmp_path, mutate, message):
    mutate(ja_pack)
    packs = write_pack(tmp_path, ja_pack)
    with pytest.raises(locales.LocalePackError, match=message):
        locales.load_library("ja", core=core, allow_held=True, packs_dir=packs)


def test_supported_locale_without_approval_fails_closed(core, ja_pack, tmp_path):
    ja_pack["review"] = {**ja_pack["review"], "status": "draft_pending_clinical_review", "approved_by": None}
    packs = write_pack(tmp_path, ja_pack)
    enabled = {**core, "supported_locales": ["en", "ja"]}
    with pytest.raises(locales.LocalePackError, match="not approved"):
        locales.check_enabled_locales(enabled, packs_dir=packs)


def test_approved_enabled_pack_widens_red_flag_screen(core, ja_pack, tmp_path):
    packs = write_pack(tmp_path, approve(ja_pack))
    enabled = {**core, "supported_locales": ["en", "ja"]}
    terms = locales.red_flag_terms(enabled, packs_dir=packs)
    assert terms[:34] == core["free_text_screen"]["terms"]
    assert "胸が痛" in terms and "息苦し" in terms


def test_relay_screen_and_instruction_check(core, ja_pack, tmp_path, monkeypatch):
    from hilum.relay import policy
    from hilum.relay.errors import RelayError

    english = {"item_id": "instr.go_to_ed_now", "slots": ER, "locale": "en", "discloses_result": False,
               "rendered_text": core["items"]["instr.go_to_ed_now"]["instruction"].format(**ER)}
    policy.instruction_check(english)
    with pytest.raises(RelayError):  # ja is held, so a Japanese instruction is refused
        policy.instruction_check({**english, "locale": "ja"})

    packs = write_pack(tmp_path, approve(ja_pack))
    enabled = {**core, "supported_locales": ["en", "ja"]}
    items = {loc: lib["items"] for loc, lib in locales.check_enabled_locales(enabled, packs_dir=packs).items()}
    japanese = {**english, "locale": "ja",
                "rendered_text": items["ja"]["instr.go_to_ed_now"]["instruction"].format(**ER)}
    policy.instruction_check(japanese, items)
    with pytest.raises(RelayError):  # English text cannot be sent under a Japanese locale tag
        policy.instruction_check({**english, "locale": "ja"}, items)

    assert policy.screen("I have chest pain") == ["chest pain"]
    monkeypatch.setattr(policy, "RED_FLAG_TERMS", locales.red_flag_terms(enabled, packs_dir=packs))
    assert "胸が痛" in policy.screen("さっきから胸が痛いです")


def test_gateway_screen_uses_enabled_locale_terms(monkeypatch):
    from hilum.agents.patient import gateway

    library = gateway.load_question_library()
    # Japanese is enabled, so the live gateway screen already catches it.
    assert "胸が痛" in gateway.LOCALE_RED_FLAG_TERMS
    assert gateway.screen_free_text("胸が痛い", library) == ["胸が痛"]
    monkeypatch.setattr(gateway, "LOCALE_RED_FLAG_TERMS", ("胸が痛", "息苦し"))
    assert gateway.screen_free_text("ＭＵＮＥ　胸が痛い。息苦しい", library) == ["胸が痛", "息苦し"]


def test_schema_accepts_locale_tags_only(repo_root):
    schema = json.loads((repo_root / "hilum/protocol/v1/thread-message.schema.json").read_text())
    locale = next(v["properties"]["locale"] for v in _walk(schema)
                  if isinstance(v, dict) and "locale" in v.get("properties", {}))
    check = Draft202012Validator(locale)
    for tag in ("en", "ja", "es", "ja-JP"):
        assert check.is_valid(tag)
    for tag in ("", "JA", "日本語", "ja_JP", 1):
        assert not check.is_valid(tag)


def _walk(node):
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def test_generated_strings_ship_only_enabled_packs(repo_root):
    text = (repo_root / "apps/shared/clinical-strings.ts").read_text(encoding="utf-8")
    assert '"ja": {' in text and "胸が痛" in text  # approved Japanese ships
    for held in ("poitrine", "가슴", "tosiendo sangre", "เจ็บหน้าอก", "الصدر"):  # held drafts do not
        assert held not in text, held
    result = subprocess.run([sys.executable, "config/generate_clinical_strings.py", "--check"],
                            cwd=repo_root, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout


def test_emergency_numbers_follow_the_locale(core, ja_pack, tmp_path):
    assert locales.emergency_numbers(core) == {"en": "911", "ja": "911"}
    packs = write_pack(tmp_path, approve(ja_pack))
    enabled = {**core, "supported_locales": ["en", "ja"]}
    assert locales.emergency_numbers(enabled, packs_dir=packs) == {"en": "911", "ja": "911"}


@pytest.mark.parametrize("mutate, message", [
    # Japan's 119 in a pack used in the United States is a mistranslation, not a wording choice.
    (lambda p: p["items"]["notice.thread_closed"].__setitem__("text", "緊急の場合は119番に電話してください。"), "mentions 119"),
    (lambda p: p["items"]["sn.emergency_now"].__setitem__("button_label", "救急に電話する"), "must name emergency number 911"),
    (lambda p: p["items"]["sn.emergency_now"].__setitem__("title", "今すぐ電話してください"), "must name emergency number 911"),
])
def test_pack_copy_must_use_its_own_emergency_number(core, ja_pack, tmp_path, mutate, message):
    mutate(ja_pack)
    with pytest.raises(locales.LocalePackError, match=message):
        locales.load_library("ja", core=core, allow_held=True, packs_dir=write_pack(tmp_path, ja_pack))


def test_generated_strings_export_institution_emergency_number(repo_root):
    text = (repo_root / "apps/shared/clinical-strings.ts").read_text(encoding="utf-8")
    assert 'export const EMERGENCY_NUMBER = "911";' in text
    assert locales.institution_emergency_number() == "911"


def test_enabled_pack_must_match_institution_emergency_number(core, ja_pack, tmp_path):
    packs = write_pack(tmp_path, approve(ja_pack))
    enabled = {**core, "supported_locales": ["en", "ja"]}
    assert locales.check_institution_emergency_number(enabled, packs_dir=packs) == "911"
    elsewhere = tmp_path / "institution.yaml"
    elsewhere.write_text("emergency_number: '119'\n")
    with pytest.raises(locales.LocalePackError, match="differs from institution 119"):
        locales.check_institution_emergency_number(enabled, packs_dir=packs, institution_path=elsewhere)


def test_ems_card_content_stays_english_for_the_911_dispatcher(core, ja_pack, tmp_path):
    ja = locales.load_library("ja", core=core, allow_held=True)
    assert ja["ems_summary_card"]["field_templates"] == core["ems_summary_card"]["field_templates"]
    assert ja["ems_summary_card"]["button_label"] != core["ems_summary_card"]["button_label"]
    ja_pack["ems_summary_card"]["field_templates"] = {"care_team_alert_receipt": "担当医療チームに通知済み"}
    with pytest.raises(locales.LocalePackError, match="stays English"):
        locales.load_library("ja", core=core, allow_held=True, packs_dir=write_pack(tmp_path, ja_pack))


def _never_called(_text):
    raise AssertionError("model must not be called")


async def test_companion_makes_no_model_call_for_japanese_input():
    from hilum.agents.patient import companion

    result = await companion.respond("駐車場はどこですか？", demo_mode="live", model_caller=_never_called)
    assert result.llm_calls == 0 and result.guarded and not result.red_flag_triggered
    assert result.reply == companion.SAFE_FALLBACKS["unsupported_language"]
    assert "911" in result.reply and "119" not in result.reply
    assert "will contact you" not in result.reply  # companion text is not forwarded, so promise nothing


async def test_japanese_red_flag_still_wins_when_the_pack_is_enabled(monkeypatch):
    from hilum.agents.patient import companion, gateway

    monkeypatch.setattr(gateway, "LOCALE_RED_FLAG_TERMS", ("胸が痛",))
    result = await companion.respond("胸が痛いです", demo_mode="live", model_caller=_never_called)
    assert result.red_flag_triggered and result.circuit_breaker_open and result.llm_calls == 0


async def test_companion_discards_a_non_latin_model_reply():
    from hilum.agents.patient import companion

    async def answers_in_japanese(_text):
        return "検査では血栓が見つかりました。"  # a result disclosure the English guards cannot see

    result = await companion.respond("Where do I park?", demo_mode="live", model_caller=answers_in_japanese)
    assert result.llm_calls == 1 and result.guarded
    assert "血栓" not in result.reply
    assert companion.is_safe_reply("Please arrive at the café entrance fifteen minutes early.")
    assert not companion.is_safe_reply("駐車場は正面入口の横にあります。")


JA_RED_FLAG_PHRASES = [
    "胸が痛くて眠れません", "昨日から胸が痛む", "胸が痛かったです", "息苦しくて歩けない", "息苦しいです",
    "さっき血を吐いた", "気を失った", "気を失いそう", "意識が遠のく感じ", "脈が速くて怖い",
    "胸が重くて苦しい", "胸が苦しくなる", "息ができなくなった",
]


@pytest.mark.parametrize("phrase", JA_RED_FLAG_PHRASES)
def test_japanese_terms_catch_conjugated_forms(phrase):
    # Terms are stems ("胸が痛"), so every conjugation matches. A dictionary form ("胸が痛い") would not.
    from hilum.agents.patient import gateway

    ja = locales.load_library("ja", allow_held=True)
    library = gateway.load_question_library()
    matched = [t for t in ja["free_text_screen"]["terms"]
               if gateway.normalize_for_screen(t) in gateway.normalize_for_screen(phrase)]
    assert matched, f"{phrase} is not caught by the Japanese red-flag terms"
    assert library  # the English library still loads beside the pack


@pytest.mark.parametrize("text, expected", [
    ("家族の送迎がなくて行けません", ["transport", "language"]),
    ("車いすが必要です", ["mobility", "language"]),
    ("子どもを預ける人がいない", ["caregiving", "language"]),
    ("造影剤が不安です", ["contrast_worry", "language"]),
    ("明日は何時に行けばいいですか", ["language"]),
    ("Can someone give me a ride?", ["transport"]),
    ("¿Dónde está el estacionamiento?", []),  # Latin script: not flagged by this rule
])
def test_navigator_finds_japanese_barriers(text, expected):
    from hilum.agents.navigator import advocate

    assert advocate.analyze(text)["barriers"] == expected


def test_navigator_japanese_red_flag_still_wins(monkeypatch):
    from hilum.agents.navigator import advocate
    from hilum.agents.patient import gateway

    monkeypatch.setattr(gateway, "LOCALE_RED_FLAG_TERMS", ("胸が痛",))
    assert advocate.analyze("胸が痛くて、送迎もありません") == {"possible_red_flag": True}


def test_design_b_japanese_free_text_asks_for_an_interpreter_not_a_translation():
    from hilum.agents.navigator import advocate

    result = advocate.analyze("駐車場について聞きたいです")
    assert "language" in result["proposal"]["barriers"]
    assert "qualified medical interpreter" in result["proposal"]["details"]["language"]
    assert "No machine translation" in result["proposal"]["details"]["language"]
    assert all(not advocate.has_non_latin_letters(v) for v in result["proposal"]["details"].values())


# ---------------------------------------------------------------------------------------------
# Eleven more draft languages (held until clinical review), 2026-12-01.
# ---------------------------------------------------------------------------------------------
ALL_PACKS = ["ja", "es", "zh-Hans", "pt-BR", "fr", "de", "it", "ko", "sw", "vi", "th", "id", "ar"]

# Phrases a patient might type, including inflected and unaccented spellings.
RED_FLAG_SAMPLES = {
    "es": ["Tengo un dolor fuerte en el pecho", "no puedo respirar bien", "me estoy ahogando", "estuve tosiendo sangre",
           "me desmaye", "estoy muy mareada", "corazon acelerado"],
    "zh-Hans": ["我胸口很痛", "我喘不过气来", "刚才咳血了", "我晕倒了", "心跳加速很难受"],
    "pt-BR": ["Estou com uma dor forte no peito", "nao consigo respirar direito", "tossi sangue hoje", "eu desmaiei",
              "coracao disparado"],
    "fr": ["J'ai très mal à la poitrine", "je n'arrive pas à respirer", "j'ai craché du sang", "je me suis evanouie",
           "mon coeur qui bat trop vite"],
    "de": ["Ich habe starke Schmerzen in der Brust", "Ich bekomme keine Luft", "Ich habe Blut gehustet",
           "Ich bin ohnmaechtig geworden", "Ich bin ohnmächtig geworden", "Herzrasen seit heute"],
    "it": ["Ho un forte dolore al petto", "non riesco a respirare", "ho tossito sangue", "sono svenuta", "ho le palpitazioni"],
    "ko": ["가슴이 너무 아파요", "숨이 차요", "피를 토했어요", "기절했어요", "심장이 두근거려요"],
    "sw": ["Nina maumivu makali ya kifua", "siwezi kupumua", "nimekohoa damu", "nilizimia jana", "moyo unaenda kasi sana"],
    "vi": ["Tôi bị đau ngực", "toi bi dau nguc", "tôi khó thở quá", "toi kho tho qua", "tôi ho ra máu", "tôi bị ngất xỉu",
           "tim dap nhanh"],
    "th": ["ฉันเจ็บหน้าอกมาก", "หายใจไม่ออก", "ไอเป็นเลือด", "เมื่อกี้เป็นลม", "ใจสั่นมาก"],
    "id": ["Dada saya sakit sekali", "saya sesak napas", "saya batuk darah", "tadi saya pingsan", "jantung berdebar"],
    "ar": ["عندي ألم في الصدر", "عندي الم في الصدر", "لا أستطيع التنفس", "أسعل دم", "أغمي علي", "عندي خفقان"],
}

ENGLISH_EVERYDAY = [
    "Where do I park?", "What time should I arrive for my appointment?", "Can my daughter come with me?",
    "I have a question about my bill", "Is there a wheelchair at the entrance?", "Do I need to stop eating before the scan?",
    "Thank you, see you tomorrow", "Please call me back after 5 pm", "How long will the ultrasound take?",
    "I am running late because of traffic", "My insurance card is at home", "Can I bring my medication list?",
]


@functools.lru_cache(maxsize=None)
def _cached_pack(locale):
    return locales.load_pack(locale, allow_held=True)


def _pack(locale):
    return copy.deepcopy(_cached_pack(locale))


def _matches(terms, text):
    folded = locales.normalize_for_screen(text)
    return [t for t in terms if locales.normalize_for_screen(t) in folded]


def _everyday(library):
    """Patient-facing strings of a pack that do not describe symptoms."""
    items = library["items"]
    return [*library["patient_ui"].values(), items["status.scan_complete"]["text"],
            items["notice.handoff_human"]["text"], items["notice.thread_closed"]["text"],
            items["screen.contrast_allergy"]["prompt"], *library["companion_banners"].values()]


@pytest.mark.parametrize("locale", [loc for loc in ALL_PACKS if loc != "ja"])
def test_every_draft_pack_is_complete_held_and_dials_911(core, locale):
    pack = _pack(locale)
    library = locales.load_library(locale, core=core, allow_held=True)
    assert pack["review"]["status"] == "draft_pending_clinical_review"
    assert locale in core["disabled_locales"] and locale not in core["supported_locales"]
    assert locales.untranslated(core, pack) == []
    assert library["emergency_number"] == "911"
    assert "911" in library["items"]["sn.emergency_now"]["title"]
    assert library["ems_summary_card"]["field_templates"] == core["ems_summary_card"]["field_templates"]


@pytest.mark.parametrize("locale, phrase", [(loc, p) for loc, phrases in RED_FLAG_SAMPLES.items() for p in phrases])
def test_red_flag_phrases_are_caught_in_every_language(locale, phrase):
    assert _matches(_pack(locale)["free_text_screen"]["terms"], phrase), f"{locale}: {phrase}"


def test_no_draft_term_fires_on_everyday_english_or_any_pack_everyday_text(core):
    everyday = list(ENGLISH_EVERYDAY) + [v for v in core["patient_ui"].values()]
    for other in ALL_PACKS:
        everyday += _everyday(locales.load_library(other, core=core, allow_held=True))
    hits = {}
    for locale in ALL_PACKS:
        for text in everyday:
            found = _matches(_pack(locale)["free_text_screen"]["terms"], text)
            if found:
                hits.setdefault(locale, []).append((text, found))
    assert not hits, hits


def test_folding_is_identical_on_gateway_relay_and_locale_checks(monkeypatch):
    from hilum.agents.patient import gateway
    from hilum.relay import policy

    terms = [t for loc in ALL_PACKS for t in _pack(loc)["free_text_screen"]["terms"]]
    monkeypatch.setattr(gateway, "LOCALE_RED_FLAG_TERMS", tuple(terms))
    monkeypatch.setattr(policy, "RED_FLAG_TERMS", list(dict.fromkeys(policy.RED_FLAG_TERMS + terms)))
    library = gateway.load_question_library()
    for phrases in RED_FLAG_SAMPLES.values():
        for phrase in phrases:
            assert gateway.screen_free_text(phrase, library), phrase
            assert policy.screen(phrase), phrase


def test_accents_do_not_decide_a_match():
    assert locales.normalize_for_screen("Coração Disparado") == locales.normalize_for_screen("coracao disparado")
    assert locales.normalize_for_screen("ألم") == locales.normalize_for_screen("الم")
    assert locales.normalize_for_screen("khó thở") == locales.normalize_for_screen("kho tho")


@pytest.mark.parametrize("term", ["sang", "dor", "luft", "ngat"])
def test_short_latin_terms_are_refused(core, ja_pack, tmp_path, term):
    ja_pack["free_text_screen"]["terms"].append(term)
    with pytest.raises(locales.LocalePackError, match="too short"):
        locales.load_library("ja", core=core, allow_held=True, packs_dir=write_pack(tmp_path, ja_pack))


def test_enabling_requires_a_complete_translation(core, ja_pack, tmp_path):
    del ja_pack["patient_ui"]["send_response"]
    packs = write_pack(tmp_path, approve(ja_pack))
    with pytest.raises(locales.LocalePackError, match="untranslated patient copy: patient_ui.send_response"):
        locales.check_enabled_locales({**core, "supported_locales": ["en", "ja"]}, packs_dir=packs)


def test_all_packs_can_be_enabled_together_once_approved(core, tmp_path):
    for locale in ALL_PACKS:
        write_pack(tmp_path, approve(_pack(locale)))
    enabled = {**core, "supported_locales": ["en", *ALL_PACKS]}
    assert set(locales.check_enabled_locales(enabled, packs_dir=tmp_path)) == {"en", *ALL_PACKS}
    assert locales.check_institution_emergency_number(enabled, packs_dir=tmp_path) == "911"
    assert len(locales.red_flag_terms(enabled, packs_dir=tmp_path)) > 300


# Design decision B: the phone's language travels with free text.
def test_free_text_carries_the_patients_language(core):
    from hilum.agents.patient import gateway
    from hilum.relay.validator import validate

    library = gateway.load_question_library()
    [french] = gateway.prepare_submissions(library, kind="symptom_report", text="J'ai une question", matches=[],
                                           item_id=None, selected=[], base_key="k-0123456789abcdef", locale="fr")
    assert french.body["locale"] == "fr"
    [english] = gateway.prepare_submissions(library, kind="symptom_report", text="A question", matches=[],
                                            item_id=None, selected=[], base_key="k-0123456789abcdef", locale="en")
    assert "locale" not in english.body
    with pytest.raises(ValueError):
        gateway.prepare_submissions(library, kind="symptom_report", text="x", matches=[], item_id=None, selected=[],
                                    base_key="k", locale="français")
    schema = Draft202012Validator(json.loads((locales.ROOT / "hilum/protocol/v1/thread-message.schema.json")
                                             .read_text())["$defs"]["symptom_report"])
    assert schema.is_valid(french.body)
    assert not schema.is_valid({**french.body, "locale": "FR"})
    assert validate  # the relay validator imports with the updated schema


async def test_companion_makes_no_model_call_for_a_latin_script_language_choice():
    from hilum.agents.patient import companion

    result = await companion.respond("Où puis-je me garer ?", demo_mode="live", model_caller=_never_called, locale="fr")
    assert result.llm_calls == 0 and result.reply == companion.SAFE_FALLBACKS["unsupported_language"]


def test_navigator_asks_for_an_interpreter_for_latin_script_languages():
    from hilum.agents.navigator import advocate

    assert "language" in advocate.analyze("Onde posso estacionar?", locale="pt-BR")["barriers"]
    assert "language" not in advocate.analyze("Where can I park?", locale="en")["barriers"]


def test_spanish_keeps_the_original_authors_terms_and_hold(core):
    # The original project held Spanish pending a qualified translator (ruling 6) and listed 13 terms.
    assert core["disabled_locales"]["es"] == "held_pending_qualified_translator_ruling_6"
    assert set(core["free_text_screen"]["held_es_terms"]) <= set(_pack("es")["free_text_screen"]["terms"])
