"""Report communication macros over verified events, and preliminary Basic Text SR encoding."""

from base64 import b64encode
from datetime import UTC, datetime
from io import BytesIO

from pydicom import dcmwrite
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import BasicTextSRStorage, ExplicitVRLittleEndian, generate_uid

from .consult import POLICY, SYSTEM_SENDER, milestone
from .turns import STRINGS


def communication_summary(thread, messages):
    """Render only signed event facts, never chat prose or an inferred receipt."""
    tid = thread["thread_id"]
    if any(m["thread_id"] != tid for m in messages):
        raise ValueError("Mixed thread proof")
    initial = next((m for m in reversed(messages) if m["type"] == "finding"
                    and m["sender"]["role"] == "radiologist" and m["sender"]["actor_type"] == "human"
                    and m["body"]["accession"] == thread["accession"]), None)
    if not initial:
        raise ValueError("No matching signed finding")

    def stamp(message):
        value = datetime.fromisoformat(message["created_at"])
        if value.tzinfo is None:
            raise ValueError("Proof lacks timezone")
        return value.astimezone(UTC)

    start = stamp(initial)
    outcomes, ids = [], [initial["message_id"]]
    audience = initial["visibility"].get("roles")
    recipient = ", ".join(r.replace("_", " ") for r in audience) if audience else "the clinical thread participants"
    verbal = None
    for msg in messages[messages.index(initial)+1:]:
        kind, body, actor = msg["type"], msg["body"], msg["sender"]
        when = stamp(msg)
        code = body.get("code") if kind == "status" else None
        if code == "result_communicated" and actor["actor_type"] == "human" and actor["role"] in {
                "radiologist", "ordering_provider", "covering_provider"}:
            role = actor["role"]
            if role in POLICY["accountable_roles"]:
                who = body.get("actor_display") or actor["participant_id"]
            else:
                # The signing radiologist is the attester, not the recipient.
                who = "a clinician"
                role = "recipient not independently identified"
            note = body.get("note", "").casefold()
            event = "result communication attested by clinician"
            if note.startswith("rad_noted:") or any(k in note for k in ("verbally", "by phone", "in person", "reading room")):
                verbal = (msg, STRINGS["verbal_consult_report_template"].format(
                    recipient=who, role=role.replace("_", " "), time=when.strftime("%H:%M:%S UTC"),
                    date=when.date(), verification_ref=msg["message_id"]))
        elif (code == "acknowledged" and actor["role"] in POLICY["accountable_roles"] and
              body.get("actor_display", "").strip() and body.get("actor_credential") in POLICY["accountable_credentials"]):
            event = f"receipt acknowledged by {body['actor_display']}, {body['actor_credential']}"
        elif kind == "safety_net" and actor == SYSTEM_SENDER:
            event = "emergency safety instructions triggered"
            if body.get("item_id") == "sn.emergency_now" or body.get("instruction") == STRINGS["items"]["sn.emergency_now"]["instruction"]:
                event = "911 emergency safety instruction issued"
        elif code == "escalated":
            event = "clinical escalation recorded"
        elif kind == "answer" and actor["actor_type"] == "human":
            event = f"{actor['role'].replace('_', ' ')} replied"
        elif code == "reminder" and actor == SYSTEM_SENDER and (match := milestone(msg)):
            event = "simulated outreach milestone " + match[1]
        else:
            continue
        minutes = round((when-start).total_seconds()/60)
        outcomes.append(f"{event} at {when:%Y-%m-%d %H:%M:%S UTC} ({minutes:+d} min)")
        ids.append(msg["message_id"])
    if not outcomes:
        raise ValueError("No verified communication outcome")
    timeline = STRINGS["communication_timeline_template"].format(
        recipient=recipient, initial_time=start.strftime("%H:%M:%S UTC"), date=start.date(),
        outcome_summary="; ".join(outcomes), verification_ref=ids[-1])
    return {"communication_timeline_template": timeline, "verbal_consult_report_template": verbal[1] if verbal else None,
            "communication_statement": verbal[1] if verbal else timeline, "verification_refs": ids,
            "verification_ref": verbal[0]["message_id"] if verbal else ids[-1], "thread_id": tid}


def code(value, scheme, meaning):
    item = Dataset()
    item.CodeValue, item.CodingSchemeDesignator, item.CodeMeaning = value, scheme, meaning
    return [item]


def dicom_sr(report):
    stamp = datetime.now(UTC)
    doc = Dataset()
    doc.file_meta = FileMetaDataset()
    doc.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    doc.SOPClassUID = BasicTextSRStorage
    doc.SOPInstanceUID, doc.SeriesInstanceUID = generate_uid(), generate_uid()
    doc.StudyInstanceUID = report["study_instance_uid"]
    doc.Modality, doc.SeriesNumber, doc.InstanceNumber = "SR", 1, 1
    doc.SpecificCharacterSet = "ISO_IR 192"
    doc.AccessionNumber = report["accession"] or ""
    doc.PatientName = doc.PatientID = doc.PatientBirthDate = doc.PatientSex = ""
    doc.StudyDate = doc.StudyTime = doc.StudyID = doc.ReferringPhysicianName = ""
    doc.Manufacturer = "OpenPACS"
    doc.ReferencedPerformedProcedureStepSequence = []
    doc.PerformedProcedureCodeSequence = []
    doc.ContentDate, doc.ContentTime = stamp.strftime("%Y%m%d"), stamp.strftime("%H%M%S")
    doc.CompletionFlag, doc.VerificationFlag, doc.PreliminaryFlag = "PARTIAL", "UNVERIFIED", "PRELIMINARY"
    doc.ValueType, doc.ContinuityOfContent = "CONTAINER", "SEPARATE"
    doc.ConceptNameCodeSequence = code("18748-4", "LN", "Diagnostic imaging study")
    doc.ContentSequence = []
    for label, meaning, value in [
        ("FINDINGS", "Findings", report["findings"]),
        ("IMPRESSION", "Impression", report["impression"]),
        ("COMMUNICATION", "Communication", report["communication_statement"]),
    ]:
        if value:
            item = Dataset()
            item.RelationshipType, item.ValueType = "CONTAINS", "TEXT"
            item.ConceptNameCodeSequence = code(label, "99OPENPACS", meaning)
            item.TextValue = value
            doc.ContentSequence.append(item)
    stream = BytesIO()
    dcmwrite(stream, doc, enforce_file_format=True)
    return {"media_type": "application/dicom", "base64": b64encode(stream.getvalue()).decode()}
