export function PhoneStatusBar({
  tone = "navy",
  className = "phone-status-bar",
}: {
  tone?: "navy" | "teal" | "light";
  className?: string;
}) {
  return (
    <div className={`${className} tone-${tone}`} aria-hidden="true">
      <span className="phone-time">9:41</span>
      <span className="phone-island" />
      <span className="phone-indicators">
        <svg width="15" height="11" viewBox="0 0 15 11" fill="currentColor" aria-hidden="true">
          <rect x="0" y="7" width="2.5" height="4" rx="0.7" />
          <rect x="4" y="5" width="2.5" height="6" rx="0.7" />
          <rect x="8" y="2.5" width="2.5" height="8.5" rx="0.7" />
          <rect x="12" y="0" width="2.5" height="11" rx="0.7" />
        </svg>
        <svg width="14" height="11" viewBox="0 0 16 12" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true">
          <path d="M1.5 4.2C5.2 1.1 10.8 1.1 14.5 4.2" />
          <path d="M4.1 7C6.3 5.1 9.7 5.1 11.9 7" />
          <circle cx="8" cy="10" r="1.1" fill="currentColor" stroke="none" />
        </svg>
        <svg width="22" height="11" viewBox="0 0 24 12" fill="none" aria-hidden="true">
          <rect x="0.75" y="1.25" width="19.5" height="9.5" rx="2.5" stroke="currentColor" strokeWidth="1.4" />
          <rect x="2.6" y="3.1" width="15.8" height="5.8" rx="1.2" fill="currentColor" />
          <path d="M21.8 4.2V7.8" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
        </svg>
      </span>
    </div>
  );
}
