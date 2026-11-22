# Security Policy

## Supported Versions

OpenPACS `v0.1.0` accepts security reports against the latest commit on `main`.
Include the commit revision, affected service (`postgres`, `orthanc`, or `viewer`),
and minimal reproduction steps using the bundled synthetic phantom dataset.

## Reporting a Vulnerability

Report security issues privately to the repository maintainers rather than opening a
public issue. Replace this placeholder contact with your team's private security inbox
before publishing:

- `security@example.invalid`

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
