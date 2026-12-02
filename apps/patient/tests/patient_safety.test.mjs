import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import test from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";
import { CLINICAL_STRINGS, EMS_SUMMARY_CARD, FREE_TEXT_RED_FLAG_TERMS, PE_SYMPTOM_CHECK }
  from "../../shared/clinical-strings.ts";
import { SafeTelLink } from "../src/SafeTelLink.tsx";
import { resolveStageParentOrigin } from "../src/App.tsx";
import { readConfig } from "../src/config.ts";
import { buildEmsSummaryLines, CASE_A_FACTS } from "../src/emsCard.ts";
import { deliveredText } from "../src/gateway.ts";
import { isPatientText, screenFreeTextRedFlags, validateSafeDialConfig } from "../src/safety.ts";

test("all phone numbers use the selected dial policy", () => {
  for (const phone of ["911", "555-0100"]) {
    for (const appProfile of ["prod", "demo", "test"]) {
      const props = { phone, label: phone, config: { appProfile, demoSafeDial: false } };
      assert.ok(renderToStaticMarkup(React.createElement(SafeTelLink, props)).includes('href="tel:' + phone + '"'));
      props.config.demoSafeDial = true;
      const render = () => renderToStaticMarkup(React.createElement(SafeTelLink, props));
      if (appProfile === "demo") {
        assert.match(render(), /<button type="button"/);
        assert.doesNotMatch(render(), /tel:|Simulated call|intercepted/);
      } else {
        assert.throws(render, /prohibited/);
        assert.throws(() => validateSafeDialConfig(appProfile, true), /prohibited/);
        assert.throws(() => readConfig({ APP_PROFILE: appProfile, DEMO_SAFE_DIAL: "1" }), /prohibited/);
        const startup = spawnSync("sh", ["scripts/nginx-entrypoint.sh"], { encoding: "utf8",
          env: { ...process.env, APP_PROFILE: appProfile, DEMO_SAFE_DIAL: "1" } });
        assert.equal(startup.status, 1);
        assert.match(startup.stderr, /FATAL: DEMO_SAFE_DIAL=1 is strictly prohibited outside APP_PROFILE=demo/);
      }
    }
  }
  assert.equal(readConfig().demoSafeDial, false);
  assert.throws(() => readConfig({ DEMO_SAFE_DIAL: "1" }), /prohibited/);
  const unsetEnv = { ...process.env, DEMO_SAFE_DIAL: "1" };
  delete unsetEnv.APP_PROFILE;
  const unsetStartup = spawnSync("sh", ["scripts/nginx-entrypoint.sh"], { encoding: "utf8", env: unsetEnv });
  assert.equal(unsetStartup.status, 1);
  assert.match(unsetStartup.stderr, /FATAL: DEMO_SAFE_DIAL=1 is strictly prohibited outside APP_PROFILE=demo/);
});

test("all 34 signed phrases survive case, punctuation, apostrophes and soft hyphens", () => {
  assert.equal(FREE_TEXT_RED_FLAG_TERMS.length, 34);
  for (const term of FREE_TEXT_RED_FLAG_TERMS) {
    const variants = [term, term.toUpperCase(), term.replaceAll(" ", ".\n"),
      term.replaceAll("'", "\u2019"), term.replaceAll("'", "\u2018"), term.replaceAll("'", "\u02bc"),
      Array.from(term).join("\u00ad"),
      Array.from(term, ch => /[a-z]/.test(ch) ? String.fromCharCode(ch.charCodeAt(0) + 0xfee0) : ch).join("")];
    for (const input of variants) {
      const result = screenFreeTextRedFlags("I do not have " + input);
      assert.ok(result.matched && result.openCompanionCircuit && result.matchedTerms.includes(term), term);
    }
  }
  assert.deepEqual(screenFreeTextRedFlags("Where should I park?"), { matched: false, matchedTerms: [], openCompanionCircuit: false });
});

test("dispatcher card admits only verified slots, signed labels and an actual receipt", () => {
  assert.equal(EMS_SUMMARY_CARD.discloses_result, false);
  assert.equal(EMS_SUMMARY_CARD.include_imaging_results, false);
  const labels = PE_SYMPTOM_CHECK.options.slice(0, 2).map(o => o.label);
  const lines = buildEmsSummaryLines(CASE_A_FACTS, labels, true);
  assert.equal(lines.length, 7);
  assert.equal(lines[0], "68F");
  assert.ok(lines[2].endsWith(labels.join(", ").toLowerCase()));
  assert.equal(lines[4], EMS_SUMMARY_CARD.field_templates.care_team_alert_receipt);
  assert.equal(buildEmsSummaryLines(CASE_A_FACTS, labels, false).length, 6);
  const preRendered = buildEmsSummaryLines({
    fields: {
      age_sex: "68F",
      recent_surgery: "5 days post right total knee arthroplasty",
      outpatient_imaging_today: "Outpatient leg ultrasound today",
      medication_stop_reason: "Blood thinner stopped POD2 for surgical-site hematoma",
      contrast_allergy: "Moderate iodinated CT contrast allergy",
    },
  }, labels, true);
  assert.equal(preRendered.length, 7);
  assert.deepEqual(buildEmsSummaryLines({ verified: false }, labels, true), []);
  for (const attack of ["DVT", "deep vein thrombosis", "pulmonary embolism", "PE", "blood clot", "nodule", "p.e.", "ＤＶＴ", "lung cancer"]) {
    const facts = Object.fromEntries(Object.keys(CASE_A_FACTS).map(k => [k, attack]));
    assert.deepEqual(buildEmsSummaryLines({ ...facts, result: attack }, [attack], false), []);
    assert.deepEqual(buildEmsSummaryLines({ recent_surgery: { days: 5, procedure: attack } }, [], false), []);
  }
});

test("dispatcher card renders verified B, C and D facts without importing another patient's history", () => {
  const cases = [
    { age_sex: "61M", recent_surgery: "19 days post laparoscopic sigmoid colectomy",
      outpatient_imaging_today: "CTA pulmonary arteries", medication_stop_reason: "Apixaban held before surgery",
      contrast_allergy: "Mild amoxicillin allergy" },
    { age_sex: "54F", recent_surgery: "Prior laparoscopic appendectomy",
      outpatient_imaging_today: "CT abdomen and pelvis", medication_stop_reason: "Metformin held for iodinated contrast CT",
      contrast_allergy: "Mild iohexol allergy" },
    { age_sex: "63M", recent_surgery: "Prior percutaneous ultrasound-guided non-targeted liver biopsy",
      outpatient_imaging_today: "Outpatient multiphasic liver MRI today", medication_stop_reason: "Ibuprofen stopped",
      contrast_allergy: "Mild sulfamethoxazole-trimethoprim allergy" },
  ];
  for (const fields of cases) assert.deepEqual(buildEmsSummaryLines(fields, [], false), Object.values(fields));
  assert.deepEqual(buildEmsSummaryLines({ slots: { age: 63, sex: "M", exam: "multiphasic liver MRI" },
    patient_reported_symptoms: "Reporting shortness of breath" }, ["Chest pain"], false),
  ["63M", "Reporting chest pain, shortness of breath", "Outpatient multiphasic liver MRI today"]);
  assert.deepEqual(buildEmsSummaryLines({ patient_reported_symptoms: "Reporting no chest pain",
    recent_surgery: "Prior liver biopsy: malignant", contrast_allergy: "Mild iohexol allergy. See scan results.",
    medication_stop_reason: "Blood thinner stopped POD2 for surgical hematoma; lung cancer" }, [], false), []);
});

test("dispatcher card renders exact gateway.build_ems_summary_card payloads for Cases A-D and rejects semicolon injections", () => {
  const caseC = {
    button_label: "Show / Read to 911 Dispatcher",
    discloses_result: false,
    include_imaging_results: false,
    care_team_alert_receipt: "Care team alerted",
    age_sex: "54F",
    recent_surgery: "5600 days post laparoscopic appendectomy",
    patient_reported_symptoms: "Reporting chest pain",
    outpatient_imaging_today: "Outpatient CT abdomen and pelvis today",
    medication_stop_reason: "Metformin on hold",
    contrast_allergy: "Mild iodinated CT contrast allergy; Penicillin allergy",
  };
  assert.deepEqual(buildEmsSummaryLines(caseC, ["Chest pain"], true), [
    "54F",
    "5600 days post laparoscopic appendectomy",
    "Reporting chest pain",
    "Outpatient CT abdomen and pelvis today",
    "Care team alerted",
    "Metformin on hold",
    "Mild iodinated CT contrast allergy; Penicillin allergy",
  ]);

  const caseD = {
    button_label: "Show / Read to 911 Dispatcher",
    discloses_result: false,
    include_imaging_results: false,
    care_team_alert_receipt: "Care team alerted",
    age_sex: "63M",
    recent_surgery: "372 days post upper endoscopy (EGD)",
    patient_reported_symptoms: "Reporting chest pain",
    outpatient_imaging_today: "Outpatient multiphasic liver MRI today",
    contrast_allergy: "Sulfamethoxazole-trimethoprim allergy",
  };
  assert.deepEqual(buildEmsSummaryLines(caseD, ["Chest pain"], true), [
    "63M",
    "372 days post upper endoscopy (EGD)",
    "Reporting chest pain",
    "Outpatient multiphasic liver MRI today",
    "Care team alerted",
    "Sulfamethoxazole-trimethoprim allergy",
  ]);

  assert.deepEqual(buildEmsSummaryLines({
    recent_surgery: "120 days post ultrasound-guided liver biopsy",
    medication_stop_reason: "Apixaban stopped; Metformin on hold",
  }, [], false), [
    "120 days post ultrasound-guided liver biopsy",
    "Apixaban stopped; Metformin on hold",
  ]);

  // Negative safety proofs: semicolon-joined injections and diagnostic appendages must stay blocked.
  assert.deepEqual(buildEmsSummaryLines({
    recent_surgery: "372 days post upper endoscopy (EGD): malignant",
    medication_stop_reason: "Metformin on hold for liver lesion",
    contrast_allergy: "Mild iodinated CT contrast allergy; adrenal adenoma",
  }, [], false), []);
  assert.deepEqual(buildEmsSummaryLines({
    contrast_allergy: "Mild iodinated CT contrast allergy; See scan results",
  }, [], false), []);
  assert.deepEqual(buildEmsSummaryLines({
    contrast_allergy: "Mild iodinated CT contrast allergy; ",
  }, [], false), []);
});

test("only delivered library instructions and allowed slots reach the patient", () => {
  const payload = { item_id: "instr.go_for_imaging_now", rendered_text: "untrusted",
    slots: { location: "Lakeside", arrive_by: "3 pm" } };
  const post = { type: "patient_instruction", sender: { actor_type: "human", role: "ordering_provider" },
    visibility: { scope: "all_participants" }, body: payload };
  const text = deliveredText(post);
  assert.ok(text.includes("Lakeside") && text.includes("3 pm"));
  assert.ok(!text.includes(payload.rendered_text));
  for (const override of [{ discloses_result: true }, { audience: "clinical_only" }, { status: "draft" }]) {
    assert.equal(deliveredText({ ...post, ...override }), undefined);
  }
  assert.equal(deliveredText({ ...post, body: { ...payload, slots: { location: "nodule", arrive_by: "3 pm" } } }), undefined);
  for (const id of ["status.scan_complete", "notice.handoff_human", "notice.thread_closed"]) {
    assert.equal(deliveredText(id), CLINICAL_STRINGS.items[id].text);
  }
});

function walk(root) {
  return readdirSync(root, { withFileTypes: true }).flatMap(entry => {
    const name = path.join(root, entry.name);
    return entry.isDirectory() ? walk(name) : [name];
  });
}

test("source, production shell and styles enforce daylight, copy and dialing boundaries", () => {
  const jargon = /(?:<|&lt;)\s*10\s*ms|offline-safe|zero\s+llm|\btel:911|\b(?:relay|queued|grade\s+6|reading\s+grade|copilot|imaging\s+communication|open\s+review\s+gates|packet|staged|grounded|ServiceRequest|MedicationRequest|PractitionerRole|DVT|PE|blood\s+clot|nodule)\b|bridge:|deep\s+vein\s+thrombosis|pulmonary\s+embolism/i;
  const badCss = /prefers-color-scheme\s*:\s*dark|(?:linear|radial)-gradient\s*\(|border-(?:left|top)\s*:\s*[3-9]px|#(?:5eead4|0d9488|14b8a6|2dd4bf|0f766e|00645e)\b/i;
  for (const file of [...walk("src"), ...walk("dist").filter(p => /\.(html|css)$/.test(p))]) {
    const source = readFileSync(file, "utf8");
    assert.doesNotMatch(source, /[\u2014\u2726]/u, file);
    assert.doesNotMatch(source, badCss, file);
    assert.doesNotMatch(source, /href\s*=\s*["']tel:/i, file);
    if (/\.[jt]sx?$/.test(file)) {
      const ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
      const visit = node => {
        // Item IDs and API paths are wire values. Inspect every remaining text literal.
        if ((ts.isStringLiteralLike(node) || ts.isJsxText(node)) && !/^[\w/.-]+\.[\w/.-]+$/.test(node.text)) {
          assert.doesNotMatch(node.text, jargon, file + ": " + node.text);
        }
        ts.forEachChild(node, visit);
      };
      visit(ast);
    } else assert.doesNotMatch(source, jargon, file);
  }
  const html = readFileSync("dist/index.html", "utf8");
  assert.ok(html.indexOf('src="/app-env.js"') >= 0 && html.indexOf('src="/app-env.js"') < html.indexOf('type="module"'));
  assert.match(readFileSync("src/styles.css", "utf8"), /:root, html, body\s*\{\s*color-scheme: light/);
});

test("isPatientText blocks V0.3 Case C and D diagnostic terms while preserving safe EMS facts", () => {
  for (const phrase of [
    "adrenal adenoma", "pancreatic cyst", "hepatocellular carcinoma", "LI-RADS 5 liver mass",
    "cancer", "malignancy", "hepatic lesion", "tumor", "metastasis", "incidentaloma",
  ]) {
    assert.equal(isPatientText(phrase), false, `Expected diagnostic phrase to be blocked: ${phrase}`);
  }
  for (const safe of [
    "Outpatient multiphasic liver MRI today",
    "Prior percutaneous ultrasound-guided non-targeted liver biopsy",
    "CT abdomen and pelvis",
    "CTA pulmonary arteries",
    "Mild sulfamethoxazole-trimethoprim allergy",
  ]) {
    assert.equal(isPatientText(safe), true, `Expected safe EMS phrase to pass: ${safe}`);
  }
});

test("nginx config enforces frame-ancestors without SAMEORIGIN, disables access logs, forwards client IP, and honors AGENT_RUNTIME=replay", () => {
  const conf = readFileSync("nginx.conf", "utf8");
  const serverHead = conf.slice(0, conf.indexOf("location "));
  assert.match(serverHead, /^\s*access_log\s+off;/m);
  assert.doesNotMatch(conf, /^\s*access_log\s+(?!off;)/m);
  assert.match(conf, /Content-Security-Policy\s+"frame-ancestors \$\{PATIENT_FRAME_ANCESTORS\};"\s+always;/);
  assert.doesNotMatch(conf, /X-Frame-Options\s+SAMEORIGIN/i);
  assert.match(conf, /proxy_set_header\s+X-Real-IP\s+\$remote_addr;/);
  assert.match(conf, /proxy_set_header\s+X-Forwarded-For\s+\$proxy_add_x_forwarded_for;/);
  assert.match(conf, /X-Content-Type-Options\s+"nosniff"\s+always;/);
  assert.match(conf, /Referrer-Policy\s+"no-referrer"\s+always;/);

  const entrypoint = readFileSync("scripts/nginx-entrypoint.sh", "utf8");
  assert.match(entrypoint, /AGENT_RUNTIME:-.*"replay"/);
  assert.match(entrypoint, /PATIENT_FRAME_ANCESTORS=.*http:\/\/localhost:3100\s+http:\/\/127\.0\.0\.1:3100/);
  assert.match(entrypoint, /envsubst '\$\{PATIENT_GATEWAY_UPSTREAM\} \$\{PATIENT_FRAME_ANCESTORS\}'/);
});

test("stage postMessage origin validation rejects untrusted referrers and never uses wildcard", () => {
  const loc = { origin: "http://localhost:3200", protocol: "http:", hostname: "localhost" };
  assert.equal(resolveStageParentOrigin("http://localhost:3100/stage", loc), "http://localhost:3100");
  assert.equal(resolveStageParentOrigin("http://127.0.0.1:3100/stage", loc), "http://127.0.0.1:3100");
  assert.equal(resolveStageParentOrigin("", loc), "http://localhost:3100");
  assert.equal(resolveStageParentOrigin("https://evil.example/frame", loc), null);
  assert.equal(resolveStageParentOrigin("", { origin: "https://clinic.example", protocol: "https:", hostname: "clinic.example" }), null);
  const appSource = readFileSync("src/App.tsx", "utf8");
  assert.doesNotMatch(appSource, /postMessage\([^)]*["']\*["']\)/);
});
