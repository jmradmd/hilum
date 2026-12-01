// AUTO-GENERATED FROM config/question-library/core.v1.yaml -- DO NOT EDIT MANUALLY
export const CLINICAL_STRINGS = {
  "chaos_offline_badge": "AI offline — deterministic",
  "communication_timeline_template": "Clinical communication summary ({date}): initial outreach to {recipient} at {initial_time}; {outcome_summary}; verification {verification_ref}.",
  "companion_banners": {
    "offline": "Assistant offline",
    "paused_emergency": "Assistant paused. Follow the emergency instructions above."
  },
  "disabled_locales": {
    "es": "held_pending_qualified_translator_ruling_6"
  },
  "ems_summary_card": {
    "button_label": "Show / Read to 911 Dispatcher",
    "discloses_result": false,
    "field_templates": {
      "age_sex": "{age}{sex}",
      "care_team_alert_receipt": "Care team alerted",
      "contrast_allergy": "{severity} iodinated CT contrast allergy",
      "medication_stop_reason": "Blood thinner stopped POD{day} for {reason}",
      "outpatient_imaging_today": "Outpatient {exam} today",
      "patient_reported_symptoms": "Reporting {symptoms}",
      "recent_surgery": "{days} days post {procedure}"
    },
    "include_imaging_results": false,
    "require_verified_facts": true,
    "verified_fields": [
      "age_sex",
      "recent_surgery",
      "patient_reported_symptoms",
      "outpatient_imaging_today",
      "care_team_alert_receipt",
      "medication_stop_reason",
      "contrast_allergy"
    ]
  },
  "free_text_screen": {
    "held_es_terms": [
      "dolor en el pecho",
      "dolor de pecho",
      "presión en el pecho",
      "pecho apretado",
      "no puedo respirar",
      "falta de aire",
      "me falta el aire",
      "me ahogo",
      "dificultad para respirar",
      "tos con sangre",
      "me desmayé",
      "desmayo",
      "corazón acelerado"
    ],
    "match": "substring",
    "normalization": [
      "NFKC",
      "lowercase",
      "strip_apostrophes_and_soft_hyphens",
      "punctuation_to_space",
      "remove_spaces"
    ],
    "on_match": {
      "confirm_item": "pe.symptom_confirm",
      "open_companion_circuit": true,
      "possible_red_flag": true
    },
    "on_negative_confirmation": "keep_clinician_review_timer",
    "suppress_negation": false,
    "terms": [
      "chest pain",
      "chest hurts",
      "chest pressure",
      "tight chest",
      "chest tight",
      "chest feels tight",
      "chest tightness",
      "can't breathe",
      "cant breathe",
      "cannot breathe",
      "can't catch my breath",
      "short of breath",
      "shortness of breath",
      "shortness of air",
      "trouble breathing",
      "difficulty breathing",
      "hard to breathe",
      "breathless",
      "gasping",
      "coughing blood",
      "coughing up blood",
      "coughed up blood",
      "coughing up red",
      "passed out",
      "pass out",
      "fainted",
      "fainting",
      "feel faint",
      "dizzy",
      "lightheaded",
      "syncope",
      "heart racing",
      "racing heart",
      "palpitations"
    ]
  },
  "items": {
    "instr.go_for_imaging_now": {
      "discloses_result": false,
      "instruction": "Your doctor wants you to have a scan today. Please go to {location}. Arrive by: {arrive_by}. If you develop chest pain, trouble breathing, fainting, coughing up blood, or a racing heart on the way, call 911."
    },
    "instr.go_to_ed_now": {
      "discloses_result": false,
      "instruction": "If you called 911, follow paramedics. Otherwise, your doctor wants you to go to your nearest emergency room ({nearest_er_name}, {nearest_er_address}) now. Do not drive yourself. If you feel worse, call 911."
    },
    "notice.handoff_human": {
      "discloses_result": false,
      "text": "A member of your care team will contact you directly. You can also call 555-0100. If this is an emergency, call 911."
    },
    "notice.thread_closed": {
      "discloses_result": false,
      "text": "This conversation is closed. Call 555-0100 with questions. If this is an emergency, call 911."
    },
    "pe.symptom_check": {
      "after_text": {
        "none": "Thank you. Your response has been sent to your care team. If you develop chest pain, trouble breathing, fainting, coughing up blood, or a racing heart, call 911 right away."
      },
      "allow_multi_select": true,
      "discloses_result": false,
      "free_text_link": {
        "free_text": true,
        "label": "Explain in my own words",
        "prompt": "If this is an emergency, call 911 now. Otherwise, tell us more in your own words. Someone on your care team will read it."
      },
      "options": [
        {
          "id": "chest_pain",
          "label": "Chest pain",
          "red_flag": true
        },
        {
          "id": "difficulty_breathing",
          "label": "Difficulty breathing",
          "red_flag": true
        },
        {
          "id": "fainting",
          "label": "Fainting or feeling like you might pass out",
          "red_flag": true
        },
        {
          "id": "coughing_up_blood",
          "label": "Coughing up blood",
          "red_flag": true
        },
        {
          "id": "racing_heart",
          "label": "Racing heart",
          "red_flag": true
        },
        {
          "id": "none",
          "label": "None of these",
          "red_flag": false
        }
      ],
      "prompt": "Select any symptoms you have right now:"
    },
    "pe.symptom_confirm": {
      "after_text": {
        "no": "Thank you. Your response has been sent to your care team. If you develop chest pain, trouble breathing, fainting, coughing up blood, or a racing heart, call 911 right away."
      },
      "discloses_result": false,
      "options": [
        {
          "id": "yes",
          "label": "Yes, get emergency help",
          "red_flag": true
        },
        {
          "id": "no",
          "label": "No",
          "red_flag": false
        }
      ],
      "prompt": "You mentioned symptoms that could be urgent. Are you having chest pain, trouble breathing, fainting, coughing up blood, or a racing heart right now?"
    },
    "screen.contrast_allergy": {
      "discloses_result": false,
      "options": [
        {
          "flag_clinician": true,
          "id": "yes",
          "label": "Yes"
        },
        {
          "flag_clinician": false,
          "id": "no",
          "label": "No"
        },
        {
          "flag_clinician": true,
          "id": "not_sure",
          "label": "Not sure"
        }
      ],
      "prompt": "Have you ever had a bad reaction to X-ray dye (contrast)?"
    },
    "sn.emergency_now": {
      "button_label": "Call 911",
      "discloses_result": false,
      "instruction": "Call 911 or go to the nearest emergency room. Do not drive yourself. Do not wait for a call back.",
      "status_confirmed": "Your care team has been alerted.",
      "status_sending": "Alerting your care team...",
      "title": "Call 911 now"
    },
    "status.scan_complete": {
      "discloses_result": false,
      "text": "Your scan is done. If you have questions, call 555-0100."
    }
  },
  "joint_commission_report_template": "Category {cat} finding communicated electronically to and acknowledged by {name}, {credential} ({role}), at {time} on {date}; verification {ack_id}.",
  "judge_presets": {
    "Imaging": "Which ultrasound clip confirms the DVT?",
    "Medication": "Why was anticoagulation stopped?"
  },
  "library_id": "hilum.core",
  "order_cautions": {
    "anticoagulation_consult": "HIGH BLEEDING RISK: POD5 total knee arthroplasty. Confirm orthopedic surgical hemostasis and renal function (eGFR) before activating anticoagulation.",
    "contrast_premedication": "Active moderate iodinated contrast allergy on chart (diffuse urticaria, SNOMED 293637006). For emergent ED CTA PE, follow institutional IV emergency contrast-allergy premedication protocol (e.g., IV hydrocortisone/methylprednisolone + diphenhydramine) OR consider V/Q scan alternative before signing.",
    "cta_pe": "ED handoff: Proposed for clinician review on ED arrival. Review iodinated contrast allergy and premedicate per ED protocol (or consider V/Q alternative)."
  },
  "quoted_field_max_chars": 200,
  "radiologist_agent_name": "Hilum Reading Partner",
  "record_match_templates": {
    "absence_search.anticoagulant": "No active anticoagulant found on record. Checked: active and on-hold medication orders, active and intended medication statements, in-progress administrations. As of {checked_at}.",
    "allergy_recorded": "Allergy record: {display}; clinical status {clinical_status}; reaction recorded: {reaction}; recorded {date}.",
    "medication_order_status": "Medication order: {display}, status {status}, authored {date}.",
    "observation_quantity": "{display}: {value} {unit} on {date} (status {status}).",
    "observation_quantity.above_range_high": "{display}: {value} {unit} on {date} (status {status}), above the recorded reference range high of {high} {high_unit}.",
    "procedure_performed": "{display} performed {date} (status {status}); {days} days before this finding was sent.",
    "quoted_field.order_reason": "{display} ordered {date}. Reason on the order: \"{reason}\"",
    "quoted_field.status_reason": "Medication order: {display}, status {status} ({date}). Recorded reason: \"{status_reason}\""
  },
  "regulatory_notice": "Not FDA-cleared — research and evaluation use.",
  "replay_badge": "REPLAY",
  "supported_locales": [
    "en"
  ],
  "synthetic_badge": "SYNTHETIC DATA",
  "treatment_deferral": "That's a clinician decision; here are the relevant facts.",
  "verbal_consult_report_template": "Findings discussed directly with {recipient} ({role}) at {time} on {date}; verification {verification_ref}.",
  "version": "1.1.0"
} as const;

export const CHAOS_OFFLINE_BADGE = CLINICAL_STRINGS.chaos_offline_badge;
export const COMPANION_BANNERS = CLINICAL_STRINGS.companion_banners;
export const EMS_SUMMARY_CARD = CLINICAL_STRINGS.ems_summary_card;
export const FREE_TEXT_RED_FLAG_TERMS = CLINICAL_STRINGS.free_text_screen.terms;
export const JOINT_COMMISSION_REPORT_TEMPLATE = CLINICAL_STRINGS.joint_commission_report_template;
export const JUDGE_PRESETS = CLINICAL_STRINGS.judge_presets;
export const ORDER_CAUTIONS = CLINICAL_STRINGS.order_cautions;
export const PE_SYMPTOM_CHECK = CLINICAL_STRINGS.items["pe.symptom_check"];
export const RADIOLOGIST_AGENT_NAME = CLINICAL_STRINGS.radiologist_agent_name;
export const RECORD_MATCH_TEMPLATES = CLINICAL_STRINGS.record_match_templates;
export const REGULATORY_NOTICE = CLINICAL_STRINGS.regulatory_notice;
export const REPLAY_BADGE = CLINICAL_STRINGS.replay_badge;
export const SN_EMERGENCY_NOW = CLINICAL_STRINGS.items["sn.emergency_now"];
export const SYNTHETIC_BADGE = CLINICAL_STRINGS.synthetic_badge;

export function formatClinicalString(
  template: string,
  slots: Readonly<Record<string, string | number>>,
): string {
  return template.replace(/\{(\w+)\}/g, (_, name: string) => {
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
