"""Service identities and the lookup warning shared by the gateway and verifier."""
PATIENT = "{{context.patientId}}"
LOOKUP_UNAVAILABLE = "Live case status unavailable"
SERVICES = (
    {"id": "hilum-patient-view", "hook": "patient-view", "title": "Imaging follow-up",
     "description": "Review active imaging follow-up and outstanding clinician receipts.",
     "prefetch": {"patient": f"Patient/{PATIENT}", "studies": f"ImagingStudy?patient={PATIENT}",
                  "requests": f"ServiceRequest?patient={PATIENT}"}},
    {"id": "hilum-order-sign", "hook": "order-sign", "title": "Imaging order review",
     "description": "Review chart evidence and critical findings relevant to the proposed orders.",
     "prefetch": {"patient": f"Patient/{PATIENT}", "allergies": f"AllergyIntolerance?patient={PATIENT}",
                  "observations": f"Observation?patient={PATIENT}&code=98979-8,33914-3,62238-1",
                  "medications": f"MedicationRequest?patient={PATIENT}"}},
)
