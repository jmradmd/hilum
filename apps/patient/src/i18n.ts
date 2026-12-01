import { CLINICAL_STRINGS, LOCALE_LIBRARIES } from "../../shared/clinical-strings";

// Patient-facing copy for one language. Locale packs keep the English structure
// (item ids, option ids, red_flag flags), so they share the English shape.
export type PatientStrings = typeof CLINICAL_STRINGS;
type Libraries = Readonly<Record<string, unknown>>;

// Language names are shown in their own language so a patient can find theirs.
export const LANGUAGE_NAMES: Readonly<Record<string, string>> = {
  en: "English", ja: "日本語", es: "Español", "zh-Hans": "简体中文", "pt-BR": "Português (Brasil)", fr: "Français",
  de: "Deutsch", it: "Italiano", ko: "한국어", sw: "Kiswahili", vi: "Tiếng Việt", th: "ไทย", id: "Bahasa Indonesia",
  ar: "العربية",
};
// Right-to-left scripts. The page direction follows the chosen language.
const RTL = new Set(["ar"]);
export function textDirection(locale: string): "rtl" | "ltr" {
  return RTL.has(locale) ? "rtl" : "ltr";
}
const STORAGE_KEY = "hilum.patient.locale";

// Only English and the clinically approved packs shipped in clinical-strings.ts.
export function availableLocales(libraries: Libraries = LOCALE_LIBRARIES): string[] {
  return ["en", ...Object.keys(libraries)];
}

export function resolveLocale(requested: string | null | undefined, libraries: Libraries = LOCALE_LIBRARIES): string {
  return requested && Object.prototype.hasOwnProperty.call(libraries, requested) ? requested : "en";
}

export function stringsFor(locale: string, libraries: Libraries = LOCALE_LIBRARIES): PatientStrings {
  const library = Object.prototype.hasOwnProperty.call(libraries, locale) ? libraries[locale] : undefined;
  return (library as PatientStrings | undefined) ?? CLINICAL_STRINGS;
}

// ?lang=ja in the check-in link wins; otherwise the patient's last choice on this device.
export function readRequestedLocale(): string | null {
  const fromUrl = new URLSearchParams(window.location.search).get("lang");
  if (fromUrl) return fromUrl;
  try { return window.localStorage.getItem(STORAGE_KEY); } catch { return null; }
}

export function rememberLocale(locale: string) {
  try { window.localStorage.setItem(STORAGE_KEY, locale); } catch { /* private mode: keep the choice for this page only */ }
}
