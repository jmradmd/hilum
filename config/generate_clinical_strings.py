#!/usr/bin/env python3
"""Render the signed clinical library as an importable TypeScript constant."""

import argparse
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hilum.protocol import locales  # noqa: E402
SOURCE = ROOT / "config/question-library/core.v1.yaml"
OUTPUT = ROOT / "apps/shared/clinical-strings.ts"

EXPORTS = {
    "PE_SYMPTOM_CHECK": 'items["pe.symptom_check"]',
    "SN_EMERGENCY_NOW": 'items["sn.emergency_now"]',
    "EMS_SUMMARY_CARD": "ems_summary_card",
    "COMPANION_BANNERS": "companion_banners",
    "PATIENT_UI": "patient_ui",
    "RECORD_MATCH_TEMPLATES": "record_match_templates",
    "ORDER_CAUTIONS": "order_cautions",
    "JOINT_COMMISSION_REPORT_TEMPLATE": "joint_commission_report_template",
    "FREE_TEXT_RED_FLAG_TERMS": "free_text_screen.terms",
    "REGULATORY_NOTICE": "regulatory_notice",
    "SYNTHETIC_BADGE": "synthetic_badge",
    "REPLAY_BADGE": "replay_badge",
    "CHAOS_OFFLINE_BADGE": "chaos_offline_badge",
    "JUDGE_PRESETS": "judge_presets",
}

FORMATTERS = """
export function formatClinicalString(
  template: string,
  slots: Readonly<Record<string, string | number>>,
): string {
  return template.replace(/\\{(\\w+)\\}/g, (_, name: string) => {
    if (!Object.prototype.hasOwnProperty.call(slots, name)) {
      throw new Error("Missing clinical template slot " + name);
    }
    return String(slots[name]);
  });
}

export function formatRecordMatch(
  key: keyof typeof RECORD_MATCH_TEMPLATES,
  slots: Readonly<Record<string, string | number>>,
): string {
  const values = { ...slots };
  for (const field of ["reason", "status_reason"]) {
    if (typeof values[field] === "string") {
      values[field] = Array.from(values[field]).slice(0, CLINICAL_STRINGS.quoted_field_max_chars).join("");
    }
  }
  return formatClinicalString(RECORD_MATCH_TEMPLATES[key], values);
}

export function formatCommunicationReceipt(receipt: {
  cat: 1 | 2 | 3; name: string; credential: "MD" | "DO" | "PA" | "NP";
  role: string; time: string; date: string; ack_id: string;
}): string {
  return formatClinicalString(JOINT_COMMISSION_REPORT_TEMPLATE, receipt);
}
"""


def render() -> bytes:
    library = yaml.safe_load(SOURCE.read_text(encoding="utf-8"))
    data = json.dumps(library, sort_keys=True, ensure_ascii=False, indent=2, allow_nan=False)
    # Only enabled, clinically approved packs reach the apps. Held drafts never ship.
    enabled = {loc: lib for loc, lib in locales.check_enabled_locales(library).items() if loc != locales.BASE_LOCALE}
    packs = json.dumps(enabled, sort_keys=True, ensure_ascii=False, indent=2, allow_nan=False)
    extra_terms = json.dumps(locales.locale_red_flag_terms(library), ensure_ascii=False, indent=2)
    emergency = json.dumps(locales.check_institution_emergency_number(library))
    lines = [
        "// AUTO-GENERATED FROM config/question-library/core.v1.yaml -- DO NOT EDIT MANUALLY",
        "export const CLINICAL_STRINGS = " + data + " as const;",
        "",
        *(f"export const {key} = CLINICAL_STRINGS.{EXPORTS[key]};" for key in sorted(EXPORTS)),
        "",
        "// AUTO-GENERATED FROM config/question-library/locales/*.yaml (enabled packs only)",
        "export const LOCALE_LIBRARIES = " + packs + " as const;",
        "export const LOCALE_RED_FLAG_TERMS: readonly string[] = " + extra_terms + ";",
        "export const ALL_RED_FLAG_TERMS: readonly string[] = [...new Set([...FREE_TEXT_RED_FLAG_TERMS, ...LOCALE_RED_FLAG_TERMS])];",
        "// AUTO-GENERATED FROM config/institution.yaml emergency_number (the facility's country)",
        "export const EMERGENCY_NUMBER = " + emergency + ";",
        FORMATTERS,
    ]
    return "\n".join(lines).encode("utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    expected = render()
    if args.check:
        if OUTPUT.is_file() and OUTPUT.read_bytes() == expected:
            return 0
        print(f"Regenerate {OUTPUT.relative_to(ROOT)} using {Path(__file__).name}")
        return 1
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_bytes(expected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
