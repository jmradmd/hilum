export type JsonValue = null | boolean | number | string | JsonValue[] | JsonObject;
export interface JsonObject {
  [key: string]: JsonValue;
}

export type MessageType =
  | "finding" | "question" | "answer" | "symptom_report" | "proposal" | "order_draft"
  | "approval_request" | "approval" | "patient_instruction" | "status" | "safety_net"
  | "handoff" | "close";

export interface Sender {
  participant_id: string;
  actor_type: "human" | "agent" | "system";
  role: string;
}

export interface Authn {
  issuer: string;
  subject_sha256: string;
  auth_time: string;
  method: "oidc" | "dev_jwt" | "smart_pkce" | "link+dob";
}

export interface Visibility {
  scope: "clinical_only" | "all_participants";
  roles?: string[];
}

export interface Acknowledgment {
  required: boolean;
  accountable_roles: string[];
  timer: { source: "escalation_policy_category" | "scenario_timer"; id: string };
}

export interface DraftProvenance {
  kind: "agent_draft" | "plan_execution";
  source_message_id?: string;
  plan_id?: string;
}

export interface UnsignedEnvelope {
  contract_version: "1.1.0";
  message_id: string;
  thread_id: string;
  type: MessageType;
  sender: Sender;
  authn: Authn;
  visibility: Visibility;
  idempotency_key: string;
  created_at: string;
  sequence: number;
  nonce: string;
  body: JsonObject;
  in_reply_to?: string;
  ack?: Acknowledgment;
  provenance?: DraftProvenance;
  draft_provenance?: DraftProvenance;
}

export interface SignedEnvelope extends UnsignedEnvelope {
  signature: { alg: "EdDSA"; kid: string; jws: string };
}

export interface Thread {
  contract_version: "1.1.0";
  thread_id: string;
  accession: string;
  scenario_id: string;
  patient_ref: string;
  category: 1 | 2 | 3;
  state: "CREATED" | "DELIVERED" | "OPENED" | "ESCALATED" | "EXPIRED" | "ACKNOWLEDGED"
    | "ACTIONED" | "CLOSED";
  discloses_result: boolean;
  participants: Sender[];
  open_gates: {
    gate_type: "order_draft" | "patient_instruction" | "disclosure" | "handoff" | "contact_plan";
    target_id: string;
    subject_hash?: string;
  }[];
  created_at: string;
  updated_at: string;
}
