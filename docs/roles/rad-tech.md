# Radiology Technologist

Files: `config/roles/arsenal/rad-tech/`

- `may_acknowledge: false`.
- Status updates: `arrived`, `exam_started`, `exam_completed`.
- Tools: worklist, order indication and protocol, allergies, relevant labs, screening record,
  exam status, ask radiologist.
- Cannot select protocols, interpret images, or disclose results.
- Protocol questions and failed screening go to the covering radiologist.

| Modality | Key screening |
|---|---|
| CT | Pregnancy, iodinated contrast allergy, kidney function, metformin, IV access |
| MRI | Implants and devices (MR Conditional), safety zones, gadolinium kidney function and allergy, pregnancy, sedation needs |
| US | Fasting, full bladder, transvaginal consent and chaperone |
| X-Ray / Fluoro | Pregnancy, contrast choice and allergy, aspiration risk, fasting, dose tracking |

Thresholds point to `institution_settings.*`. ACR defaults are noted in each file.
