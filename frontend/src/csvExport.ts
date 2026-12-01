import type { CommercialAnalysis } from "./analysisContracts";
import {
  derivedSpreadFacts,
  factLabels,
  fieldLabels,
  periodLabel,
} from "./fieldCatalog";
import { isDecimal } from "./decimal";
import { annualFields, type Assessment, type Input } from "./contracts";

/** Neutralize spreadsheet formula prefixes on non-numeric strings while keeping negative decimals numeric. */
export function csvCell(value: unknown): string {
  if (value === null || value === undefined) return "";
  let text = String(value);
  if (
    /^[=+@\t\r]/.test(text) ||
    (text.startsWith("-") && !isDecimal(text))
  ) {
    text = `'${text}`;
  }
  if (/[",\r\n]/.test(text)) {
    return `"${text.replace(/"/g, '""')}"`;
  }
  return text;
}

export function toCsv(
  headers: readonly string[],
  rows: readonly (readonly unknown[])[],
): string {
  const lines = [headers.map(csvCell).join(",")];
  for (const row of rows) lines.push(row.map(csvCell).join(","));
  return `${lines.join("\r\n")}\r\n`;
}

/** Identifier-only CSV filename (never embeds borrower names). */
export function safeCsvFilename(
  kind: "spread" | "schedule",
  caseId: string | null,
  revision: number | null,
  asOfDate: string | null,
): string {
  const clean = (raw: string) => raw.replace(/[^A-Za-z0-9_-]+/g, "-").replace(/^-+|-+$/g, "");
  const parts = ["spreadline", kind];
  if (caseId) parts.push(`case-${clean(caseId)}`);
  else parts.push("draft");
  if (revision !== null) parts.push(`r${revision}`);
  if (asOfDate) parts.push(clean(asOfDate));
  return `${parts.join("-")}.csv`;
}

export function downloadCsvFile(filename: string, csv: string): void {
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

export function buildSpreadCsv(
  input: Input,
  assessment: Assessment | null,
  analysis: CommercialAnalysis | null,
): string {
  const headers = [
    "Section",
    "Line item",
    "Period",
    "Raw value",
    "Reported value",
    "Common-size (% of receipts)",
    "YoY change",
    "Unit / Notes",
  ];
  const rows: unknown[][] = [];

  if (assessment) {
    rows.push(["Summary", "Outcome", assessment.selected_period.period_end, assessment.decision.outcome, assessment.decision.outcome.toUpperCase(), "", "", assessment.policy_snapshot.version]);
    rows.push(["Summary", "Illustrative score", assessment.selected_period.period_end, assessment.decision.score, assessment.decision.score, "", "", "Not a probability of default"]);
    const summaryFacts = [
      ["Business DSCR", assessment.current_facts.dscr, "multiple"],
      ["Global DSCR", assessment.current_facts.global_dscr, "multiple"],
      ["FCCR", assessment.current_facts.fccr, "multiple"],
      ["UCA cash flow", assessment.current_facts.uca_cash_flow, "USD"],
      ["EBITDA", assessment.current_facts.ebitda, "USD"],
      ["Business debt service", assessment.current_facts.debt_service, "USD"],
      ["Proposed annual payment", assessment.current_facts.proposed_annual_payment, "USD"],
    ] as const;
    for (const [label, metric, unit] of summaryFacts) {
      rows.push([
        "Current coverage",
        label,
        assessment.selected_period.period_end,
        metric.raw_value ?? "Not applicable",
        metric.reported_value ?? metric.raw_value ?? "Not applicable",
        "",
        "",
        unit,
      ]);
    }
  }

  if (analysis) {
    rows.push([
      "Debt capacity",
      "Binding constraint",
      analysis.selected_period.period_end,
      analysis.debt_capacity.binding_constraint,
      factLabels[analysis.debt_capacity.binding_constraint] ?? analysis.debt_capacity.binding_constraint,
      "",
      "",
      "Policy arithmetic",
    ]);
    rows.push([
      "Debt capacity",
      "Maximum principal",
      analysis.selected_period.period_end,
      analysis.debt_capacity.max_principal.raw_value ?? "Not applicable",
      analysis.debt_capacity.max_principal.reported_value ?? "Not applicable",
      "",
      "",
      "USD",
    ]);
    rows.push([
      "Debt capacity",
      "Principal headroom",
      analysis.selected_period.period_end,
      analysis.debt_capacity.principal_headroom.raw_value ?? "Not applicable",
      analysis.debt_capacity.principal_headroom.reported_value ?? "Not applicable",
      "",
      "",
      "USD",
    ]);
  }

  for (let i = 0; i < input.years.length; i++) {
    const year = input.years[i];
    const pLabel = periodLabel(year, i);
    const periodAnalysis = analysis?.periods[i];
    for (const key of annualFields) {
      const reported = assessment?.historical_spread[i]?.reported_financials[key] ?? "";
      const common = periodAnalysis?.common_size[key]?.raw_value ?? "";
      const change = periodAnalysis?.change_vs_prior?.[key]?.raw_value ?? "";
      rows.push(["Annual input", fieldLabels[key], pLabel, year[key], reported, common, change, "USD"]);
    }
    if (assessment) {
      const hist = assessment.historical_spread[i];
      for (const key of derivedSpreadFacts) {
        const metric = hist[key];
        const label = fieldLabels[key] ?? "K-1 distribution ratio";
        const common =
          key !== "k1_distribution_ratio"
            ? periodAnalysis?.common_size[key]?.raw_value ?? ""
            : "";
        const change =
          key !== "k1_distribution_ratio"
            ? periodAnalysis?.change_vs_prior?.[key]?.raw_value ?? ""
            : "";
        rows.push([
          "Calculated",
          label,
          pLabel,
          metric.raw_value ?? "Not applicable",
          metric.reported_value ?? metric.raw_value ?? "Not applicable",
          common,
          change,
          metric.unit ?? "",
        ]);
      }
    }
  }

  return toCsv(headers, rows);
}

export function buildScheduleCsv(
  analysis: CommercialAnalysis,
  monthly: boolean,
): string {
  const { amortization } = analysis;
  if (amortization.status !== "available") return "";
  if (monthly) {
    return toCsv(
      ["Month", "Payment (USD)", "Interest (USD)", "Principal (USD)", "Ending balance (USD)"],
      amortization.monthly_rows.map((r) => [
        r.month,
        r.payment,
        r.interest,
        r.principal,
        r.ending_balance,
      ]),
    );
  }
  return toCsv(
    ["Loan year", "Months", "Payments (USD)", "Interest (USD)", "Principal (USD)", "Ending balance (USD)"],
    amortization.annual_rows.map((r) => [
      r.loan_year,
      r.months,
      r.payments,
      r.interest,
      r.principal,
      r.ending_balance,
    ]),
  );
}
