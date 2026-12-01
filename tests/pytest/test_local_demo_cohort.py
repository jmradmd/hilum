"""Verify the six seeded demo studies without relying on server-wide study totals."""
import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import httpx
import pytest
from pydicom import dcmread
from pydicom.datadict import dictionary_VR
from pydicom.uid import UID

ROOT = Path(__file__).resolve().parents[2]
spec = spec_from_file_location("fetch_assets", ROOT / "scripts/fetch_assets.py")
assert spec and spec.loader
assets = module_from_spec(spec)
spec.loader.exec_module(assets)
DICOM = "http://127.0.0.1:3000/dicom-web"
FHIR = "http://127.0.0.1:8888/fhir"
STUDY_TAGS = ("0020000D", "00080050", "00100020", "00080061", "00080020")
INSTANCE_TAGS = ("0020000D", "0020000E", "00080018")
ACCESSION = "urn:openpacs:synthetic:accession"
MRN = "urn:openpacs:synthetic:mrn"

# Path, accession suffix, audited study UID, series, SOPs (not frames).
REQUIRED = (
    ("a/duplex", "A001", "2.25.106828933299230927860245623211830043018", 4, 4),
    ("a/ctpa", "A002", "2.25.217428250297711885525422321936146339620", 1, 189),
    ("b/ctpa", "B001", "2.25.193699809292390621605462878773911168288", 1, 217),
    ("c/ct-abdpelvis", "C001", "2.25.32816404978747237876866242326013674973", 2, 180),
    ("d/mri-current", "D002", "2.25.339812623941248221255554995207735409444", 10, 195),
    ("d/mri-prior", "D001", "2.25.200915425000762181826725873665946514083", 10, 177),
)
MANIFEST = assets.load_manifest()


@cache
def chart(case):
    filename = MANIFEST["cases"][case]["fhir_bundle"]
    assert filename == f"case-{case.lower()}-fhir.json"
    bundle = json.loads((assets.SEED_DIR / filename).read_bytes())
    resources = {entry["request"]["url"]: entry["resource"] for entry in bundle["entry"]}
    assert len(resources) == len(bundle["entry"]), f"{filename}: duplicate resource"
    return resources


@dataclass(frozen=True)
class Study:
    path: str
    uid: str
    accession: str
    mrn: str
    modality: str
    image: str
    patient: str
    started: str
    series: dict[str, int]
    count: int

    @property
    def header(self):
        date = self.started[:10].replace("-", "")
        return self.uid, self.accession, self.mrn, self.modality, date


def identifiers(resource, system):
    return [i["value"] for i in resource["identifier"] if i["system"] == system]


def series_counts(image):
    series = {s["uid"]: s["numberOfInstances"] for s in image["series"]}
    assert len(series) == len(image["series"]) == image["numberOfSeries"], image["id"]
    assert all(UID(uid).is_valid and type(n) is int and n > 0 for uid, n in series.items())
    assert sum(series.values()) == image["numberOfInstances"], image["id"]
    return series


def verify_chart(study, image, patient):
    label = f"{study.path} {study.uid}"
    assert f"{image['resourceType']}/{image['id']}" == study.image, label
    assert image["subject"]["reference"] == study.patient, f"{label}: subject"
    assert f"{patient['resourceType']}/{patient['id']}" == study.patient, label
    assert identifiers(patient, MRN) == [study.mrn], f"{label}: patient MRN"
    assert identifiers(image, ACCESSION) == [study.accession], f"{label}: accession"
    assert identifiers(image, "urn:dicom:uid") == [f"urn:oid:{study.uid}"], label
    assert [code["code"] for code in image["modality"]] == [study.modality], label
    assert datetime.fromisoformat(image["started"]) == datetime.fromisoformat(study.started), label
    assert series_counts(image) == study.series, f"{label}: FHIR series counts"


def expected_study(path, suffix, uid, series_total, count):
    rows = [r for r in MANIFEST["studies"] if r["path"] == path]
    assert len(rows) == 1, f"{path}: expected one manifest row, found {len(rows)}"
    row = rows[0]
    case = suffix[0]
    image_ref = f"ImagingStudy/syn-img-{suffix.lower()}"
    assert (row["case"], row["study_instance_uid"], row["accession_number"],
            row["fhir_imaging_study"], row["instance_count"]) == (
        case, uid, f"SYN-ACC-{suffix}", image_ref, count), path
    patient_ref = f"Patient/syn-patient-case{case.lower()}"
    image = chart(case)[image_ref]
    series = series_counts(image)
    assert (len(series), sum(series.values())) == (series_total, count), path
    study = Study(path, uid, row["accession_number"], row["patient_id"], row["modality"],
                  image_ref, patient_ref, image["started"], series, count)
    assert study.header[-1] == ("20260413" if path == "d/mri-prior" else "20261117"), path
    verify_chart(study, image, chart(case)[patient_ref])
    return study


STUDIES = {s.path: s for s in (expected_study(*row) for row in REQUIRED)}


def instance_map(study, rows):
    label = f"{study.path} {study.uid}"
    by_sop = {}
    for parent, series, sop in rows:
        assert parent == study.uid, f"{label}: wrong parent"
        assert isinstance(sop, str) and UID(sop).is_valid, f"{label}: invalid SOP {sop!r}"
        assert sop not in by_sop, f"{label}: duplicate SOP {sop}"
        by_sop[sop] = series
    assert len(by_sop) == study.count, f"{label}: SOP count"
    assert Counter(by_sop.values()) == study.series, f"{label}: DICOM series counts"
    return by_sop


def cached_instances(root, study):
    tags = ("StudyInstanceUID", "AccessionNumber", "PatientID", "Modality", "StudyDate",
            "SeriesInstanceUID", "SOPInstanceUID")
    for file in assets.dicom_files(root, study.path):
        ds = dcmread(file, stop_before_pixels=True, specific_tags=tags)
        assert tuple(ds[tag].value for tag in tags[:5]) == study.header, file
        yield ds.StudyInstanceUID, ds.SeriesInstanceUID, ds.SOPInstanceUID


@pytest.fixture(scope="module")
def prepared_sops(repo_root):
    prepared = None
    for base in dict.fromkeys((repo_root, repo_root.with_name("wt-staging"))):
        root = base / ".cache/dicom-prepared"
        assets.reject_symlinks(base, root)
        if root.exists():
            current = {p: instance_map(s, cached_instances(root, s)) for p, s in STUDIES.items()}
            if prepared is not None:
                assert current == prepared, f"{root}: prepared caches disagree"
            prepared = current
    return prepared


def test_tracked_cohort_and_available_headers(prepared_sops):
    assert len({s.uid for s in STUDIES.values()}) == 6
    assert len(set().union(*(s.series for s in STUDIES.values()))) == 28
    assert sum(s.count for s in STUDIES.values()) == 962
    if prepared_sops is not None:
        assert len(set().union(*prepared_sops.values())) == 962, "distinct prepared SOPs"


def dicom_values(row, tags):
    values = []
    for tag in tags:
        field = row[tag]["Value"]
        assert isinstance(field, list) and len(field) == 1, f"expected one value for {tag}"
        values.append(field[0])
    return tuple(values)


def get_json(client, url, study, **params):
    accept = "application/dicom+json" if url.startswith(DICOM + "/") else "application/fhir+json"
    try:
        response = client.get(url, params=params, headers={"Accept": accept}, follow_redirects=False)
    except httpx.RequestError as exc:
        raise AssertionError(f"{study.path} {study.uid}: GET {url}: {exc}") from exc
    assert response.status_code == 200, f"{study.path} {study.uid}: GET {response.url}"
    return response.json()


def instance_rows(client, study):
    rows = get_json(client, f"{DICOM}/studies/{study.uid}/instances", study,
                    limit=study.count + 1, includefield=INSTANCE_TAGS)
    assert isinstance(rows, list), f"{study.path} {study.uid}: QIDO instances"
    return [dicom_values(row, INSTANCE_TAGS) for row in rows]


class CohortReadback:
    """Keep a single local patient and instance inventory per run, independent of test order."""

    def __init__(self):
        self.patients = {}
        self.instances = {}

    def verify(self, client, study, prepared=None):
        label = f"{study.path} {study.uid}"
        rows = get_json(client, f"{DICOM}/studies", study, StudyInstanceUID=study.uid,
                        includefield=STUDY_TAGS)
        assert isinstance(rows, list) and len(rows) == 1, f"{label}: QIDO study count"
        assert dicom_values(rows[0], STUDY_TAGS) == study.header, f"{label}: QIDO header"
        image = get_json(client, f"{FHIR}/{study.image}", study)
        if study.patient not in self.patients:
            self.patients[study.patient] = get_json(client, f"{FHIR}/{study.patient}", study)
        verify_chart(study, image, self.patients[study.patient])

        if not self.instances:
            self.instances = {p: instance_rows(client, s) for p, s in STUDIES.items()}
        by_sop = instance_map(study, self.instances[study.path])
        for path, others in self.instances.items():
            if path != study.path:
                assert by_sop.keys().isdisjoint(sop for _, _, sop in others), (
                    f"{label}: SOP shared with {path}")
        if prepared is not None:
            assert by_sop == prepared[study.path], f"{label}: SOP/series differ from prepared headers"


@pytest.fixture(scope="module")
def live_readback():
    return CohortReadback()


@pytest.mark.live
@pytest.mark.parametrize("path", STUDIES)
def test_live_local_demo_cohort(path, client, live_readback, prepared_sops):
    live_readback.verify(client, STUDIES[path], prepared_sops)


def dicom_json(tags, values):
    return {tag: {"vr": dictionary_VR(int(tag, 16)), "Value": [value]}
            for tag, value in zip(tags, values, strict=True)}


def mock_study(header, series):
    instances = [dicom_json(INSTANCE_TAGS, (header[0], series_uid, f"{series_uid}.{i}"))
                 for series_uid, count in series.items() for i in range(1, count + 1)]
    return dicom_json(STUDY_TAGS, header), instances


def mock_transport(inventory, resources):
    def respond(request):
        url = request.url
        assert request.method == "GET" and url.host == "127.0.0.1"
        if url.port == 8888 and url.path.startswith("/fhir/"):
            return httpx.Response(200, json=resources[url.path.removeprefix("/fhir/")])
        assert url.port == 3000
        if url.path == "/dicom-web/studies":
            study = inventory.get(url.params["StudyInstanceUID"])
            return httpx.Response(200, json=[study[0]] if study else [])
        _, prefix, studies, uid, instances = url.path.split("/")
        assert (prefix, studies, instances) == ("dicom-web", "studies", "instances")
        expected = next(s for s in STUDIES.values() if s.uid == uid)
        assert url.params["limit"] == str(expected.count + 1)
        assert set(url.params.get_list("includefield")) == set(INSTANCE_TAGS)
        rows = inventory[uid][1] if uid in inventory else []
        return httpx.Response(200, json=rows[:int(url.params["limit"])])

    return httpx.MockTransport(respond)


@pytest.fixture
def mock_stores():
    inventory = {s.uid: mock_study(s.header, s.series) for s in STUDIES.values()}
    resources = {ref: r for case in "ABCD" for ref, r in chart(case).items()}
    return inventory, resources


def verify_mock_cohort(stores):
    reader = CohortReadback()
    with httpx.Client(transport=mock_transport(*stores), trust_env=False) as client:
        for study in STUDIES.values():
            reader.verify(client, study)


PHANTOM = ("2.25.101", "PHANTOM", "PHANTOM", "CT", "20261117")


def test_mock_cohort_allows_unrelated_studies(mock_stores):
    inventory, _ = mock_stores
    inventory[PHANTOM[0]] = mock_study(PHANTOM, {"2.25.102": 1})
    verify_mock_cohort(mock_stores)


@pytest.mark.parametrize(("fault", "path", "reason"), [
    ("empty", "a/duplex", "QIDO study count"),
    ("phantom-only", "a/duplex", "QIDO study count"),
    ("missing-prior", "d/mri-prior", "QIDO study count"),
    ("short-one-sop", "d/mri-prior", "SOP count"),
    ("swapped-accessions", "d/mri-current", "QIDO header"),
    ("negative-a-cta", "a/ctpa", "QIDO study count"),
])
def test_rejects_malformed_inventory(mock_stores, fault, path, reason):
    inventory, _ = mock_stores
    study = STUDIES[path]
    if fault in {"empty", "phantom-only"}:
        inventory.clear()
    if fault == "missing-prior":
        del inventory[study.uid]
    if fault in {"missing-prior", "phantom-only"}:
        inventory[PHANTOM[0]] = mock_study(PHANTOM, {"2.25.102": 1})
    if fault == "short-one-sop":
        inventory[study.uid][1].pop()
    if fault == "swapped-accessions":
        current = inventory[study.uid][0]
        prior = inventory[STUDIES["d/mri-prior"].uid][0]
        current["00080050"], prior["00080050"] = prior["00080050"], current["00080050"]
    if fault == "negative-a-cta":
        del inventory[study.uid]
        negative, = (r for r in MANIFEST["alternate_studies"] if r["path"] == "a/ctpa-negative")
        uid = negative["study_instance_uid"]
        header = (uid, negative["accession_number"], negative["patient_id"], "CT", study.header[-1])
        inventory[uid] = mock_study(header, {"2.25.103": negative["instance_count"]})
    with pytest.raises(AssertionError, match=rf"{path} .*: {reason}"):
        verify_mock_cohort(mock_stores)


def test_rejects_sop_reused_between_studies(mock_stores):
    inventory, _ = mock_stores
    duplex = inventory[STUDIES["a/duplex"].uid][1]
    prior = inventory[STUDIES["d/mri-prior"].uid][1]
    prior[0]["00080018"] = duplex[0]["00080018"]
    with pytest.raises(AssertionError, match="a/duplex .*: SOP shared with d/mri-prior"):
        verify_mock_cohort(mock_stores)


def test_rejects_misbound_chart_with_complete_images(mock_stores):
    _, resources = mock_stores
    prior = STUDIES["d/mri-prior"].image
    resources[prior] = {**resources[prior], "subject": {"reference": STUDIES["b/ctpa"].patient}}
    with pytest.raises(AssertionError, match="d/mri-prior .*: subject"):
        verify_mock_cohort(mock_stores)


@pytest.mark.parametrize("store", ["DICOM", "FHIR"])
def test_rejects_wrong_series_counts_with_correct_total(mock_stores, store):
    inventory, resources = mock_stores
    prior = STUDIES["d/mri-prior"]
    if store == "DICOM":
        rows = inventory[prior.uid][1]
        rows[0]["0020000E"] = rows[-1]["0020000E"]
    else:
        series = [s.copy() for s in resources[prior.image]["series"]]
        series[0]["numberOfInstances"] -= 1
        series[-1]["numberOfInstances"] += 1
        resources[prior.image] = {**resources[prior.image], "series": series}
    with pytest.raises(AssertionError, match=rf"d/mri-prior .*: {store} series counts"):
        verify_mock_cohort(mock_stores)


def test_unreachable_store_fails_readback():
    def offline(request):
        raise httpx.ConnectError("mock connection refused", request=request)

    with httpx.Client(transport=httpx.MockTransport(offline)) as client:
        with pytest.raises(AssertionError, match="a/duplex .*mock connection refused"):
            CohortReadback().verify(client, STUDIES["a/duplex"])
