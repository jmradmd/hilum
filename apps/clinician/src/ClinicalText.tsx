// Renders agent prose with **bold** segments as <strong>. Plain React text nodes only, so no markup
// from a message can ever reach the DOM, and no literal asterisk pairs are left on screen.
export function clinicalSegments(text: string): { text: string; bold: boolean }[] {
  return text
    .split(/\*\*([^*]+?)\*\*/g)
    .map((part, i) => ({ text: part.replace(/\*\*/g, ""), bold: i % 2 === 1 }))
    .filter((s) => s.text.length > 0);
}

export function ClinicalText({ text }: { text: string }) {
  return (
    <>
      {clinicalSegments(text).map((s, i) => (s.bold ? <strong key={i}>{s.text}</strong> : s.text))}
    </>
  );
}
