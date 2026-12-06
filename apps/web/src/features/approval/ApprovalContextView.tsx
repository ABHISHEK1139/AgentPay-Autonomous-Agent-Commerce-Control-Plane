import React from "react";
import { Badge } from "../../components/ui/Badge";
import { formatMinorCurrency } from "../../services/money";
import type { ApprovalItem } from "../../types/approval";

interface ApprovalContextViewProps { item: ApprovalItem; }
const fact = (value: string | number | null) => value ?? "Unknown";
function field(title: string, children: React.ReactNode) {
  return <div className="bg-slate-50 border border-slate-200 rounded-lg p-3">
    <div className="font-bold text-slate-700 uppercase tracking-wide text-[10px] mb-2">{title}</div>
    <div className="space-y-1 text-slate-800">{children}</div>
  </div>;
}

export const ApprovalContextView: React.FC<ApprovalContextViewProps> = ({ item }) => {
  const money = (minor: number | null) => formatMinorCurrency(minor, item.howMuch.currency);
  return <div className="space-y-4">
    <div className="bg-slate-900 text-white rounded-xl p-4 flex flex-wrap items-center justify-between gap-3">
      <div><span className="text-[10px] font-mono uppercase tracking-wider text-slate-400">Approval Request Binding ID: {item.id}</span>
        <h3 className="text-lg font-bold mt-0.5">{fact(item.what.actionDescription)}</h3></div>
      <div className="text-right"><div className="text-xs text-slate-400">Total Requested Amount</div>
        <div className="text-2xl font-black text-amber-400 font-mono">{money(item.howMuch.amountMinor)}</div></div>
    </div>
    <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
      {field("1. WHO (Principal & Agent)", <>
        <div><span className="text-slate-500">Agent:</span> {fact(item.who.agentName)} ({fact(item.who.agentId)})</div>
        <div><span className="text-slate-500">Principal:</span> {fact(item.who.principalName)} ({fact(item.who.principalId)})</div>
        <div><span className="text-slate-500">Org:</span> {fact(item.who.organization)}</div>
        <div><span className="text-slate-500">Tenant:</span> {fact(item.tenantId)}</div>
      </>)}
      {field("2. WHAT (Action & Domain)", <>
        <div><span className="text-slate-500">Type:</span> {fact(item.what.actionType)}</div>
        <div><span className="text-slate-500">Domain:</span> {fact(item.what.domain)}</div>
        <div><span className="text-slate-500">Desc:</span> {fact(item.what.actionDescription)}</div>
        <div><span className="text-slate-500">Action:</span> {fact(item.actionId)} v{fact(item.actionVersion)}</div>
      </>)}
      {field("3. WHY (Intent & Budget Tag)", <>
        <div><span className="text-slate-500">Purpose:</span> {fact(item.why.intentPurpose)}</div>
        <div><span className="text-slate-500">Justification:</span> {fact(item.why.justification)}</div>
        <div><span className="text-slate-500">Budget:</span> {fact(item.why.budgetTag)}</div>
      </>)}
      {field("4. HOW MUCH (Amount & Settlement)", <>
        <div><span className="text-slate-500">Amount:</span> <strong className="font-mono">{money(item.howMuch.amountMinor)}</strong> ({fact(item.howMuch.currency)})</div>
        <div><span className="text-slate-500">Minor Units:</span> {fact(item.howMuch.amountMinor)}</div>
        {item.howMuch.exchangeRateNotice && <div>{item.howMuch.exchangeRateNotice}</div>}
      </>)}
      {field("5. MERCHANT (Verification & Trust)", <>
        <div><span className="text-slate-500">Name:</span> {fact(item.merchant.name)}</div>
        <div><span className="text-slate-500">Merchant ID:</span> {fact(item.merchant.merchantId)}</div>
        <div><span className="text-slate-500">Status:</span> {item.merchant.isVerified === null
          ? <Badge variant="neutral">Unknown</Badge>
          : item.merchant.isVerified ? <Badge variant="success">Verified Merchant</Badge> : <Badge variant="warning">Unverified</Badge>}</div>
        <div><span className="text-slate-500">Trust Score:</span> {item.merchant.trustScore === null ? "Unknown" : `${item.merchant.trustScore}/100`}</div>
      </>)}
      {field("6. PRODUCT (SKU & Spec)", <>
        <div><span className="text-slate-500">Item:</span> {fact(item.product.title)}</div>
        <div><span className="text-slate-500">Resource ID:</span> {fact(item.product.productId)}</div>
        <div><span className="text-slate-500">Variant ID:</span> {fact(item.product.variantId)}</div>
        <div><span className="text-slate-500">SKU:</span> {fact(item.product.sku)}</div>
        <div><span className="text-slate-500">Category:</span> {fact(item.product.category)}</div>
      </>)}
      {field("7. EVIDENCE (Price & Inventory Provenance)", <>
        <div><span className="text-slate-500">Price Source:</span> {fact(item.evidence.priceSource)}</div>
        <div><span className="text-slate-500">Observed Price:</span> {money(item.evidence.observedPriceMinor)}</div>
        <div><span className="text-slate-500">Observed Stock:</span> {item.evidence.inventorySnapshot === null ? "Unknown" : `${item.evidence.inventorySnapshot} units reported`}</div>
        <div><span className="text-slate-500">Snapshot:</span> {fact(item.evidence.snapshotTimestamp)}</div>
        <div><span className="text-slate-500">SHA-256 Hash:</span> <span className="font-mono text-[10px] break-all">{fact(item.evidence.hashSha256)}</span></div>
      </>)}
      {field("8. POLICY (Deterministic Rule Trigger)", <>
        <div><span className="text-slate-500">Version:</span> {fact(item.policy.policyVersion)}</div>
        <div><span className="text-slate-500">Rule:</span> {fact(item.policy.triggeredRule)}</div>
        <div><span className="text-slate-500">Autonomous Limit:</span> <span className="font-mono">{money(item.policy.singleActionLimitMinor)}</span></div>
        <div><span className="text-slate-500">Daily Spent:</span> <span className="font-mono">{money(item.policy.currentDailySpentMinor)}</span></div>
        <div><span className="text-slate-500">Daily Limit:</span> <span className="font-mono">{money(item.policy.dailyLimitMinor)}</span></div>
      </>)}
      {field("9. RISK (Assessment & Score)", <>
        <div><span className="text-slate-500">Level:</span> <Badge variant={item.risk.level === null ? "neutral" : item.risk.level === "LOW" ? "success" : item.risk.level === "MEDIUM" ? "warning" : "danger"}>{fact(item.risk.level)}</Badge></div>
        <div><span className="text-slate-500">Score:</span> {fact(item.risk.score)}</div>
        <div><span className="text-slate-500">Risk Factors:</span> {item.risk.factors === null ? "Unknown"
          : item.risk.factors.length === 0 ? "No factors reported"
          : <ul className="list-disc list-inside">{item.risk.factors.map((factor, i) => <li key={i}>{factor.description} (w: {factor.weight})</li>)}</ul>}</div>
      </>)}
      {field("10. RECOMMENDATION (Advisory Intelligence)", <>
        <div><span className="text-slate-500">Engine:</span> {fact(item.recommendation.advisor)}</div>
        <div><span className="text-slate-500">Confidence:</span> {fact(item.recommendation.confidence)}</div>
        <div><span className="text-slate-500">Advisory:</span> <Badge variant={item.recommendation.action === null ? "neutral" : "warning"}>{fact(item.recommendation.action)}</Badge></div>
        <div><span className="text-slate-500">Rationale:</span> {fact(item.recommendation.rationale)}</div>
      </>)}
    </div>
    {field("11. CONFLICTS (Evidence Discrepancy Checks)", item.conflicts === null
      ? <p className="text-xs">Unknown</p>
      : item.conflicts.length === 0 ? <p className="text-xs">No conflicts reported in the supplied response.</p>
      : <div className="space-y-2">{item.conflicts.map((conflict, i) => <div key={i} className="bg-rose-50 border border-rose-200 rounded p-2 text-xs text-rose-900">
        <strong>{conflict.type}:</strong> {conflict.description} (Asserted: '{conflict.asserted}' vs Verified: '{conflict.verified}')
      </div>)}</div>)}
    <p className="text-xs text-slate-500">Requested: {fact(item.createdAt)} • Expires: {fact(item.expiresAt)}</p>
  </div>;
};
