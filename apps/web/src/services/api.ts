import type { ApprovalItem } from "../types/approval.ts";
import type { EmergencyState } from "../types/emergency.ts";
import type { PipelineExecution, PipelineStep } from "../types/pipeline.ts";
import type { DemoScenario } from "../types/scenarios.ts";
import { INITIAL_EMERGENCY_STATE, MOCK_APPROVAL_ITEMS } from "./mockData.ts";
import { DEMO_SCENARIOS } from "./scenarioData.ts";

interface BackendEmergencyMetadata {
  paused_at?: string;
  operator_id?: string;
  reason?: string;
  scope?: string;
  active_scopes?: string[];
  resumed_by?: string;
  resumed_at?: string;
}

interface BackendEmergencyResponse {
  status?: string;
  paused?: boolean;
  emergency_paused?: boolean;
  scopes?: string[];
  metadata?: BackendEmergencyMetadata;
  paused_at?: string;
  operator_id?: string;
  reason?: string;
}

interface BackendRiskFactor {
  code: string;
  description: string;
  weight: number;
}

interface BackendConflict {
  type: string;
  severity: "LOW" | "MEDIUM" | "HIGH" | "CRITICAL";
  description: string;
  asserted: string;
  verified: string;
}

export interface BackendApprovalRecord {
  approval_id: string;
  tenant_id?: string;
  agent_id?: string;
  agent_name?: string;
  principal_id?: string;
  principal_name?: string;
  organization?: string;
  action_id?: string;
  action_version?: number;
  status?: ApprovalItem["status"];
  requested_at?: string;
  created_at?: string;
  expires_at?: string;
  action_type?: string;
  action_description?: string;
  domain?: string;
  intent_purpose?: string;
  justification?: string;
  budget_tag?: string;
  reason?: string;
  amount_minor?: number;
  currency?: string;
  exchange_rate_notice?: string;
  merchant_id?: string;
  merchant_name?: string;
  merchant_verified?: boolean;
  merchant_trust_score?: number;
  resource_id?: string;
  variant_id?: string;
  product_title?: string;
  sku?: string;
  category?: string;
  price_source?: string;
  observed_price_minor?: number;
  inventory_snapshot?: number;
  snapshot_timestamp?: string;
  evidence_hash?: string;
  policy_version?: string;
  triggered_rule?: string;
  daily_limit_minor?: number;
  current_daily_spent_minor?: number;
  single_action_limit_minor?: number;
  risk_level?: ApprovalItem["risk"]["level"];
  risk_score?: number;
  risk_factors?: BackendRiskFactor[];
  advisor?: ApprovalItem["recommendation"]["advisor"];
  recommendation_action?: ApprovalItem["recommendation"]["action"];
  confidence?: number;
  rationale?: string;
  conflicts?: BackendConflict[];
}

interface BackendApprovalsResponse {
  approvals?: BackendApprovalRecord[];
}

interface BackendApprovalDecisionResponse {
  approval_id?: string;
  status?: string;
  approver_id?: string;
}

interface BackendApprovalExecuteResponse {
  status?: string;
  order_id?: string;
  rejection_reason?: string;
}

interface BackendApiErrorBody {
  error?: {
    code?: string;
    message?: string;
  };
}

export interface MetricsResponse {
  status?: string;
  metrics: Record<string, unknown>;
  prometheus?: string;
  demo?: boolean;
  [key: string]: unknown;
}

export interface ActionExecutionResponse {
  action_id?: string;
  status: string;
  decision?: string;
  order_id?: string | null;
  payment_id?: string | null;
  approval_id?: string | null;
  rejection_reason?: string | null;
  [key: string]: unknown;
}

export interface CatalogResponse {
  products: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

const ZERO_DECIMAL_CURRENCIES = new Set(["JPY", "KRW", "VND"]);
const THREE_DECIMAL_CURRENCIES = new Set(["BHD", "JOD", "KWD", "OMR", "TND"]);

function getCurrencyDecimals(currency: string): number {
  const upper = currency.toUpperCase();
  if (ZERO_DECIMAL_CURRENCIES.has(upper)) return 0;
  if (THREE_DECIMAL_CURRENCIES.has(upper)) return 3;
  return 2;
}

export function formatMinorCurrency(amountMinor: number, currency: string): string {
  const safeMinor = Number.isFinite(amountMinor) ? amountMinor : 0;
  const upperCurrency = (currency || "INR").toUpperCase();
  const decimals = getCurrencyDecimals(upperCurrency);
  const major = safeMinor / 10 ** decimals;
  try {
    return new Intl.NumberFormat(upperCurrency === "INR" ? "en-IN" : "en-US", {
      style: "currency",
      currency: upperCurrency,
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals,
    }).format(major);
  } catch {
    return `${upperCurrency} ${major.toFixed(decimals)}`;
  }
}

function normalizeEmergencyScope(rawScope?: string): EmergencyState["scope"] {
  if (!rawScope) return "GLOBAL";
  const upper = rawScope.toUpperCase();
  if (upper.startsWith("TENANT")) return "TENANT";
  if (upper.startsWith("AGENT")) return "AGENT";
  return "GLOBAL";
}

function normalizeApprovalStatus(rawStatus?: string): ApprovalItem["status"] {
  switch (rawStatus) {
    case "APPROVED":
    case "REJECTED":
    case "EXPIRED":
    case "CANCELLED":
    case "PENDING":
      return rawStatus;
    default:
      return "PENDING";
  }
}

export class ControlCenterApiService {
  private _demoMode: boolean = true;
  private _baseUrl: string = "";
  // NOTE: no default credential. The UI must call setAuthToken() after the
  // operator signs in; shipping a hardcoded admin token would grant anyone
  // with the built bundle full operator access.
  private _authToken: string = "";
  private _tenantId: string = "tenant_01";
  private _emergencyState: EmergencyState = { ...INITIAL_EMERGENCY_STATE };
  private _demoApprovals: ApprovalItem[] = [...MOCK_APPROVAL_ITEMS];
  private _approvals: ApprovalItem[] = [...MOCK_APPROVAL_ITEMS];

  public get isDemoMode(): boolean {
    return this._demoMode;
  }

  public setDemoMode(value: boolean): void {
    this._demoMode = value;
  }

  public get baseUrl(): string {
    return this._baseUrl;
  }

  public setBaseUrl(url: string): void {
    this._baseUrl = url.replace(/\/+$/, "");
  }

  public get authToken(): string {
    return this._authToken;
  }

  public setAuthToken(token: string): void {
    this._authToken = token;
  }

  public get tenantId(): string {
    return this._tenantId;
  }

  public setTenantId(tenantId: string): void {
    this._tenantId = tenantId;
  }

  public buildHeaders(customHeaders: Record<string, string> = {}): Record<string, string> {
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      "X-Tenant-ID": this._tenantId,
      ...customHeaders,
    };
    if (this._authToken) {
      headers["Authorization"] = `Bearer ${this._authToken}`;
    }
    return headers;
  }

  public async getEmergencyState(): Promise<EmergencyState> {
    if (!this._demoMode) {
      try {
        const res = await fetch(`${this._baseUrl}/api/v1/emergency/status`, {
          headers: this.buildHeaders(),
        });
        if (res.ok) {
          const body = (await res.json()) as BackendEmergencyResponse;
          const meta = body.metadata && typeof body.metadata === "object" ? body.metadata : undefined;
          this._emergencyState = {
            isPaused: Boolean(body.paused ?? body.emergency_paused),
            pausedAt: meta?.paused_at ?? body.paused_at,
            pausedBy: meta?.operator_id ?? body.operator_id,
            reason: meta?.reason ?? body.reason,
            scope: normalizeEmergencyScope(meta?.scope),
          };
          return { ...this._emergencyState };
        }
      } catch {
        // Fallback to local state if server unreachable
      }
    }
    return { ...this._emergencyState };
  }

  public async triggerEmergencyPause(operatorId: string, reason: string): Promise<EmergencyState> {
    if (!this._demoMode) {
      let res: Response;
      try {
        res = await fetch(`${this._baseUrl}/api/v1/emergency/pause`, {
          method: "POST",
          headers: this.buildHeaders(),
          body: JSON.stringify({ operator_id: operatorId, reason }),
        });
      } catch (err) {
        throw new Error(
          `Emergency pause could not reach the live API: ${err instanceof Error ? err.message : String(err)}`
        );
      }
      if (!res.ok) {
        throw new Error(
          `Emergency pause failed (HTTP ${res.status}): ${await this.readApiError(res)}`
        );
      }
      const body = (await res.json()) as BackendEmergencyResponse;
      const meta = body.metadata && typeof body.metadata === "object" ? body.metadata : undefined;
      this._emergencyState = {
        isPaused: Boolean(body.emergency_paused ?? body.paused ?? true),
        pausedAt: meta?.paused_at ?? body.paused_at ?? new Date().toISOString(),
        pausedBy: meta?.operator_id ?? body.operator_id ?? operatorId,
        reason: meta?.reason ?? body.reason ?? reason,
        scope: normalizeEmergencyScope(meta?.scope),
      };
      return { ...this._emergencyState };
    }
    this._emergencyState = {
      isPaused: true,
      pausedAt: new Date().toISOString(),
      pausedBy: operatorId,
      reason,
      scope: "GLOBAL",
    };
    return { ...this._emergencyState };
  }

  public async triggerEmergencyResume(operatorId: string): Promise<EmergencyState> {
    if (!this._demoMode) {
      let res: Response;
      try {
        res = await fetch(`${this._baseUrl}/api/v1/emergency/resume`, {
          method: "POST",
          headers: this.buildHeaders(),
          body: JSON.stringify({ operator_id: operatorId }),
        });
      } catch (err) {
        throw new Error(
          `Emergency resume could not reach the live API: ${err instanceof Error ? err.message : String(err)}`
        );
      }
      if (!res.ok) {
        throw new Error(
          `Emergency resume failed (HTTP ${res.status}): ${await this.readApiError(res)}`
        );
      }
      this._emergencyState = {
        isPaused: false,
        scope: "GLOBAL",
      };
      return { ...this._emergencyState };
    }
    this._emergencyState = {
      isPaused: false,
      scope: "GLOBAL",
    };
    return { ...this._emergencyState };
  }

  public getScenarios(): DemoScenario[] {
    return DEMO_SCENARIOS;
  }

  private mapBackendApproval(backendApp: BackendApprovalRecord, existing?: ApprovalItem): ApprovalItem {
    const nowIso = new Date().toISOString();
    const createdAt = backendApp.requested_at ?? backendApp.created_at ?? existing?.createdAt ?? nowIso;
    const defaultExpires = new Date(Date.parse(createdAt) + 24 * 60 * 60 * 1000 || Date.now() + 24 * 60 * 60 * 1000).toISOString();
    const amountMinor =
      typeof backendApp.amount_minor === "number" && Number.isFinite(backendApp.amount_minor)
        ? backendApp.amount_minor
        : existing?.howMuch.amountMinor ?? 0;
    const currency = (backendApp.currency ?? existing?.howMuch.currency ?? "INR").toUpperCase();
    const tenantId = backendApp.tenant_id ?? existing?.tenantId ?? this._tenantId;
    const actionId = backendApp.action_id ?? existing?.actionId ?? `act_${backendApp.approval_id}`;
    const agentId = backendApp.agent_id ?? existing?.who.agentId ?? "unknown_agent";
    const principalId = backendApp.principal_id ?? existing?.who.principalId ?? "unknown_principal";
    const merchantId = backendApp.merchant_id ?? existing?.merchant.merchantId ?? "unknown_merchant";
    const productId = backendApp.resource_id ?? existing?.product.productId ?? "unknown_resource";
    const variantId = backendApp.variant_id ?? backendApp.resource_id ?? existing?.product.variantId ?? productId;

    if (existing) {
      return {
        ...existing,
        id: backendApp.approval_id,
        tenantId,
        actionId,
        actionVersion:
          typeof backendApp.action_version === "number"
            ? backendApp.action_version
            : existing.actionVersion,
        status: normalizeApprovalStatus(backendApp.status ?? existing.status),
        createdAt,
        expiresAt: backendApp.expires_at ?? existing.expiresAt,
        who: {
          ...existing.who,
          agentId: backendApp.agent_id ?? existing.who.agentId,
          agentName: backendApp.agent_name ?? existing.who.agentName,
          principalId: backendApp.principal_id ?? existing.who.principalId,
          principalName: backendApp.principal_name ?? existing.who.principalName,
          organization: backendApp.organization ?? existing.who.organization,
        },
        howMuch: {
          ...existing.howMuch,
          amountMinor,
          currency,
          formatted: formatMinorCurrency(amountMinor, currency),
          exchangeRateNotice: backendApp.exchange_rate_notice ?? existing.howMuch.exchangeRateNotice,
        },
        risk: {
          ...existing.risk,
          factors: Array.isArray(backendApp.risk_factors)
            ? backendApp.risk_factors
            : existing.risk.factors ?? [],
        },
        conflicts: Array.isArray(backendApp.conflicts) ? backendApp.conflicts : existing.conflicts ?? [],
      };
    }

    return {
      id: backendApp.approval_id,
      tenantId,
      actionId,
      actionVersion: typeof backendApp.action_version === "number" ? backendApp.action_version : 1,
      status: normalizeApprovalStatus(backendApp.status),
      createdAt,
      expiresAt: backendApp.expires_at ?? defaultExpires,
      who: {
        agentId,
        agentName: backendApp.agent_name ?? agentId,
        principalId,
        principalName: backendApp.principal_name ?? principalId,
        organization: backendApp.organization ?? tenantId,
      },
      what: {
        actionType: backendApp.action_type ?? "COMMERCE_PURCHASE",
        actionDescription:
          backendApp.action_description ?? `Authorize action ${actionId} (${productId})`,
        domain: backendApp.domain ?? "commerce",
      },
      why: {
        intentPurpose:
          backendApp.intent_purpose ??
          backendApp.reason ??
          "Autonomous transaction awaiting human authorization",
        justification:
          backendApp.justification ??
          backendApp.reason ??
          "Exceeds autonomous policy threshold or requires operator review",
        budgetTag: backendApp.budget_tag ?? "POLICY-GATED",
      },
      howMuch: {
        amountMinor,
        currency,
        formatted: formatMinorCurrency(amountMinor, currency),
        exchangeRateNotice: backendApp.exchange_rate_notice,
      },
      merchant: {
        merchantId,
        name: backendApp.merchant_name ?? merchantId,
        isVerified: Boolean(backendApp.merchant_verified ?? true),
        trustScore:
          typeof backendApp.merchant_trust_score === "number" &&
          Number.isFinite(backendApp.merchant_trust_score)
            ? backendApp.merchant_trust_score
            : 85,
      },
      product: {
        productId,
        variantId,
        title: backendApp.product_title ?? productId,
        sku: backendApp.sku ?? variantId,
        category: backendApp.category ?? "commerce",
      },
      evidence: {
        priceSource: backendApp.price_source ?? "Backend Authoritative Catalog",
        observedPriceMinor:
          typeof backendApp.observed_price_minor === "number" &&
          Number.isFinite(backendApp.observed_price_minor)
            ? backendApp.observed_price_minor
            : amountMinor,
        inventorySnapshot:
          typeof backendApp.inventory_snapshot === "number" &&
          Number.isFinite(backendApp.inventory_snapshot)
            ? backendApp.inventory_snapshot
            : 0,
        snapshotTimestamp: backendApp.snapshot_timestamp ?? createdAt,
        hashSha256: backendApp.evidence_hash ?? "pending-evidence-digest",
      },
      policy: {
        policyVersion: backendApp.policy_version ?? "pol_live_v1",
        triggeredRule:
          backendApp.triggered_rule ?? "Policy threshold requires human authorization (§20)",
        dailyLimitMinor:
          typeof backendApp.daily_limit_minor === "number" &&
          Number.isFinite(backendApp.daily_limit_minor)
            ? backendApp.daily_limit_minor
            : 0,
        currentDailySpentMinor:
          typeof backendApp.current_daily_spent_minor === "number" &&
          Number.isFinite(backendApp.current_daily_spent_minor)
            ? backendApp.current_daily_spent_minor
            : 0,
        singleActionLimitMinor:
          typeof backendApp.single_action_limit_minor === "number" &&
          Number.isFinite(backendApp.single_action_limit_minor)
            ? backendApp.single_action_limit_minor
            : 0,
      },
      risk: {
        level: backendApp.risk_level ?? "MEDIUM",
        score:
          typeof backendApp.risk_score === "number" && Number.isFinite(backendApp.risk_score)
            ? backendApp.risk_score
            : 0.5,
        factors: Array.isArray(backendApp.risk_factors) ? backendApp.risk_factors : [],
      },
      recommendation: {
        advisor: backendApp.advisor ?? "DECISION_ENGINE",
        action: backendApp.recommendation_action ?? "REVIEW",
        confidence:
          typeof backendApp.confidence === "number" && Number.isFinite(backendApp.confidence)
            ? backendApp.confidence
            : 0.85,
        rationale:
          backendApp.rationale ??
          "Policy or advisory engine escalated this transaction for human approval.",
      },
      conflicts: Array.isArray(backendApp.conflicts) ? backendApp.conflicts : [],
    };
  }

  public async getApprovals(): Promise<ApprovalItem[]> {
    if (this._demoMode) {
      return [...this._demoApprovals];
    }

    try {
      const res = await fetch(`${this._baseUrl}/api/v1/approvals`, {
        headers: this.buildHeaders(),
      });
      if (res.ok) {
        const data = (await res.json()) as BackendApprovalsResponse;
        if (Array.isArray(data.approvals)) {
          const mapped = data.approvals.map((backendApp) => {
            const existing = this._approvals.find(
              (m) => m.id === backendApp.approval_id || m.actionId === backendApp.action_id
            );
            return this.mapBackendApproval(backendApp, existing);
          });
          this._approvals = mapped;
          return mapped;
        }
      }
    } catch {
      // Fallback to cached approvals on network error
    }
    return [...this._approvals];
  }

  private async readApiError(res: Response): Promise<string> {
    try {
      const body = (await res.json()) as BackendApiErrorBody;
      const code = body?.error?.code;
      const message = body?.error?.message;
      if (code || message) {
        return `${code ?? "ERROR"} - ${message ?? "request failed"}`;
      }
    } catch {
      // Non-JSON error body; fall through to status text
    }
    return res.statusText || "request failed";
  }

  public async resolveApproval(
    approvalId: string,
    decision: "APPROVED" | "REJECTED",
    reason?: string
  ): Promise<ApprovalItem> {
    const queue = this._demoMode ? this._demoApprovals : this._approvals;
    const itemIndex = queue.findIndex((a) => a.id === approvalId);
    if (itemIndex === -1) {
      throw new Error(
        `Approval '${approvalId}' is not in the current approval queue; refresh before deciding`
      );
    }

    // Live mode: the backend is the authority. A grant/reject that the server
    // did not confirm must surface as an error, never as local success (§2.4, §20).
    let executionNote = "";
    let recordedApprover = "authenticated operator";
    if (!this._demoMode) {
      const subAction = decision === "APPROVED" ? "approve" : "reject";
      // The server derives the approver from the authenticated credential. Sending
      // an approver_id from the browser would be a forged approval attempt (§20).
      const res = await fetch(
        `${this._baseUrl}/api/v1/approvals/${encodeURIComponent(approvalId)}/${subAction}`,
        {
          method: "POST",
          headers: this.buildHeaders(),
          body: JSON.stringify({ reason: reason || "Control Center Decision" }),
        }
      );
      if (!res.ok) {
        throw new Error(
          `Approval ${subAction} failed (HTTP ${res.status}): ${await this.readApiError(res)}`
        );
      }

      const decisionBody = (await res
        .json()
        .catch(() => ({}))) as BackendApprovalDecisionResponse;
      if (typeof decisionBody?.approver_id === "string" && decisionBody.approver_id) {
        recordedApprover = decisionBody.approver_id;
      }

      if (decision === "APPROVED") {
        const item = queue[itemIndex];
        const execRes = await fetch(
          `${this._baseUrl}/api/v1/approvals/${encodeURIComponent(approvalId)}/execute`,
          {
            method: "POST",
            headers: this.buildHeaders(),
            body: JSON.stringify({
              action_id: item.actionId,
              amount_minor: item.howMuch.amountMinor,
              currency: item.howMuch.currency,
              resource_id: item.product.productId,
              variant_id: item.product.variantId,
            }),
          }
        );
        if (!execRes.ok) {
          throw new Error(
            `Approval granted, but execution failed (HTTP ${execRes.status}): ${await this.readApiError(execRes)}`
          );
        }
        const execResult = (await execRes
          .json()
          .catch(() => ({}))) as BackendApprovalExecuteResponse;
        if (execResult.status === "COMPLETED") {
          executionNote = ` [executed: order ${execResult.order_id ?? "pending"}]`;
        } else {
          executionNote = ` [execution ${execResult.status ?? "UNKNOWN"}: ${execResult.rejection_reason ?? "no reason provided"}]`;
        }
      }
    } else {
      recordedApprover = "demo operator";
    }

    const base = queue[itemIndex];
    const updated: ApprovalItem = {
      ...base,
      status: decision,
      policy: {
        ...base.policy,
        triggeredRule: `${base.policy.triggeredRule} [${decision} by ${recordedApprover}: ${reason || "Verified"}]${executionNote}`,
      },
    };
    queue[itemIndex] = updated;
    return updated;
  }

  public async getMetrics(): Promise<MetricsResponse> {
    if (!this._demoMode) {
      try {
        const res = await fetch(`${this._baseUrl}/api/v1/metrics`, {
          headers: this.buildHeaders(),
        });
        if (res.ok) {
          return (await res.json()) as MetricsResponse;
        }
      } catch {
        // Fallback
      }
    }
    return { status: "healthy", metrics: {}, demo: true };
  }

  public async executeAction(payload: Record<string, unknown>): Promise<ActionExecutionResponse> {
    if (!this._demoMode) {
      const res = await fetch(`${this._baseUrl}/api/v1/actions`, {
        method: "POST",
        headers: this.buildHeaders(),
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        throw new Error(
          `Action execution failed (HTTP ${res.status}): ${await this.readApiError(res)}`
        );
      }
      return (await res.json()) as ActionExecutionResponse;
    }
    return { status: "COMPLETED", decision: "ALLOW", order_id: `ord_${Date.now()}` };
  }

  public async getCatalog(): Promise<CatalogResponse> {
    if (!this._demoMode) {
      try {
        const res = await fetch(`${this._baseUrl}/agent/catalog`, {
          headers: this.buildHeaders(),
        });
        if (res.ok) {
          return (await res.json()) as CatalogResponse;
        }
      } catch {
        // Fallback
      }
    }
    return { products: [] };
  }

  public executeScenario(
    scenarioId: string,
    onStepUpdate?: (step: PipelineStep, index: number) => void
  ): Promise<PipelineExecution> {
    const scenario = DEMO_SCENARIOS.find((s) => s.id === scenarioId) || DEMO_SCENARIOS[0];
    const executionId = `exec_${scenario.id}_${Date.now()}`;
    const startedAt = new Date().toISOString();

    return new Promise((resolve) => {
      const stepsCopy: PipelineStep[] = scenario.steps.map((st) => ({
        ...st,
        status: "IDLE",
        timestamp: undefined,
      }));

      let currentStepIndex = 0;
      const stepInterval = setInterval(() => {
        if (currentStepIndex < stepsCopy.length) {
          const originalStep = scenario.steps[currentStepIndex];
          const updatedStep: PipelineStep = {
            ...originalStep,
            status: originalStep.status,
            timestamp: new Date().toISOString(),
          };
          stepsCopy[currentStepIndex] = updatedStep;
          if (onStepUpdate) {
            onStepUpdate(updatedStep, currentStepIndex);
          }
          currentStepIndex++;
        } else {
          clearInterval(stepInterval);
          const hasFailure = stepsCopy.some((s) => s.status === "FAILED");
          const hasReview = stepsCopy.some((s) => s.status === "WARNING");
          const overallStatus = hasFailure ? "FAILED" : hasReview ? "BLOCKED" : "COMPLETED";

          resolve({
            executionId,
            scenarioId: scenario.id,
            actionId: `act_${scenario.id}`,
            tenantId: "tenant_corp_alpha",
            agentId: "ag_procure_42",
            amountMinor: scenario.parameters.agentAmountMinor,
            currency: scenario.parameters.currency,
            startedAt,
            completedAt: new Date().toISOString(),
            overallStatus,
            steps: stepsCopy,
          });
        }
      }, 350);
    });
  }
}

export const apiService = new ControlCenterApiService();
