# Third-Party Datasets, Models, and Open-Source Software Attributions

OpenPACS + Hilum (`jmradmd/hilum`) source code, configuration, schemas, and scripts authored in this repository are licensed under the **Apache License 2.0** (see [`LICENSE`](LICENSE)).

> **Regulatory & Data Notice:** Not FDA-cleared — research and evaluation use. All clinical scenarios (`SYNTHETIC-CASEA` through `SYNTHETIC-CASED`, plus reserve DICOM-only Case E using `SYN-MRN-000005` / `SYN-ACC-E001` / `SYNTHETIC-CASEE^Imogen`), patient records, identifiers, dates, and clinical narratives in this repository are **100% synthetic** (`SYNTHETIC DATA`) with zero protected health information (PHI). Prepared medical imaging studies are sourced exclusively from public, de-identified research datasets under Creative Commons Attribution licenses (`CC BY 4.0` and `CC BY 3.0`) and have been audited (`0/1,155` `BurnedInAnnotation=YES`, `0/1,155` `OverlayData`, visual contact-sheet review) to verify zero burned-in patient identifiers.

---

## 1. Public De-Identified Medical Imaging Datasets

### 1.1 FUMPE: Ferdowsi University of Mashhad Pulmonary Embolism Dataset
- **Used in:** Case A follow-up CT Pulmonary Angiography (`SYN-ACC-A002`, `PAT013` positive / `PAT024` negative) and Case B acute central/saddle pulmonary embolism (`SYN-ACC-B001`, `PAT005`).
- **License:** [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/)
- **Modifications:** Re-packaged into synthetic research accessions (`SYN-ACC-A002`, `SYN-ACC-B001`) with synthetic DICOM headers (`SYN-MRN-000001`, `SYN-MRN-000002`) and audited for zero burned-in annotations.
- **Dataset Citation:**
  > Masoudi, Mojtaba; Saadatmand-Tarzjan, Mahdi (2018). *FUMPE*. Figshare. Collection. https://doi.org/10.6084/m9.figshare.c.4107803
- **Publication Citation:**
  > Masoudi, M., Pourreza, H. R., Saadatmand-Tarzjan, M., Eftekhari, N., Zargar, F. S., & Rad, M. P. (2018). A new dataset of computed-tomography angiography images for computer-aided detection of pulmonary embolism. *Scientific Data*, 5, 180180. https://doi.org/10.1038/sdata.2018.180

### 1.2 ThrombUS+: Compression Ultrasound Dataset for Deep Vein Thrombosis
- **Used in:** Case A index outpatient lower-extremity venous duplex compression ultrasound (`SYN-ACC-A001`, right popliteal vein DVT compression clips).
- **License:** [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/)
- **Modifications:** Selected de-identified B-mode compression clips assigned synthetic DICOM identifiers (`SYN-MRN-000001`, `SYN-ACC-A001`) for evaluation of cross-agent imaging citation and key-image grounding.
- **Repository & Publication Citation:**
  > Didaskalou, S., Portokallidis, N., Tzatzimaki, K., Liapi, M., Moustakidis, N., Moustakidis, T., et al., & ThrombUS+ Consortium (2026). *A Dataset for Benchmarking Machine Learning Models for Autonomous Deep Vein Thrombosis Detection Based on Compression Ultrasound Videos*. In *Proceedings of the 19th International Joint Conference on Biomedical Engineering Systems and Technologies (HEALTHINF)*, pp. 853-862. https://doi.org/10.5220/0014741500004070 (Zenodo Records: https://zenodo.org/records/17659415, https://zenodo.org/records/17664207)

### 1.3 Adrenal-ACC-Ki67-Seg (via The Cancer Imaging Archive, TCIA)
- **Used in:** Case C abdominal/pelvic CT (`SYN-ACC-C001`, indeterminate right adrenal nodule follow-up scenario) and Case E abdominal CT (`SYN-ACC-E001`).
- **License:** [Creative Commons Attribution 4.0 International (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/)
- **Modifications:** Selected axial abdominal CT series re-headered with synthetic study/patient identifiers (`SYN-MRN-000003`, `SYN-ACC-C001`; `SYN-MRN-000005`, `SYN-ACC-E001`).
- **Dataset Citation:**
  > Moawad, A. W., Ahmed, A. A., ElMohr, M., Eltaher, M., Habra, M. A., Fisher, S., Perrier, N., Zhang, M., Fuentes, D., & Elsayes, K. (2023). *Voxel-level segmentation of pathologically-proven Adrenocortical carcinoma with Ki-67 expression (Adrenal-ACC-Ki67-Seg)* [Data set]. The Cancer Imaging Archive. https://doi.org/10.7937/1FPG-VM46

### 1.4 TCGA-LIHC: The Cancer Genome Atlas Liver Hepatocellular Carcinoma Collection (via TCIA)
- **Used in:** Case D multiphasic liver MRI current and 218-day prior comparison studies (`SYN-ACC-D002` and `SYN-ACC-D001`) for voice-activated hanging-protocol and scroll/VOI synchronization evaluation.
- **License:** [Creative Commons Attribution 3.0 Unported (CC BY 3.0)](https://creativecommons.org/licenses/by/3.0/)
- **Modifications:** Re-headered with synthetic identifiers (`SYN-MRN-000004`, `SYN-ACC-D001`, `SYN-ACC-D002`) and curated `SeriesDescription` phase labels (`T1 FLASH opposed-phase`, `T1 FLASH precontrast`, `T1 FLASH arterial`, `T1 FLASH portal`, `T1 FLASH delayed`) on repeated dynamic series via `scripts/fetch_assets.py`.
- **Dataset Citation:**
  > Erickson, B. J., Kirk, S., Lee, Y., Bathe, O., Kearns, M., Gerdes, C., Rieger-Christ, K., & Lemmerman, J. (2016). *The Cancer Genome Atlas Liver Hepatocellular Carcinoma Collection (TCGA-LIHC)* (Version 5) [Data set]. The Cancer Imaging Archive. https://doi.org/10.7937/K9/TCIA.2016.IMMQW8UQ
- **TCGA Research Network Acknowledgment:**
  > The results published or shown here are in whole or part based upon data generated by the TCGA Research Network: https://www.cancer.gov/tcga.

### 1.5 The Cancer Imaging Archive (TCIA)
- **Archive Citation:**
  > Clark, K., Vendt, B., Smith, K., Freymann, J., Kirby, J., Koppel, P., Moore, S., Phillips, S., Maffitt, D., Pringle, M., Tarbox, L., & Prior, F. (2013). The Cancer Imaging Archive (TCIA): Maintaining and Operating a Public Information Repository. *Journal of Digital Imaging*, 26(6), 1045-1057. https://doi.org/10.1007/s10278-013-9622-7

---

## 2. Containerized Clinical Platforms, Speech Models, and Libraries

| Component | Upstream Project / Source | License | Integration Boundary in OpenPACS + Hilum |
| :--- | :--- | :--- | :--- |
| **Orthanc DICOM / DICOMweb Server** | [`orthancteam/orthanc:26.11.0`](https://orthanc.uclouvain.be/hg/orthanc/) (Sébastien Jodogne, UCLouvain / Orthanc Team) | **GPLv3** core (with OpenSSL exception) + **AGPLv3** official plugins (DICOMweb, PostgreSQL) | Run strictly as an **unmodified official container image** in its own process and network boundary (`:8042` REST/DICOMweb, `:4242` DIMSE). Zero Orthanc or plugin source code is linked into or modified by this repository. |
| **OHIF Viewer v3** | [`ohif/app:v3.12.17`](https://github.com/OHIF/Viewers) (Open Health Imaging Foundation) | **MIT License** | Run from the official prebuilt container image (`:3000`), extended at runtime via a self-contained ES module (`openpacs/extension/` -> `/openpacs-ext/`) mounted read-only through nginx. |
| **WintEHR** | [`ultraub/WintEHR`](https://github.com/ultraub/WintEHR) (Johns Hopkins BIDS / ExCITE Informatics Platform, backed by HAPI FHIR R4 Apache-2.0) | **Apache License 2.0** | External local sandbox EHR (`:3400` UI, `:8000` API, `:8888/fhir` HAPI FHIR R4) integrated over standard FHIR R4 REST, SMART on FHIR OAuth2/PKCE (`S256`), and CDS Hooks 2.0 (`:8170`). |
| **SIIM Hackathon Cloud Sandbox** | [Society for Imaging Informatics in Medicine (SIIM)](https://siim.org/) | Hackathon Participant Terms | Optional remote FHIR R4/R5 and DICOMweb interoperability target (`integrations/siim/`), accessed strictly within `<=10 req/s` client rate limits and never scanned or load-tested. |
| **`faster-whisper` & Whisper `base.en`** | [`SYSTRAN/faster-whisper`](https://github.com/SYSTRAN/faster-whisper) (CTranslate2 conversion [`Systran/faster-whisper-base.en`](https://huggingface.co/Systran/faster-whisper-base.en) of [`openai/whisper-base.en`](https://github.com/openai/whisper)) | **MIT License** | Cached locally (`local_files_only=True`) inside `openpacs/asr` (`:8150`) for in-RAM radiology voice command transcription with zero audio disk writes and zero cloud audio egress. |
| **Clinical Terminology & Guidelines** | NIH/NLM RxNav API (RxNorm anticoagulant value set `0.2.0`), LOINC, SNOMED CT (research/demo subsets), ACR Actionable Findings (Larson et al., *JACR* 2014), Fleischner Society (MacMahon et al., *Radiology* 2017), ACR Incidental Adrenal Masses (Mayo-Smith et al., *JACR* 2017), Communication Error Taxonomy (Mashar et al., *JACR* 2025) | Public / Academic Citation | Referenced in deterministic rules and documentation (`config/`, `hilum/protocol/v1/rxnorm-anticoagulants.json`, `README.md`) with explicit primary-literature citations; non-FDA-cleared evaluation use only. |

---

## 3. Bundled Browser Dependencies (`openpacs/viewer/dist/extension.js`)

This `THIRD_PARTY.md` notice file accompanies any distribution of `openpacs/viewer/dist/` and preserves the complete MIT copyright, permission, and warranty notices for all third-party JavaScript packages bundled into `openpacs/viewer/dist/extension.js`.

### 3.1 `qrcode` (`1.5.4`)

```text
The MIT License (MIT)

Copyright (c) 2012 Ryan Day

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```

Includes upstream QRCode for JavaScript core (`qrcode/lib/core/qrcode.js`):

```text
QRCode for JavaScript

modified by Ryan Day for nodejs support
Copyright (c) 2011 Ryan Day

Copyright (c) 2009 Kazuhiko Arase
URL: http://www.d-project.com/

Licensed under the MIT license:
  http://www.opensource.org/licenses/mit-license.php

The word "QR Code" is registered trademark of
DENSO WAVE INCORPORATED
  http://www.denso-wave.com/qrcode/faqpatent-e.html
```

### 3.2 `react` (`18.3.1`), `react-dom` (`18.3.1`), and `scheduler` (`0.23.2`)

```text
MIT License

Copyright (c) Facebook, Inc. and its affiliates.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### 3.3 `ajv` (`8.17.1`)

```text
The MIT License (MIT)

Copyright (c) 2015-2021 Evgeny Poberezkin

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### 3.4 `dijkstrajs` (`1.0.3`)

```text
Dijkstra path-finding functions. Adapted from the Dijkstar Python project.

Copyright (C) 2008
  Wyatt Baldwin <self@wyattbaldwin.com>
  All rights reserved

Licensed under the MIT license.

  http://www.opensource.org/licenses/mit-license.php

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
