import { useEffect, useId, useRef, useState } from "react";
import type { Decision, Factor } from "../contracts";
import { isDecimal } from "../decimal";
import { fieldLabels as labels, periodLabel } from "../fieldCatalog";
import {
  fieldValueText,
  legacyFactorText as factorText,
  metricValueText,
  moneyMagnitudeText,
  moneyText,
  multipleText,
  WITH_CENTS,
} from "../format";
import { prototypeDisclaimer } from "../prototypeDisclaimer";
import { workspaceStorage } from "../transport";
import { useAnalysis } from "../useAnalysis";
import type { WorkspaceView } from "../workspaceSelectors";
import { queryWorkspace } from "../workspaceDom";
import { capacityFit, constraintLabels } from "./KpiTiles";

const COMMENT_LIMIT = 4000;

/** A policy line in the factor's own unit: "1.00x", "$0" or a category such as "stable". */
function lineText(factor: Factor, line: string | boolean | null): string {
  if (!isDecimal(line)) return String(line);
  return factor.name === "uca_positive" ? moneyText(line) : multipleText(line, []);
}

/** A recorded reason in plain words, from its factor's returned value, lines and flags. The server's own
 * message stays with it, unchanged. */
function reasonText(factor: Factor): string {
  const label = labels[factor.name] ?? factor.name,
    value = factorText(factor);
  if (factor.passed === null) return `${label}: ${value}; manual review is required.`;
  if (factor.decline_triggered) return `${label} of ${value} is below the decline floor of ${lineText(factor, factor.decline_threshold)}.`;
  const line = lineText(factor, factor.threshold);
  if (factor.comparison_operator === ">=") return `${label} of ${value} is below the minimum of ${line}.`;
  if (factor.comparison_operator === ">") return `${label} of ${value} does not exceed ${line}.`;
  return `${label} is ${value}; the policy requires ${line}.`;
}

const scopeSelector = '[aria-label="Model scope and policy limitations"]';

/** The model's scope and known gaps as plain paragraphs, for text that leaves the app. */
function scopeText(): string {
  const scope = queryWorkspace<HTMLElement>(scopeSelector);
  return scope
    ? Array.from(scope.querySelectorAll("p"), (p) => (p.textContent ?? "").replace(/\s+/g, " ").trim())
        .filter(Boolean)
        .join("\n\n")
    : "";
}

function memoStorageKey(view?: WorkspaceView): string {
  const subject = view?.analysisSubject?.key ?? view?.accepted?.mode ?? "session";
  return `spreadline.memo-comment.v1:${subject}`;
}

export function MemoView({
  decision,
  view,
}: {
  decision: Decision | null;
  view?: WorkspaceView;
}) {
  const body = useRef<HTMLDivElement>(null);
  const [copied, setCopied] = useState("");
  const { state: analysisState } = useAnalysis();
  const analysis = analysisState.status === "ready" ? analysisState.analysis : null;
  const commentId = useId();
  const storageKey = memoStorageKey(view);
  const [comment, setComment] = useState(() => workspaceStorage()?.getItem(storageKey) ?? "");

  useEffect(() => {
    setComment(workspaceStorage()?.getItem(storageKey) ?? "");
  }, [storageKey]);

  function updateComment(next: string) {
    const bounded = next.slice(0, COMMENT_LIMIT);
    setComment(bounded);
    try {
      const storage = workspaceStorage();
      if (bounded.trim()) storage?.setItem(storageKey, bounded);
      else storage?.removeItem(storageKey);
    } catch {
      /* Tab storage is optional; state remains live in memory. */
    }
  }

  // While the memo is shown, any print (the button or the browser's own command) opens the known gaps first and
  // restores them after, so they print even where print() returns before the page is captured.
  useEffect(() => {
    let restore: (() => void) | null = null;
    const open = () => {
      const details = queryWorkspace<HTMLDetailsElement>(`${scopeSelector} details`);
      if (!details || details.open) return;
      details.open = true;
      restore = () => (details.open = false);
    };
    const close = () => {
      restore?.();
      restore = null;
    };
    window.addEventListener("beforeprint", open);
    window.addEventListener("afterprint", close);
    return () => {
      window.removeEventListener("beforeprint", open);
      window.removeEventListener("afterprint", close);
    };
  }, []);

  const input = view?.input;
  const assessment = view?.assessment;
  const capacity = analysis?.debt_capacity;
  const fit = capacity ? capacityFit(capacity) : null;

  async function copyMemo() {
    try {
      const lines: string[] = ["Credit memo"];
      if (input) {
        lines.push(
          `Borrower: ${input.borrower_name} (${view?.modeLabel ?? "Commercial"} · ${view?.statusChip ?? "Session"})`,
        );
        if (assessment) {
          lines.push(
            `Assessment as of: ${assessment.assumptions_as_of} · Period: ${periodLabel(assessment.selected_period, 0)}`,
          );
        }
        lines.push(
          `Requested loan: ${fieldValueText(input.proposed_loan.amount, "USD")} at ${fieldValueText(input.proposed_loan.annual_rate, "%")} for ${fieldValueText(input.proposed_loan.term_months, "months")}`,
        );
      }
      if (decision) {
        lines.push(
          "",
          "Recommendation",
          `${decision.outcome[0].toUpperCase() + decision.outcome.slice(1)} for prototype demonstration based on the accepted inputs.`,
          "",
          "Primary factors considered",
          ...decision.factors.map(
            (f) =>
              `- ${labels[f.name]}: ${factorText(f)} — ${
                f.passed === null
                  ? "manual review required"
                  : f.passed
                    ? "meets configured policy"
                    : "does not meet configured policy"
              }`,
          ),
        );
        if (capacity && fit) {
          lines.push(
            "",
            "Debt capacity",
            `Binding constraint: ${constraintLabels[capacity.binding_constraint]} · Maximum principal: ${metricValueText(capacity.max_principal, "money", WITH_CENTS)} · ${
              fit === "fits"
                ? `Headroom: ${metricValueText(capacity.principal_headroom, "money", WITH_CENTS)}`
                : `Shortfall: ${moneyMagnitudeText(capacity.principal_headroom.raw_value ?? "0", WITH_CENTS)}`
            }`,
          );
        }
        lines.push("", "Recorded reasons");
        if (decision.reasons.length) {
          for (const r of decision.reasons) {
            const factor = decision.factors.find((f) => f.name === r.factor);
            lines.push(`- ${factor ? reasonText(factor) : r.message}`);
          }
        } else {
          lines.push("No reasons beyond the factors above.");
        }
      } else {
        lines.push("", "No current decision is available.");
      }
      if (comment.trim()) {
        lines.push("", "Analyst commentary (tab-local note)", comment.trim());
      }
      lines.push("", prototypeDisclaimer);
      const limits = scopeText();
      const full = limits ? `${lines.join("\n")}\n\n${limits}` : lines.join("\n");
      await navigator.clipboard.writeText(full);
      setCopied("Copied the memo as text.");
    } catch {
      setCopied("The memo couldn't be copied here. Select its text and copy it instead.");
    }
  }

  return (
    <section className="panel memo">
      <h2>Credit memo</h2>
      {decision && (
        <div className="actions">
          <button type="button" onClick={() => void copyMemo()}>
            Copy memo as text
          </button>
          <button type="button" onClick={() => window.print()}>
            Print memo
          </button>
          <span role="status">{copied}</span>
        </div>
      )}
      <div ref={body}>
        {decision ? (
          <>
            {input && (
              <dl className="memoSummary">
                <div>
                  <dt>Borrower</dt>
                  <dd>{input.borrower_name}</dd>
                </div>
                {assessment && (
                  <div>
                    <dt>Assessment & period</dt>
                    <dd>
                      As of {assessment.assumptions_as_of} ·{" "}
                      {periodLabel(assessment.selected_period, 0)}
                    </dd>
                  </div>
                )}
                <div>
                  <dt>Proposed request</dt>
                  <dd>
                    {fieldValueText(input.proposed_loan.amount, "USD")} ·{" "}
                    {fieldValueText(input.proposed_loan.annual_rate, "%")} ·{" "}
                    {fieldValueText(input.proposed_loan.term_months, "months")}
                  </dd>
                </div>
                {view?.statusChip && (
                  <div>
                    <dt>Record status</dt>
                    <dd>{view.statusChip}</dd>
                  </div>
                )}
              </dl>
            )}
            <h3>Recommendation</h3>
            <p>
              {decision.outcome[0].toUpperCase() + decision.outcome.slice(1)}{" "}
              for prototype demonstration based on the accepted inputs.
            </p>
            <h3>Primary factors considered</h3>
            <ul>
              {decision.factors.map((f) => (
                <li key={f.name}>
                  {labels[f.name]}: {factorText(f)} —{" "}
                  {f.passed === null
                    ? "manual review required"
                    : f.passed
                      ? "meets configured policy"
                      : "does not meet configured policy"}
                </li>
              ))}
            </ul>
            {capacity && fit && (
              <>
                <h3>Debt capacity</h3>
                <p>
                  Binding constraint:{" "}
                  <strong>{constraintLabels[capacity.binding_constraint]}</strong> ·
                  Max principal{" "}
                  {metricValueText(capacity.max_principal, "money", WITH_CENTS)} ·{" "}
                  {fit === "fits"
                    ? `Principal headroom ${metricValueText(capacity.principal_headroom, "money", WITH_CENTS)}`
                    : `Principal shortfall ${moneyMagnitudeText(capacity.principal_headroom.raw_value ?? "0", WITH_CENTS)}`}
                </p>
              </>
            )}
            <h3>Recorded reasons</h3>
            {decision.reasons.length ? (
              <ul>
                {decision.reasons.map((r, i) => {
                  const factor = decision.factors.find((f) => f.name === r.factor);
                  return factor ? (
                    <li key={i}>
                      {reasonText(factor)}
                      <details className="recordedMessage">
                        <summary>Recorded message</summary>
                        {r.message}
                      </details>
                    </li>
                  ) : (
                    <li key={i}>{r.message}</li>
                  );
                })}
              </ul>
            ) : (
              <p>No reasons beyond the factors above.</p>
            )}
            <div className="memoCommentary">
              <label htmlFor={commentId}>
                Analyst commentary (tab-local only)
              </label>
              <textarea
                id={commentId}
                rows={3}
                maxLength={COMMENT_LIMIT}
                placeholder="Add underwriting context or mitigants for copy/print (never sent to the server)"
                value={comment}
                onChange={(event) => updateComment(event.target.value)}
              />
              <small>
                Kept in this browser tab only; never sent to the server or saved
                in case revisions · {comment.length} / {COMMENT_LIMIT}
              </small>
            </div>
          </>
        ) : (
          <p>No current decision is available.</p>
        )}
        <p className="fine">{prototypeDisclaimer}</p>
      </div>
    </section>
  );
}
