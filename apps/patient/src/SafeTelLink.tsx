import { useState } from "react";
import { resolveTelAction, type DialConfig, type Phone } from "./safety";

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

export function ContactText({ text, config }: { text: string; config: DialConfig }) {
  return <>{text.split(/\b(911|555-0100)\b/).map((part, i) =>
    part === "911" || part === "555-0100"
      ? <SafeTelLink key={i} phone={part} label={part} config={config} className="inline-phone" />
      : part)}</>;
}
