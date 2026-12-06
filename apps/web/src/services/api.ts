import type { ApprovalItem } from "../types/approval.ts";
import type { EmergencyState } from "../types/emergency.ts";
import type { PipelineExecution, PipelineStep } from "../types/pipeline.ts";
import type { DemoScenario } from "../types/scenarios.ts";
import { INITIAL_EMERGENCY_STATE, MOCK_APPROVAL_ITEMS } from "./mockData.ts";
import { DEMO_SCENARIOS } from "./scenarioData.ts";
import { formatMinorCurrency } from "./money.ts";
export { formatMinorCurrency } from "./money.ts";

interface BackendEmergencyMetadata {
  paused_at?: string;
  operator_id?: string;
  reason?: string;
  scope?: string;
}
interface BackendEmergencyResponse {
  paused?: boolean;
  emergency_paused?: boolean;
  metadata?: BackendEmergencyMetadata;
  paused_at?: string;
  operator_id?: string;
  reason?: string;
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
  status?: string;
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
  risk_level?: string;
  risk_score?: number;
  risk_factors?: ApprovalItem["risk"]["factors"];
  advisor?: string;
  recommendation_action?: string;
  confidence?: number;
  rationale?: string;
  conflicts?: ApprovalItem["conflicts"];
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

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function optionalString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}
function optionalFiniteNumber(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}
function optionalMinor(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) ? value : null;
}
function optionalDate(value: unknown): string | null {
  const text = optionalString(value);
  return text && Number.isFinite(Date.parse(text)) ? text : null;
}
function normalizeEmergencyScope(rawScope?: string): EmergencyState["scope"] {
  const upper = optionalString(rawScope)?.toUpperCase();
  if (upper?.startsWith("TENANT")) return "TENANT";
  if (upper?.startsWith("AGENT")) return "AGENT";
  if (upper?.startsWith("GLOBAL") || upper === "ALL") return "GLOBAL";
  return null;
}
function normalizeApprovalStatus(rawStatus?: string): ApprovalItem["status"] {
  switch (rawStatus) {
    case "APPROVED": case "REJECTED": case "EXPIRED": case "CANCELLED": case "PENDING": return rawStatus;
    default: return null;
  }
}

export function hasApprovalExecutionBinding(item: ApprovalItem): boolean {
  return Boolean(item.tenantId && item.actionId && item.who.agentId && item.who.principalId &&
    item.merchant.merchantId && item.product.productId && item.howMuch.currency &&
    item.howMuch.amountMinor !== null && Number.isSafeInteger(item.howMuch.amountMinor) &&
    item.howMuch.amountMinor >= 0 && item.actionVersion !== null &&
    Number.isSafeInteger(item.actionVersion) && item.actionVersion > 0);
}

export class ControlCenterApiService {
  private _demoMode = true;
  private _baseUrl = "";
  private _authToken = "";
  private _tenantId = "";
  private _connectionVersion = 0;
  private _approvalReadSequence = 0;
  private _emergencyState: EmergencyState | null = null;
  private _demoApprovals: ApprovalItem[] = structuredClone(MOCK_APPROVAL_ITEMS);
  private _approvals: ApprovalItem[] = [];

  private invalidateLiveState(): void {
    this._connectionVersion++;
    this._approvals = [];
    this._emergencyState = null;
  }
  public get isDemoMode(): boolean { return this._demoMode; }
  public setDemoMode(value: boolean): void {
    if (this._demoMode !== value) this.invalidateLiveState();
    this._demoMode = value;
  }
  public get baseUrl(): string { return this._baseUrl; }
  public setBaseUrl(url: string): void {
    this._baseUrl = url.trim().replace(/\/+$/, "");
    this.invalidateLiveState();
  }
  public get authToken(): string { return this._authToken; }
  public setAuthToken(token: string): void {
    this._authToken = token.trim();
    this.invalidateLiveState();
  }
  public get tenantId(): string { return this._tenantId; }
  public setTenantId(tenantId: string): void {
    this._tenantId = tenantId.trim();
    this.invalidateLiveState();
  }
  public signOut(): void {
    this._authToken = "";
    this._tenantId = "";
    this.invalidateLiveState();
  }
  public get isLiveConnected(): boolean {
    try { this.assertLiveConnection(); return !this._demoMode; } catch { return false; }
  }
  public buildHeaders(customHeaders: Record<string, string> = {}): Record<string, string> {
    const headers: Record<string, string> = {
      "Content-Type": "application/json", ...customHeaders, "X-Tenant-ID": this._tenantId,
    };
    if (this._authToken) headers.Authorization = `Bearer ${this._authToken}`;
    return headers;
  }
  private assertLiveConnection(): void {
    if (!this._tenantId) throw new Error("Not signed in: live API connection requires an explicit tenant ID");
    if (!this._authToken) throw new Error("Not signed in: live API connection requires a bearer token");
    let parsed: URL;
    try { parsed = new URL(this._baseUrl); }
    catch { throw new Error("Live API connection requires a valid HTTP(S) base URL"); }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new Error("Live API base URL must use HTTP or HTTPS");
    }
    if (parsed.username || parsed.password || parsed.search || parsed.hash) {
      throw new Error("Live API base URL must not contain credentials, a query, or a fragment");
    }
  }
  private assertCurrentConnection(version: number): void {
    if (version !== this._connectionVersion || this._demoMode) {
      throw new Error("Live API connection changed or signed out; discard the response and refresh");
    }
  }
  private async liveRequest(
    path: string, init: RequestInit, label: string, networkFailure = `${label} unavailable`
  ): Promise<Record<string, unknown>> {
    this.assertLiveConnection();
    const version = this._connectionVersion;
    let res: Response;
    try { res = await fetch(`${this._baseUrl}${path}`, { ...init, cache: "no-store", credentials: "omit" }); }
    catch (err) {
      this.assertCurrentConnection(version);
      throw new Error(`${networkFailure}: ${err instanceof Error ? err.message : String(err)}`);
    }
    this.assertCurrentConnection(version);
    if (!res.ok) throw new Error(`${label} failed (HTTP ${res.status}): ${await this.readApiError(res)}`);
    let body: unknown;
    try { body = await res.json(); }
    catch { throw new Error(`${label} returned invalid JSON`); }
    this.assertCurrentConnection(version);
    if (!isRecord(body)) throw new Error(`${label} response must be a JSON object`);
    return body;
  }
  private parseEmergencyState(body: BackendEmergencyResponse): EmergencyState {
    const paused = body.paused ?? body.emergency_paused;
    if (typeof paused !== "boolean" ||
      (body.paused !== undefined && body.emergency_paused !== undefined && body.paused !== body.emergency_paused)) {
      throw new Error("Live emergency response did not confirm a consistent boolean paused state");
    }
    const meta = isRecord(body.metadata) ? body.metadata : undefined;
    return {
      isPaused: paused,
      pausedAt: optionalDate(meta?.paused_at ?? body.paused_at) ?? undefined,
      pausedBy: optionalString(meta?.operator_id ?? body.operator_id) ?? undefined,
      reason: optionalString(meta?.reason ?? body.reason) ?? undefined,
      scope: normalizeEmergencyScope(optionalString(meta?.scope) ?? undefined),
    };
  }
  public async getEmergencyState(): Promise<EmergencyState> {
    if (this._demoMode) return { ...(this._emergencyState ?? INITIAL_EMERGENCY_STATE) };
    const version = this._connectionVersion;
    const body = await this.liveRequest(
      "/api/v1/emergency/status", { headers: this.buildHeaders() }, "Live emergency status"
    );
    this.assertCurrentConnection(version);
    return this.parseEmergencyState(body);
  }
  public async triggerEmergencyPause(operatorId: string, reason: string): Promise<EmergencyState> {
    if (!this._demoMode) {
      const version = this._connectionVersion;
      const body = await this.liveRequest("/api/v1/emergency/pause", {
        method: "POST", headers: this.buildHeaders(), body: JSON.stringify({ reason }),
      }, "Emergency pause", "Emergency pause could not reach the live API");
      this.assertCurrentConnection(version);
      const state = this.parseEmergencyState(body);
      if (!state.isPaused) throw new Error("Live emergency response did not confirm the requested pause");
      return state;
    }
    this._emergencyState = { isPaused: true, pausedAt: new Date().toISOString(), pausedBy: operatorId, reason, scope: "GLOBAL" };
    return { ...this._emergencyState };
  }
  public async triggerEmergencyResume(_operatorId: string): Promise<EmergencyState> {
    if (!this._demoMode) {
      const version = this._connectionVersion;
      const body = await this.liveRequest("/api/v1/emergency/resume", {
        method: "POST", headers: this.buildHeaders(), body: JSON.stringify({}),
      }, "Emergency resume", "Emergency resume could not reach the live API");
      this.assertCurrentConnection(version);
      const state = this.parseEmergencyState(body);
      if (state.isPaused) throw new Error("Live emergency response did not confirm the requested resume");
      return state;
    }
    this._emergencyState = { isPaused: false, scope: "GLOBAL" };
    return { ...this._emergencyState };
  }
  public getScenarios(): DemoScenario[] { return this._demoMode ? DEMO_SCENARIOS : []; }

  private mapBackendApproval(record: BackendApprovalRecord): ApprovalItem {
    const amountMinor = optionalMinor(record.amount_minor);
    const currency = optionalString(record.currency)?.trim().toUpperCase() ?? null;
    return {
      id: record.approval_id,
      tenantId: optionalString(record.tenant_id), actionId: optionalString(record.action_id),
      actionVersion: optionalMinor(record.action_version), status: normalizeApprovalStatus(record.status),
      createdAt: optionalDate(record.requested_at ?? record.created_at), expiresAt: optionalDate(record.expires_at),
      who: {
        agentId: optionalString(record.agent_id), agentName: optionalString(record.agent_name),
        principalId: optionalString(record.principal_id), principalName: optionalString(record.principal_name),
        organization: optionalString(record.organization),
      },
      what: { actionType: optionalString(record.action_type), actionDescription: optionalString(record.action_description), domain: optionalString(record.domain) },
      why: { intentPurpose: optionalString(record.intent_purpose), justification: optionalString(record.justification), budgetTag: optionalString(record.budget_tag) },
      howMuch: { amountMinor, currency, formatted: formatMinorCurrency(amountMinor, currency), exchangeRateNotice: optionalString(record.exchange_rate_notice) },
      merchant: { merchantId: optionalString(record.merchant_id), name: optionalString(record.merchant_name), isVerified: typeof record.merchant_verified === "boolean" ? record.merchant_verified : null, trustScore: optionalFiniteNumber(record.merchant_trust_score) },
      product: { productId: optionalString(record.resource_id), variantId: optionalString(record.variant_id), title: optionalString(record.product_title), sku: optionalString(record.sku), category: optionalString(record.category) },
      evidence: {
        priceSource: optionalString(record.price_source), observedPriceMinor: optionalMinor(record.observed_price_minor),
        inventorySnapshot: optionalMinor(record.inventory_snapshot), snapshotTimestamp: optionalDate(record.snapshot_timestamp), hashSha256: optionalString(record.evidence_hash),
      },
      policy: {
        policyVersion: optionalString(record.policy_version), triggeredRule: optionalString(record.triggered_rule),
        dailyLimitMinor: optionalMinor(record.daily_limit_minor), currentDailySpentMinor: optionalMinor(record.current_daily_spent_minor), singleActionLimitMinor: optionalMinor(record.single_action_limit_minor),
      },
      risk: {
        level: ["LOW", "MEDIUM", "HIGH", "CRITICAL"].includes(record.risk_level ?? "") ? record.risk_level as ApprovalItem["risk"]["level"] : null,
        score: optionalFiniteNumber(record.risk_score),
        factors: Array.isArray(record.risk_factors) && record.risk_factors.every((factor) => isRecord(factor) && optionalString(factor.code) && optionalString(factor.description) && optionalFiniteNumber(factor.weight) !== null) ? record.risk_factors : null,
      },
      recommendation: {
        advisor: record.advisor === "JEV" || record.advisor === "DECISION_ENGINE" ? record.advisor : null,
        action: ["ALLOW", "REVIEW", "DENY", "ESCALATE"].includes(record.recommendation_action ?? "") ? record.recommendation_action as ApprovalItem["recommendation"]["action"] : null,
        confidence: optionalFiniteNumber(record.confidence), rationale: optionalString(record.rationale),
      },
      conflicts: Array.isArray(record.conflicts) && record.conflicts.every((conflict) => isRecord(conflict) && optionalString(conflict.type) && ["LOW", "MEDIUM", "HIGH", "CRITICAL"].includes(conflict.severity) && optionalString(conflict.description) && typeof conflict.asserted === "string" && typeof conflict.verified === "string") ? record.conflicts : null,
    };
  }
  public async getApprovals(): Promise<ApprovalItem[]> {
    if (this._demoMode) return structuredClone(this._demoApprovals);
    const sequence = ++this._approvalReadSequence;
    const version = this._connectionVersion;
    this._approvals = [];
    const body = await this.liveRequest("/api/v1/approvals", { headers: this.buildHeaders() }, "Live approvals");
    this.assertCurrentConnection(version);
    if (!Array.isArray(body.approvals) || !body.approvals.every((record) => isRecord(record) && optionalString(record.approval_id))) {
      throw new Error("Live approvals response did not include a valid approvals array");
    }
    if (sequence !== this._approvalReadSequence) throw new Error("Live approvals request superseded; refresh before deciding");
    if (body.approvals.some((record) => record.tenant_id !== undefined && record.tenant_id !== this._tenantId)) {
      throw new Error("Live approvals response contains a different tenant");
    }
    this._approvals = body.approvals.map((record) => this.mapBackendApproval(record as BackendApprovalRecord));
    return structuredClone(this._approvals);
  }
  private async readApiError(res: Response): Promise<string> {
    try {
      const body: unknown = await res.json();
      const error = isRecord(body) && isRecord(body.error) ? body.error : null;
      if (error && (optionalString(error.code) || optionalString(error.message))) {
        return `${optionalString(error.code) ?? "ERROR"} - ${optionalString(error.message) ?? "request failed"}`;
      }
    } catch { /* Non-JSON errors retain the HTTP status in the caller's message. */ }
    return res.statusText || "request failed";
  }
  public async resolveApproval(approvalId: string, decision: "APPROVED" | "REJECTED", reason?: string): Promise<ApprovalItem> {
    const queue = this._demoMode ? this._demoApprovals : this._approvals;
    const itemIndex = queue.findIndex((item) => item.id === approvalId);
    if (itemIndex === -1) throw new Error(`Approval '${approvalId}' is not in the current approval queue; refresh before deciding`);
    const base = queue[itemIndex];
    const connectionVersion = this._connectionVersion;
    let executionNote = "";
    let recordedApprover = "demo operator";
    if (!this._demoMode) {
      this.assertLiveConnection();
      if (base.status !== "PENDING" || base.tenantId !== this._tenantId || (decision === "APPROVED" && !hasApprovalExecutionBinding(base))) {
        throw new Error("Approval binding or pending status is unknown; refresh before deciding");
      }
      // A mutation may have reached the server even if its response is lost.
      // Require a fresh queue before any retry and discard older refreshes.
      this._approvals = this._approvals.filter((item) => item.id !== approvalId);
      this._approvalReadSequence++;
      const subAction = decision === "APPROVED" ? "approve" : "reject";
      // Server derives the approver from the credential. Never assert approver_id.
      const body = await this.liveRequest(`/api/v1/approvals/${encodeURIComponent(approvalId)}/${subAction}`, {
        method: "POST", headers: this.buildHeaders(), body: JSON.stringify({ reason: reason || "Control Center Decision" }),
      }, `Approval ${subAction}`);
      this.assertCurrentConnection(connectionVersion);
      if (body.status !== decision || (body.approval_id !== undefined && body.approval_id !== approvalId)) {
        this._approvals = [];
        throw new Error(`Live approval response did not confirm ${decision} status; refresh before deciding`);
      }
      recordedApprover = optionalString(body.approver_id) ?? "Unknown approver";
      if (decision === "APPROVED") {
        const result = await this.liveRequest(`/api/v1/approvals/${encodeURIComponent(approvalId)}/execute`, {
          method: "POST", headers: this.buildHeaders(), body: JSON.stringify({
          action_id: base.actionId, amount_minor: base.howMuch.amountMinor, currency: base.howMuch.currency,
          resource_id: base.product.productId, ...(base.product.variantId ? { variant_id: base.product.variantId } : {}),
          ...(base.why.intentPurpose ? { intent_purpose: base.why.intentPurpose } : {}),
        }),
        }, "Approval granted, but execution");
        this.assertCurrentConnection(connectionVersion);
        if (!optionalString(result.status)) {
          this._approvals = [];
          throw new Error("Approval granted, but execution response did not confirm a status; refresh");
        }
        executionNote = result.status === "COMPLETED"
          ? ` [executed: order ${optionalString(result.order_id) ?? "Unknown"}]`
          : ` [execution ${result.status}: ${optionalString(result.rejection_reason) ?? "reason Unknown"}]`;
      }
    }
    const updated: ApprovalItem = { ...base, status: decision, policy: { ...base.policy,
      triggeredRule: `${base.policy.triggeredRule ?? "Policy rule Unknown"} [${decision} by ${recordedApprover}: ${reason || "No note supplied"}]${executionNote}`,
    } };
    queue[itemIndex] = updated;
    return structuredClone(updated);
  }
  public async getMetrics(): Promise<MetricsResponse> {
    if (this._demoMode) return { status: "healthy", metrics: {}, demo: true };
    const version = this._connectionVersion;
    const body = await this.liveRequest("/api/v1/metrics", { headers: this.buildHeaders() }, "Live metrics");
    this.assertCurrentConnection(version);
    if (!isRecord(body.metrics) || body.demo === true) throw new Error("Live metrics response did not include live metrics");
    if (body.status !== undefined && body.status !== null && optionalString(body.status) === null) {
      throw new Error("Live metrics response included an invalid status");
    }
    return { ...body, status: optionalString(body.status) ?? undefined } as MetricsResponse;
  }
  public async executeAction(payload: Record<string, unknown>): Promise<ActionExecutionResponse> {
    if (this._demoMode) return { status: "COMPLETED", decision: "ALLOW", order_id: `ord_${Date.now()}` };
    const version = this._connectionVersion;
    const body = await this.liveRequest("/api/v1/actions", {
      method: "POST", headers: this.buildHeaders(), body: JSON.stringify(payload),
    }, "Action execution");
    this.assertCurrentConnection(version);
    if (!optionalString(body.status)) throw new Error("Live action execution response did not include a status");
    return body as ActionExecutionResponse;
  }
  public async getCatalog(): Promise<CatalogResponse> {
    if (this._demoMode) return { products: [] };
    const version = this._connectionVersion;
    const body = await this.liveRequest("/agent/catalog", { headers: this.buildHeaders() }, "Live catalog");
    this.assertCurrentConnection(version);
    if (!Array.isArray(body.products) || !body.products.every(isRecord)) throw new Error("Live catalog response did not include a products array");
    return body as CatalogResponse;
  }
  public async executeScenario(scenarioId: string, onStepUpdate?: (step: PipelineStep, index: number) => void): Promise<PipelineExecution> {
    if (!this._demoMode) throw new Error("Scenario simulations are available only in demo mode");
    const scenario = DEMO_SCENARIOS.find((item) => item.id === scenarioId);
    if (!scenario) throw new Error("Unknown demo scenario");
    const version = this._connectionVersion;
    const executionId = `exec_${scenario.id}_${Date.now()}`;
    const startedAt = new Date().toISOString();
    return new Promise((resolve, reject) => {
      const steps: PipelineStep[] = scenario.steps.map((step) => ({ ...step, status: "IDLE", timestamp: undefined }));
      let current = 0;
      const interval = setInterval(() => {
        if (!this._demoMode || version !== this._connectionVersion) {
          clearInterval(interval); reject(new Error("Demo simulation cancelled after workspace change")); return;
        }
        if (current < steps.length) {
          const step = { ...scenario.steps[current], timestamp: new Date().toISOString() };
          steps[current] = step; onStepUpdate?.(step, current); current++;
        } else {
          clearInterval(interval);
          resolve({ executionId, scenarioId: scenario.id, actionId: `act_${scenario.id}`,
            tenantId: "tenant_corp_alpha", agentId: "ag_procure_42", amountMinor: scenario.parameters.agentAmountMinor,
            currency: scenario.parameters.currency, startedAt, completedAt: new Date().toISOString(),
            overallStatus: steps.some((step) => step.status === "FAILED") ? "FAILED" : steps.some((step) => step.status === "WARNING") ? "BLOCKED" : "COMPLETED", steps,
          });
        }
      }, 350);
    });
  }
}

export const apiService = new ControlCenterApiService();
