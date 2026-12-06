export type ApprovalStatus = "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED" | "CANCELLED";

export interface ApprovalItem {
  id: string;
  tenantId: string | null;
  actionId: string | null;
  actionVersion: number | null;
  status: ApprovalStatus | null;
  createdAt: string | null;
  expiresAt: string | null;

  // The 11 Mandatory Human Approval Context Fields (§66):
  who: {
    agentId: string | null;
    agentName: string | null;
    principalId: string | null;
    principalName: string | null;
    organization: string | null;
  };
  what: {
    actionType: string | null;
    actionDescription: string | null;
    domain: string | null;
  };
  why: {
    intentPurpose: string | null;
    justification: string | null;
    budgetTag: string | null;
  };
  howMuch: {
    amountMinor: number | null;
    currency: string | null;
    formatted: string | null;
    exchangeRateNotice?: string | null;
  };
  merchant: {
    merchantId: string | null;
    name: string | null;
    isVerified: boolean | null;
    trustScore: number | null;
  };
  product: {
    productId: string | null;
    variantId: string | null;
    title: string | null;
    sku: string | null;
    category: string | null;
  };
  evidence: {
    priceSource: string | null;
    observedPriceMinor: number | null;
    inventorySnapshot: number | null;
    snapshotTimestamp: string | null;
    hashSha256: string | null;
  };
  policy: {
    policyVersion: string | null;
    triggeredRule: string | null;
    dailyLimitMinor: number | null;
    currentDailySpentMinor: number | null;
    singleActionLimitMinor: number | null;
  };
  risk: {
    level: "LOW" | "MEDIUM" | "HIGH" | "CRITICAL" | null;
    score: number | null;
    factors: Array<{ code: string; description: string; weight: number }> | null;
  };
  recommendation: {
    advisor: "JEV" | "DECISION_ENGINE" | null;
    action: "ALLOW" | "REVIEW" | "DENY" | "ESCALATE" | null;
    confidence: number | null;
    rationale: string | null;
  };
  conflicts: Array<{
    type: string;
    severity: "LOW" | "MEDIUM" | "HIGH" | "CRITICAL";
    description: string;
    asserted: string;
    verified: string;
  }> | null;
}
