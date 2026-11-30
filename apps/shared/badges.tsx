// SPDX-License-Identifier: Apache-2.0
import React from "react";
import {
  CHAOS_OFFLINE_BADGE,
  REGULATORY_NOTICE,
  REPLAY_BADGE,
  SYNTHETIC_BADGE,
} from "./clinical-strings";

export interface RegulatoryBarProps {
  readonly demoMode?: "live" | "local" | "replay" | string;
  readonly chaosOffline?: boolean;
  readonly activeModel?: string | null;
  readonly rightSlot?: React.ReactNode;
}

export function RegulatoryBar({
  demoMode,
  chaosOffline = false,
  activeModel = null,
  rightSlot = null,
}: RegulatoryBarProps): React.ReactElement {
  return (
    <div className="regulatory-bar" role="region" aria-label="Regulatory and synthetic data notice">
      <div className="regulatory-bar-badges">
        <span className="badge synthetic" data-testid="badge-synthetic">
          {SYNTHETIC_BADGE}
        </span>
        {demoMode === "replay" && (
          <span className="badge replay" data-testid="badge-replay">
            {REPLAY_BADGE}
          </span>
        )}
        {chaosOffline ? (
          <span className="badge chaos" data-testid="badge-chaos-offline">
            {CHAOS_OFFLINE_BADGE}
          </span>
        ) : activeModel ? (
          <span className="badge provenance" data-testid="badge-ai-provenance">
            {`AI draft · ${activeModel}`}
          </span>
        ) : null}
        <span data-testid="regulatory-notice">{REGULATORY_NOTICE}</span>
      </div>
      {rightSlot ? <div className="regulatory-bar-actions">{rightSlot}</div> : null}
    </div>
  );
}
