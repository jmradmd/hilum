# OpenPACS `v0.1.0`

Minimal, self-contained open-source PACS baseline combining **PostgreSQL 16**, **Orthanc** (DICOM + DICOMweb), and **OHIF Viewer v3**.

> **Regulatory Notice:** Not FDA-cleared — research and evaluation use.
>
> **Synthetic Data Notice:** The bundled DICOM series in `data/sample-study/` is a 30-slice synthetic phantom (`3.9 MB`) with zero real patient data and zero protected health information (PHI). Do not load real PHI into a default local deployment.

## Architecture

```text
                    +-------------------------------------+
                    |  OHIF Viewer v3 (ohif/app:v3.12.17) |
Browser :3000 ----> |  nginx SPA + /app-config.js         |
                    |  Basic-Auth proxy: /dicom-web,/wado |
                    +------------------+------------------+
                                       | HTTP (internal network)
                                       v
                    +-------------------------------------+
DICOM DIMSE :4242 ->|  Orthanc (orthancteam/orthanc:26.11)|
REST / API  :8042 ->|  Official unmodified image (GPLv3)  |
                    |  DICOMweb enabled + local file store|
                    +------------------+------------------+
                                       | SQL (orthanc DB)
                                       v
                    +-------------------------------------+
                    |  PostgreSQL 16 (postgres:16-alpine) |
                    |  Orthanc metadata index             |
                    +-------------------------------------+
```

## Quickstart

Prerequisites: Docker (with Compose v2), Python 3, `make`, and optionally `gitleaks` for secret scanning.

```bash
# 1. Generate local .env secrets and start Postgres + Orthanc + OHIF (< 45 s cold boot)
make up

# 2. Upload the bundled 30-slice synthetic phantom study (idempotent)
make seed

# 3. Verify Orthanc, OHIF (:3000), and proxied DICOMweb QIDO-RS
make smoke
```

Open [http://localhost:3000](http://localhost:3000) to browse and view the synthetic phantom study in OHIF.

To stop the stack or run the secret scan:

```bash
make down
make scan-secrets
```

## Services & Default Ports

All host ports bind to `127.0.0.1` by default (`OPENPACS_BIND` in `.env.example`).

| Service | Image | Host Port | Purpose |
| :--- | :--- | :--- | :--- |
| `viewer` | `ohif/app:v3.12.17` | `3000` | OHIF v3 SPA (`OpenPACS` branding) + read-only `/dicom-web` and `/wado` proxy |
| `orthanc` | `orthancteam/orthanc:26.11.0` | `8042` / `4242` | Orthanc HTTP/DICOMweb API and DICOM DIMSE SCP (`AET: OPENPACS`) |
| `postgres` | `postgres:16-alpine` | `5532` | PostgreSQL metadata index (`orthanc` database only) |

## Configuration

`make up` runs `scripts/gen_env.py`, which copies `.env.example` to a git-ignored `.env` (`chmod 600`) and fills three random hex secrets if blank:

- `POSTGRES_PASSWORD`
- `ORTHANC_ADMIN_PASSWORD`
- `ORTHANC_DB_PASSWORD`

Existing values in `.env` are never overwritten.

## License

OpenPACS source, configuration, and scripts in this repository are licensed under the [Apache License 2.0](LICENSE). Orthanc runs as an unmodified official container image (`orthancteam/orthanc:26.11.0`, GPLv3) in its own container boundary, and OHIF runs from the official prebuilt image (`ohif/app:v3.12.17`, MIT).
