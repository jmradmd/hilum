import { useState } from "react";
import { DIALABLE_PHONES, resolveTelAction, type DialConfig, type Phone } from "./safety";

export function SafeTelLink({ phone, label, config, className }: {
  phone: Phone; label: string; config: DialConfig; className?: string
}) {
  const [tapped, setTapped] = useState(false);
  const action = resolveTelAction(phone, config);
  if (action.kind === "link") return <a className={className} href={action.href}>{label}</a>;
  return <>
    <button type="button" className={className} onClick={() => setTapped(true)}>{label}</button>
    {tapped && <span className="dial-notice" role="status" data-testid="safe-dial-notice">{action.message}</span>}
  </>;
}

// Phone numbers are digits and hyphens only, so they need no regex escaping.
const PHONE_PATTERN = new RegExp(`\\b(${DIALABLE_PHONES.join("|")})\\b`);

export function ContactText({ text, config }: { text: string; config: DialConfig }) {
  return <>{text.split(PHONE_PATTERN).map((part, i) =>
    DIALABLE_PHONES.includes(part)
      ? <SafeTelLink key={i} phone={part} label={part} config={config} className="inline-phone" />
      : part)}</>;
}
