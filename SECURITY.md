# Security Policy

## Supported Versions

OpenPACS + Hilum v0.1.0 / v0.2.0 accept security reports. Include the affected
version, commit revision, service and minimal steps using synthetic data.

## Reporting a Vulnerability

Report vulnerabilities privately through
[GitHub Security Advisories](https://github.com/jmradmd/hilum/security/advisories/new).

Never attach real patient data, protected health information (PHI), or real credentials
to a vulnerability report.

## Local Security Baseline

- **Localhost-only default binding:** `docker-compose.yml` binds all host ports to
  `127.0.0.1` via `OPENPACS_BIND`. Do not expose this v0.1.0 baseline directly to an
  untrusted network without TLS termination and institutional authentication.
- **No committed secrets:** Local credentials (`POSTGRES_PASSWORD`,
  `ORTHANC_ADMIN_PASSWORD`, `ORTHANC_DB_PASSWORD`) are generated into a git-ignored
  `.env` file (`0600`) by `scripts/gen_env.py`.
- **Read-only DICOMweb proxy in viewer:** The OHIF nginx proxy exposes only `GET`/`HEAD`
  for `/dicom-web` and `/wado`, injects Orthanc Basic Auth server-side, strips
  `WWW-Authenticate`, and sets `Cross-Origin-Opener-Policy`, `Cross-Origin-Embedder-Policy`,
  and `Referrer-Policy` headers.
- **Synthetic imaging only:** The bundled dataset in `data/sample-study/` is a
  30-slice synthetic phantom with zero real patient data.
- **Secret scanning:** Run `make scan-secrets` (`gitleaks`) before sharing changes.
