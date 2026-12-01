// AUTO-GENERATED FROM config/question-library/core.v1.yaml -- DO NOT EDIT MANUALLY
export const CLINICAL_STRINGS = {
  "chaos_offline_badge": "AI offline — deterministic",
  "companion_banners": {
    "offline": "Assistant offline",
    "paused_emergency": "Assistant paused. Follow the emergency instructions above."
  },
  "disabled_locales": {
    "ar": "held_pending_clinical_review",
    "de": "held_pending_clinical_review",
    "es": "held_pending_qualified_translator_ruling_6",
    "fr": "held_pending_clinical_review",
    "id": "held_pending_clinical_review",
    "it": "held_pending_clinical_review",
    "ko": "held_pending_clinical_review",
    "pt-BR": "held_pending_clinical_review",
    "sw": "held_pending_clinical_review",
    "th": "held_pending_clinical_review",
    "vi": "held_pending_clinical_review",
    "zh-Hans": "held_pending_clinical_review"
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
  "patient_ui": {
    "ask_button": "Ask a question",
    "asking": "Getting answer...",
    "back": "Back",
    "check_in_title": "Care Check-In",
    "close": "Close",
    "companion_hint": "Ask about parking, check-in, or what to expect at your visit. For urgent symptoms, use the checklist above or call 911.",
    "companion_label": "Questions about your visit?",
    "continue": "Continue",
    "dob_error": "Check your date of birth and try again.",
    "dob_label": "Date of birth",
    "dob_title": "Confirm your date of birth",
    "emergency_strip": "Call 911 if you have an emergency.",
    "language": "Language",
    "large_print_off": "Use standard print",
    "large_print_on": "Use large print",
    "open_error": "Your check-in could not be opened. Please try again.",
    "opening": "Opening your check-in...",
    "page_heading": "Patient check-in",
    "question_error": "Your question could not be answered. Please try again.",
    "rejected": "Your response could not be sent.",
    "response_sent": "Response sent.",
    "retry_error": "Please try again.",
    "send_response": "Send response",
    "send_to_care_team": "Send to care team",
    "sending": "Sending your response...",
    "storage_issue": "This browser could not save your check-in. Keep this page open.",
    "try_again": "Try again",
    "unavailable_title": "Check-in unavailable",
    "updates_error": "Updates are unavailable. Trying again.",
    "waiting_connection": "Waiting for a connection. Keep this page open."
  },
  "quoted_field_max_chars": 200,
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
    "en",
    "ja"
  ],
  "synthetic_badge": "SYNTHETIC DATA",
  "treatment_deferral": "That's a clinician decision; here are the relevant facts.",
  "version": "1.1.0"
} as const;

export const CHAOS_OFFLINE_BADGE = CLINICAL_STRINGS.chaos_offline_badge;
export const COMPANION_BANNERS = CLINICAL_STRINGS.companion_banners;
export const EMS_SUMMARY_CARD = CLINICAL_STRINGS.ems_summary_card;
export const FREE_TEXT_RED_FLAG_TERMS = CLINICAL_STRINGS.free_text_screen.terms;
export const JOINT_COMMISSION_REPORT_TEMPLATE = CLINICAL_STRINGS.joint_commission_report_template;
export const JUDGE_PRESETS = CLINICAL_STRINGS.judge_presets;
export const ORDER_CAUTIONS = CLINICAL_STRINGS.order_cautions;
export const PATIENT_UI = CLINICAL_STRINGS.patient_ui;
export const PE_SYMPTOM_CHECK = CLINICAL_STRINGS.items["pe.symptom_check"];
export const RECORD_MATCH_TEMPLATES = CLINICAL_STRINGS.record_match_templates;
export const REGULATORY_NOTICE = CLINICAL_STRINGS.regulatory_notice;
export const REPLAY_BADGE = CLINICAL_STRINGS.replay_badge;
export const SN_EMERGENCY_NOW = CLINICAL_STRINGS.items["sn.emergency_now"];
export const SYNTHETIC_BADGE = CLINICAL_STRINGS.synthetic_badge;

// AUTO-GENERATED FROM config/question-library/locales/*.yaml (enabled packs only)
export const LOCALE_LIBRARIES = {
  "ja": {
    "chaos_offline_badge": "AIオフライン（決定論的動作）",
    "companion_banners": {
      "offline": "アシスタントは利用できません",
      "paused_emergency": "アシスタントを一時停止しました。上の緊急時の案内に従ってください。"
    },
    "disabled_locales": {
      "ar": "held_pending_clinical_review",
      "de": "held_pending_clinical_review",
      "es": "held_pending_qualified_translator_ruling_6",
      "fr": "held_pending_clinical_review",
      "id": "held_pending_clinical_review",
      "it": "held_pending_clinical_review",
      "ko": "held_pending_clinical_review",
      "pt-BR": "held_pending_clinical_review",
      "sw": "held_pending_clinical_review",
      "th": "held_pending_clinical_review",
      "vi": "held_pending_clinical_review",
      "zh-Hans": "held_pending_clinical_review"
    },
    "emergency_number": "911",
    "ems_summary_card": {
      "button_label": "911の指令員に見せる・読み上げる（英語で表示されます）",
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
        "胸が痛",
        "胸の痛",
        "胸痛",
        "むねがいた",
        "胸が苦し",
        "胸が締め付け",
        "胸がしめつけ",
        "胸が圧迫",
        "胸が重",
        "息ができな",
        "息が苦し",
        "息苦し",
        "いきぐるし",
        "息がしづら",
        "息がしにく",
        "呼吸が苦し",
        "呼吸困難",
        "息切れ",
        "血を吐",
        "吐血",
        "喀血",
        "血痰",
        "咳に血",
        "せきに血",
        "咳と一緒に血",
        "気を失",
        "失神",
        "意識が遠",
        "気が遠く",
        "倒れた",
        "めまい",
        "目眩",
        "動悸",
        "どきどき",
        "脈が速"
      ]
    },
    "items": {
      "instr.go_for_imaging_now": {
        "discloses_result": false,
        "instruction": "担当医が、今日検査を受けるよう求めています。{location} へ行ってください。到着時刻: {arrive_by}。向かう途中で胸の痛み、息苦しさ、気を失う、せきと一緒に血が出る、脈がとても速い、といった症状が出たら、911に電話してください。"
      },
      "instr.go_to_ed_now": {
        "discloses_result": false,
        "instruction": "911に電話した場合は、救急隊の指示に従ってください。そうでない場合、担当医は今すぐ最寄りの救急外来（{nearest_er_name}、{nearest_er_address}）を受診するよう求めています。ご自分で運転しないでください。具合が悪くなったら911に電話してください。"
      },
      "notice.handoff_human": {
        "discloses_result": false,
        "text": "担当の医療チームの者から直接ご連絡します。555-0100 にお電話いただくこともできます。緊急の場合は911に電話してください。"
      },
      "notice.thread_closed": {
        "discloses_result": false,
        "text": "このやり取りは終了しました。ご質問は 555-0100 にお電話ください。緊急の場合は911に電話してください。"
      },
      "pe.symptom_check": {
        "after_text": {
          "none": "ありがとうございます。回答は担当の医療チームに送られました。胸の痛み、息苦しさ、気を失う、せきと一緒に血が出る、脈がとても速い、といった症状が出たら、すぐに911に電話してください。"
        },
        "allow_multi_select": true,
        "discloses_result": false,
        "free_text_link": {
          "free_text": true,
          "label": "自分の言葉で伝える",
          "prompt": "緊急の場合は、今すぐ911に電話してください。そうでない場合は、ご自分の言葉で詳しく教えてください。担当の医療チームが読みます。"
        },
        "options": [
          {
            "id": "chest_pain",
            "label": "胸の痛み",
            "red_flag": true
          },
          {
            "id": "difficulty_breathing",
            "label": "息が苦しい",
            "red_flag": true
          },
          {
            "id": "fainting",
            "label": "気を失った、または気を失いそう",
            "red_flag": true
          },
          {
            "id": "coughing_up_blood",
            "label": "せきと一緒に血が出る",
            "red_flag": true
          },
          {
            "id": "racing_heart",
            "label": "脈がとても速い、どきどきする",
            "red_flag": true
          },
          {
            "id": "none",
            "label": "どれも当てはまらない",
            "red_flag": false
          }
        ],
        "prompt": "いま当てはまる症状をすべて選んでください。"
      },
      "pe.symptom_confirm": {
        "after_text": {
          "no": "ありがとうございます。回答は担当の医療チームに送られました。胸の痛み、息苦しさ、気を失う、せきと一緒に血が出る、脈がとても速い、といった症状が出たら、すぐに911に電話してください。"
        },
        "discloses_result": false,
        "options": [
          {
            "id": "yes",
            "label": "はい、救急の助けが必要です",
            "red_flag": true
          },
          {
            "id": "no",
            "label": "いいえ",
            "red_flag": false
          }
        ],
        "prompt": "緊急の可能性がある症状が書かれていました。いま、胸の痛み、息苦しさ、気を失う、せきと一緒に血が出る、脈がとても速い、のどれかがありますか？"
      },
      "screen.contrast_allergy": {
        "discloses_result": false,
        "options": [
          {
            "flag_clinician": true,
            "id": "yes",
            "label": "はい"
          },
          {
            "flag_clinician": false,
            "id": "no",
            "label": "いいえ"
          },
          {
            "flag_clinician": true,
            "id": "not_sure",
            "label": "わからない"
          }
        ],
        "prompt": "これまでに、レントゲンやCTの造影剤で具合が悪くなったことはありますか？"
      },
      "sn.emergency_now": {
        "button_label": "911に電話する",
        "discloses_result": false,
        "instruction": "911に電話するか、最寄りの救急外来を受診してください。ご自分で運転しないでください。こちらからの連絡を待たないでください。",
        "status_confirmed": "担当の医療チームに知らせました。",
        "status_sending": "担当の医療チームに知らせています…",
        "title": "今すぐ911に電話してください"
      },
      "status.scan_complete": {
        "discloses_result": false,
        "text": "検査は終わりました。ご質問があれば 555-0100 にお電話ください。"
      }
    },
    "joint_commission_report_template": "Category {cat} finding communicated electronically to and acknowledged by {name}, {credential} ({role}), at {time} on {date}; verification {ack_id}.",
    "judge_presets": {
      "Imaging": "Which ultrasound clip confirms the DVT?",
      "Medication": "Why was anticoagulation stopped?"
    },
    "library_id": "hilum.core",
    "locale": "ja",
    "order_cautions": {
      "anticoagulation_consult": "HIGH BLEEDING RISK: POD5 total knee arthroplasty. Confirm orthopedic surgical hemostasis and renal function (eGFR) before activating anticoagulation.",
      "contrast_premedication": "Active moderate iodinated contrast allergy on chart (diffuse urticaria, SNOMED 293637006). For emergent ED CTA PE, follow institutional IV emergency contrast-allergy premedication protocol (e.g., IV hydrocortisone/methylprednisolone + diphenhydramine) OR consider V/Q scan alternative before signing.",
      "cta_pe": "ED handoff: Proposed for clinician review on ED arrival. Review iodinated contrast allergy and premedicate per ED protocol (or consider V/Q alternative)."
    },
    "patient_ui": {
      "ask_button": "質問する",
      "asking": "回答を取得しています…",
      "back": "戻る",
      "check_in_title": "体調チェックイン",
      "close": "閉じる",
      "companion_hint": "駐車場、受付、当日の流れについて質問できます（英語のみ）。緊急の症状は上のチェックリストを使うか、911に電話してください。",
      "companion_label": "受診についての質問",
      "continue": "次へ",
      "dob_error": "生年月日を確認して、もう一度入力してください。",
      "dob_label": "生年月日",
      "dob_title": "生年月日を確認してください",
      "emergency_strip": "緊急の場合は911に電話してください。",
      "language": "言語",
      "large_print_off": "文字を標準の大きさにする",
      "large_print_on": "文字を大きくする",
      "open_error": "チェックインを開けませんでした。もう一度お試しください。",
      "opening": "チェックインを開いています…",
      "page_heading": "患者さんのチェックイン",
      "question_error": "質問に回答できませんでした。もう一度お試しください。",
      "rejected": "回答を送れませんでした。",
      "response_sent": "回答を送りました。",
      "retry_error": "もう一度お試しください。",
      "send_response": "回答を送る",
      "send_to_care_team": "医療チームに送る",
      "sending": "回答を送っています…",
      "storage_issue": "このブラウザにチェックインを保存できませんでした。このページを開いたままにしてください。",
      "try_again": "もう一度試す",
      "unavailable_title": "チェックインを開けません",
      "updates_error": "最新の情報を取得できません。再試行しています。",
      "waiting_connection": "接続を待っています。このページを開いたままにしてください。"
    },
    "quoted_field_max_chars": 200,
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
    "regulatory_notice": "医療機器としての承認を受けていません。研究・評価目的での使用に限ります。",
    "replay_badge": "再生",
    "supported_locales": [
      "en",
      "ja"
    ],
    "synthetic_badge": "架空データ",
    "treatment_deferral": "That's a clinician decision; here are the relevant facts.",
    "version": "1.1.0"
  }
} as const;
export const LOCALE_RED_FLAG_TERMS: readonly string[] = [
  "胸が痛",
  "胸の痛",
  "胸痛",
  "むねがいた",
  "胸が苦し",
  "胸が締め付け",
  "胸がしめつけ",
  "胸が圧迫",
  "胸が重",
  "息ができな",
  "息が苦し",
  "息苦し",
  "いきぐるし",
  "息がしづら",
  "息がしにく",
  "呼吸が苦し",
  "呼吸困難",
  "息切れ",
  "血を吐",
  "吐血",
  "喀血",
  "血痰",
  "咳に血",
  "せきに血",
  "咳と一緒に血",
  "気を失",
  "失神",
  "意識が遠",
  "気が遠く",
  "倒れた",
  "めまい",
  "目眩",
  "動悸",
  "どきどき",
  "脈が速"
];
export const ALL_RED_FLAG_TERMS: readonly string[] = [...new Set([...FREE_TEXT_RED_FLAG_TERMS, ...LOCALE_RED_FLAG_TERMS])];
// AUTO-GENERATED FROM config/institution.yaml emergency_number (the facility's country)
export const EMERGENCY_NUMBER = "911";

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
