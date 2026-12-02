/**
 * Presentational brand showcase and illustrative underwriting specimen for the signed-out entry stage.
 * Strictly non-interactive (no buttons, links, inputs, or ARIA roles) so first-screen control counts
 * and signed-out financial-view isolation remain intact.
 */
export function GateShowcase() {
  return (
    <aside className="gateShowcase" aria-label="Spreadline underwriting workspace overview">
      <div className="gateBrandRow">
        <div className="gateBrandMark" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="22" height="22">
            <path d="M2 5h13v4H2zm7 5h13v4H9zM2 15h13v4H2z" fill="currentColor" />
          </svg>
        </div>
        <div className="gateBrandText">
          <span className="gateWordmark">Spreadline</span>
          <span className="gateBrandScope">Commercial · Consumer · SBA</span>
        </div>
      </div>

      <div className="gateHero">
        <p className="gateHeroTitle">Credit underwriting, traced to the dollar.</p>
        <p className="gateHeroLead">
          Spread multi-period borrower statements, test coverage against policy floors, and preserve
          every revision inside an owner-isolated ledger.
        </p>
      </div>

      <div className="gateSpecimenStage">
        <div className="gateSpecimenShell">
          <div className="gateSpecimenCore">
            <div className="gateSpecimenTop">
              <div className="gateSpecimenIdentity">
                <span className="gateSpecimenDot" aria-hidden="true" />
                <span className="gateSpecimenBorrower">Alpine Fabrication Co.</span>
                <span className="gateSpecimenTag">Specimen</span>
              </div>
              <span className="gateSpecimenPrecision">34-DIGIT DECIMAL</span>
            </div>

            <div className="gateLedger" aria-hidden="true">
              <div className="gateLedgerHead">
                <span>Statement line</span>
                <span>FY 2024</span>
                <span>FY 2025</span>
                <span>Proposed</span>
              </div>
              <div className="gateLedgerRow">
                <span>Net revenue</span>
                <span>$4,180,000</span>
                <span>$4,625,000</span>
                <span>$4,890,000</span>
              </div>
              <div className="gateLedgerRow gateLedgerBand">
                <span>Operating expense</span>
                <span>$3,548,000</span>
                <span>$3,891,000</span>
                <span>$4,042,000</span>
              </div>
              <div className="gateLedgerRow gateLedgerHighlight">
                <span>Adjusted EBITDA</span>
                <span>$632,000</span>
                <span>$734,000</span>
                <span>$848,000</span>
              </div>
              <div className="gateLedgerRow">
                <span>Total debt service</span>
                <span>$445,070</span>
                <span>$436,905</span>
                <span>$460,870</span>
              </div>
            </div>

            <div className="gateChartBlock" aria-hidden="true">
              <div className="gateChartMeta">
                <span>Business DSCR trajectory</span>
                <strong>1.84x vs 1.25x floor</strong>
              </div>
              <svg
                className="gateChartSvg"
                viewBox="0 0 360 74"
                preserveAspectRatio="none"
              >
                <defs>
                  <linearGradient id="gate-curve-fill" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="currentColor" stopOpacity="0.24" />
                    <stop offset="100%" stopColor="currentColor" stopOpacity="0.0" />
                  </linearGradient>
                </defs>
                <line
                  x1="0"
                  y1="52"
                  x2="360"
                  y2="52"
                  className="gateFloorLine"
                />
                <path
                  d="M 12 44 C 78 44, 122 28, 182 26 C 244 24, 294 14, 348 11 L 348 72 L 12 72 Z"
                  fill="url(#gate-curve-fill)"
                />
                <path
                  d="M 12 44 C 78 44, 122 28, 182 26 C 244 24, 294 14, 348 11"
                  fill="none"
                  className="gateCurvePath"
                />
                <circle cx="12" cy="44" r="3.5" className="gateCurveNode" />
                <circle cx="182" cy="26" r="3.5" className="gateCurveNode" />
                <circle cx="348" cy="11" r="4.5" className="gateCurveNodeActive" />
              </svg>
            </div>

            <dl className="gateMetricStrip">
              <div className="gateMetricItem">
                <dt>Business DSCR</dt>
                <dd>
                  <strong>1.84x</strong>
                  <span className="gateMetricBadge">Pass</span>
                </dd>
              </div>
              <div className="gateMetricItem">
                <dt>Global DSCR</dt>
                <dd>
                  <strong>1.56x</strong>
                  <span className="gateMetricBadge">Pass</span>
                </dd>
              </div>
              <div className="gateMetricItem">
                <dt>Fixed Charge</dt>
                <dd>
                  <strong>1.41x</strong>
                  <span className="gateMetricBadge">Pass</span>
                </dd>
              </div>
            </dl>
          </div>
        </div>

        <div className="gateSeal" aria-hidden="true">
          <span className="gateSealCode">REV 04</span>
          <span className="gateSealLabel">Immutable audit trail · Owner-isolated</span>
        </div>
      </div>

      <ul className="gateAssurances">
        <li>Owner-scoped Postgres RLS</li>
        <li>Tab-isolated session</li>
        <li>Exact decimal arithmetic</li>
      </ul>
    </aside>
  );
}
