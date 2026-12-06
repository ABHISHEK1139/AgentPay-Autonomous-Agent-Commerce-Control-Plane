import React, { useEffect, useRef, useState } from "react";
import { Navbar } from "../components/layout/Navbar";
import { ApprovalList } from "../features/approval/ApprovalList";
import { ApprovalModal } from "../features/approval/ApprovalModal";
import { BuyerArea } from "../features/dashboard/BuyerArea";
import { MerchantArea } from "../features/dashboard/MerchantArea";
import { OrgArea } from "../features/dashboard/OrgArea";
import { SecurityArea } from "../features/dashboard/SecurityArea";
import { EmergencyBanner } from "../features/emergency/EmergencyBanner";
import { PipelineVisualizer } from "../features/pipeline/PipelineVisualizer";
import { ScenarioRunner } from "../features/scenarios/ScenarioRunner";
import { apiService } from "../services/api";
import type { CatalogResponse, MetricsResponse } from "../services/api";
import type { ApprovalItem } from "../types/approval";
import type { EmergencyControlAction, EmergencyState } from "../types/emergency";
import type { PipelineExecution } from "../types/pipeline";
import type { DemoScenario } from "../types/scenarios";

type PanelState<T> = { status: "loading" } | { status: "ready"; data: T } | { status: "unavailable"; message: string };
const unsigned = { status: "unavailable", message: "Not signed in. Enter a bearer token and tenant to connect." } as const;
const errorMessage = (error: unknown) => error instanceof Error ? error.message : String(error);

function unavailablePanel(title: string, message: string) {
  return <section role="status" className="rounded-xl border border-amber-200 bg-amber-50 p-5">
    <h2 className="text-base font-bold text-amber-900">{title}</h2>
    <p className="mt-2 text-sm text-amber-900">{message}</p>
  </section>;
}
function panelContent<T>(title: string, state: PanelState<T>, content: (data: T) => React.ReactNode) {
  if (state.status === "loading") return unavailablePanel(`${title} loading`, "Waiting for a response from the API.");
  if (state.status === "unavailable") return unavailablePanel(`${title} unavailable`, state.message);
  return content(state.data);
}

export const App: React.FC = () => {
  const [activeTab, setActiveTab] = useState("visualizer");
  const [isDemoMode, setIsDemoMode] = useState(true);
  const [isSignedIn, setIsSignedIn] = useState(false);
  const [baseUrlInput, setBaseUrlInput] = useState("");
  const [tenantInput, setTenantInput] = useState("");
  const [tokenInput, setTokenInput] = useState("");
  const [connectionError, setConnectionError] = useState("");
  const [scenarios, setScenarios] = useState<DemoScenario[]>([]);
  const [activeScenarioId, setActiveScenarioId] = useState("scen_1");
  const [execution, setExecution] = useState<PipelineExecution | null>(null);
  const [isRunning, setIsRunning] = useState(false);
  const [actionError, setActionError] = useState("");
  const runSequence = useRef(0);
  const panelSequence = useRef(0);
  const [approvals, setApprovals] = useState<PanelState<ApprovalItem[]>>(unsigned);
  const [emergency, setEmergency] = useState<PanelState<EmergencyState>>(unsigned);
  const [metrics, setMetrics] = useState<PanelState<MetricsResponse>>(unsigned);
  const [catalog, setCatalog] = useState<PanelState<CatalogResponse>>(unsigned);
  const [selectedApproval, setSelectedApproval] = useState<ApprovalItem | null>(null);
  const [isApprovalModalOpen, setIsApprovalModalOpen] = useState(false);
  const emergencyState = emergency.status === "ready" ? emergency.data : null;

  const refreshPanels = async () => {
    const sequence = ++panelSequence.current;
    setApprovals({ status: "loading" }); setEmergency({ status: "loading" });
    setMetrics({ status: "loading" }); setCatalog({ status: "loading" });
    const load = async <T,>(request: () => Promise<T>, update: React.Dispatch<React.SetStateAction<PanelState<T>>>) => {
      try {
        const data = await request();
        if (panelSequence.current === sequence) update({ status: "ready", data });
      } catch (error) {
        if (panelSequence.current === sequence) update({ status: "unavailable", message: errorMessage(error) });
      }
    };
    await Promise.all([
      load(() => apiService.getApprovals(), setApprovals),
      load(() => apiService.getEmergencyState(), setEmergency),
      load(() => apiService.getMetrics(), setMetrics),
      load(() => apiService.getCatalog(), setCatalog),
    ]);
  };

  useEffect(() => {
    const loaded = apiService.getScenarios();
    setScenarios(loaded);
    void refreshPanels();
    if (apiService.isDemoMode && loaded.length) void runScenario(loaded[0].id);
    return () => {
      runSequence.current++; panelSequence.current++;
      apiService.signOut();
    };
  }, []);

  const runScenario = async (scenarioId: string) => {
    if (!apiService.isDemoMode) return;
    const available = scenarios.length ? scenarios : apiService.getScenarios();
    const scenario = available.find((item) => item.id === scenarioId);
    if (!scenario) return;
    const runId = ++runSequence.current;
    const executionId = `exec_${scenario.id}_${Date.now()}`;
    const startedAt = new Date().toISOString();
    setActiveScenarioId(scenario.id); setIsRunning(true); setActionError("");
    const initial: PipelineExecution = {
      executionId, scenarioId: scenario.id, actionId: `act_${scenario.id}`, tenantId: "tenant_corp_alpha", agentId: "ag_procure_42",
      amountMinor: scenario.parameters.agentAmountMinor, currency: scenario.parameters.currency, startedAt,
      overallStatus: "RUNNING", steps: scenario.steps.map((step) => ({ ...step, status: "IDLE", timestamp: undefined })),
    };
    setExecution(initial);
    if (emergencyState?.isPaused) {
      setExecution({ ...initial, overallStatus: "PAUSED", completedAt: new Date().toISOString(),
        steps: scenario.steps.map((step) => ({ ...step, status: "SKIPPED", error: "EMERGENCY_PAUSE_ACTIVE: Demo workspace paused (§21, §67)" })),
      });
      setIsRunning(false); return;
    }
    try {
      const result = await apiService.executeScenario(scenario.id, (updatedStep, index) => {
        if (runSequence.current !== runId || !apiService.isDemoMode) return;
        setExecution((current) => current?.executionId === executionId
          ? { ...current, steps: current.steps.map((step, i) => i === index ? updatedStep : step) } : current);
      });
      if (runSequence.current === runId && apiService.isDemoMode) setExecution(result);
    } catch (error) {
      if (runSequence.current === runId) setActionError(errorMessage(error));
    } finally {
      if (runSequence.current === runId) setIsRunning(false);
    }
  };

  const clearWorkspace = () => {
    panelSequence.current++; runSequence.current++;
    setIsRunning(false); setExecution(null); setSelectedApproval(null); setIsApprovalModalOpen(false);
    setActionError(""); setConnectionError("");
    setApprovals(unsigned); setEmergency(unsigned); setMetrics(unsigned); setCatalog(unsigned);
  };
  const handleSignOut = () => {
    apiService.signOut(); clearWorkspace(); setIsSignedIn(false); setTokenInput(""); setTenantInput("");
  };
  const handleToggleDemoMode = async () => {
    const next = !isDemoMode;
    apiService.signOut(); apiService.setDemoMode(next);
    clearWorkspace(); setIsDemoMode(next); setIsSignedIn(false); setTokenInput(""); setTenantInput("");
    setScenarios(apiService.getScenarios());
    if (next) await refreshPanels();
  };
  const handleConnect = async (event: React.FormEvent) => {
    event.preventDefault();
    clearWorkspace();
    apiService.setBaseUrl(baseUrlInput); apiService.setTenantId(tenantInput); apiService.setAuthToken(tokenInput);
    setTokenInput("");
    if (!apiService.isLiveConnected) {
      apiService.signOut(); setIsSignedIn(false);
      setConnectionError("Enter a tenant, bearer token, and HTTP(S) API base URL without credentials, query, or fragment.");
      return;
    }
    setIsSignedIn(true);
    await refreshPanels();
  };
  const handlePause = async (action: EmergencyControlAction, operatorId: string, reason: string) => {
    const sequence = panelSequence.current;
    setActionError("");
    try {
      const state = await apiService.triggerEmergencyPause(operatorId, `${action}: ${reason}`);
      if (sequence !== panelSequence.current) return;
      setEmergency({ status: "ready", data: state }); runSequence.current++; setIsRunning(false);
      if (execution) setExecution({ ...execution, overallStatus: "PAUSED", completedAt: new Date().toISOString() });
    } catch (error) {
      if (sequence === panelSequence.current) setEmergency({ status: "unavailable", message: errorMessage(error) });
      throw error;
    }
  };
  const handleResume = async () => {
    const sequence = panelSequence.current;
    setActionError("");
    try {
      const state = await apiService.triggerEmergencyResume("sec_admin");
      if (sequence === panelSequence.current) setEmergency({ status: "ready", data: state });
    } catch (error) {
      if (sequence === panelSequence.current) {
        setEmergency({ status: "unavailable", message: errorMessage(error) }); setActionError(errorMessage(error));
      }
    }
  };
  const handleDecision = async (id: string, decision: "APPROVED" | "REJECTED", reason: string) => {
    const sequence = panelSequence.current;
    try {
      const updated = await apiService.resolveApproval(id, decision, reason);
      if (sequence === panelSequence.current) setApprovals((current) => current.status === "ready"
        ? { status: "ready", data: current.data.map((item) => item.id === id ? updated : item) } : current);
    } catch (error) {
      if (sequence === panelSequence.current && !apiService.isDemoMode) {
        setApprovals({ status: "unavailable", message: errorMessage(error) });
      }
      throw error;
    }
  };

  return <div className="min-h-screen bg-[radial-gradient(circle_at_top_left,_#e0edff_0,_transparent_32rem)] bg-slate-100 flex flex-col font-sans text-slate-800">
    <Navbar activeTab={activeTab} onTabChange={setActiveTab} isPaused={emergencyState?.isPaused ?? null}
      onPause={handlePause} onResume={handleResume} isDemoMode={isDemoMode} onToggleDemoMode={handleToggleDemoMode}
      controlsDisabled={!isDemoMode && !isSignedIn} />
    {emergencyState && <EmergencyBanner state={emergencyState} onResume={handleResume} />}
    {!isDemoMode && emergency.status !== "ready" && <div className="px-4 py-3 border-b border-amber-200 bg-amber-50" role="status">
      <strong>Emergency status {emergency.status === "loading" ? "loading" : "unavailable"}.</strong>{" "}
      {emergency.status === "unavailable" ? emergency.message : "Waiting for live API confirmation."}
    </div>}
    {actionError && <div className="bg-rose-50 border-b border-rose-200 px-4 py-3" role="alert">
      <div className="max-w-7xl mx-auto flex items-start justify-between gap-4 text-sm text-rose-800">
        <p><span className="font-bold">Action not confirmed:</span> {actionError}</p>
        <button type="button" className="font-semibold underline underline-offset-2" onClick={() => setActionError("")}>Dismiss</button>
      </div>
    </div>}
    <main id={`panel-${activeTab}`} role="tabpanel" aria-labelledby={`tab-${activeTab}`}
      className="flex-1 max-w-[1440px] w-full mx-auto px-4 sm:px-6 lg:px-8 py-6 sm:py-8">
      <div className="mb-6 rounded-2xl border border-slate-200 bg-white px-4 py-3.5 shadow-sm">
        <p className="text-sm font-bold text-slate-900">{isDemoMode ? "Deterministic demo workspace" : "Live API workspace"}</p>
        <p className="text-xs text-slate-600 mt-1">{isDemoMode
          ? "Demo data. Local fixtures only. All 8 scenarios run without network, payment, or model calls."
          : isSignedIn ? `Live credentials configured for tenant ${apiService.tenantId}. Each panel reports its own API result.`
          : "Not signed in. Live data and actions are unavailable."}</p>
      </div>
      {!isDemoMode && <section aria-labelledby="live-connection-title" className="mb-6 rounded-xl border border-slate-200 bg-white p-5">
        <h2 id="live-connection-title" className="font-bold text-slate-900">Live API connection</h2>
        <p id="live-credential-help" className="text-xs text-slate-600 my-2">The bearer token is held in memory until sign-out, workspace change, or page reload.</p>
        <p className="text-xs text-slate-600 mb-3">Local development API: http://localhost:8000. Other API origins must be permitted by the deployment's security policy.</p>
        <form onSubmit={handleConnect} className="space-y-3">
          <div><label htmlFor="live-api-url" className="block text-sm font-medium">Live API base URL</label>
            <input id="live-api-url" type="url" required value={baseUrlInput} onChange={(event) => setBaseUrlInput(event.target.value)}
              placeholder="http://localhost:8000" autoComplete="off" className="w-full mt-1 border border-slate-300 rounded-lg px-3 py-2" /></div>
          <div><label htmlFor="live-tenant-id" className="block text-sm font-medium">Live tenant ID</label>
            <input id="live-tenant-id" type="text" required value={tenantInput} onChange={(event) => setTenantInput(event.target.value)}
              autoComplete="off" className="w-full mt-1 border border-slate-300 rounded-lg px-3 py-2" /></div>
          <div><label htmlFor="live-bearer-token" className="block text-sm font-medium">Live API bearer token</label>
            <input id="live-bearer-token" type="password" required value={tokenInput} onChange={(event) => setTokenInput(event.target.value)}
              autoComplete="off" spellCheck={false} aria-describedby="live-credential-help" className="w-full mt-1 border border-slate-300 rounded-lg px-3 py-2" /></div>
          <div className="flex flex-wrap gap-3">
            <button type="submit" className="px-4 py-2 bg-blue-700 text-white rounded-lg font-semibold">Connect to live API</button>
            {isSignedIn && <>
              <button type="button" onClick={() => { setSelectedApproval(null); setIsApprovalModalOpen(false); void refreshPanels(); }}
                className="px-4 py-2 border border-slate-300 rounded-lg">Refresh live panels</button>
              <button type="button" onClick={handleSignOut} className="px-4 py-2 border border-slate-300 rounded-lg">Sign out</button>
            </>}
          </div>
          {connectionError && <p role="alert" className="text-sm text-rose-700">{connectionError}</p>}
        </form>
      </section>}
      {isDemoMode && activeTab === "visualizer" && <div className="space-y-6">
        <PipelineVisualizer execution={execution} /><ScenarioRunner scenarios={scenarios} activeScenarioId={activeScenarioId} isRunning={isRunning} onSelectScenario={runScenario} />
      </div>}
      {isDemoMode && activeTab === "scenarios" && <div className="space-y-6">
        <ScenarioRunner scenarios={scenarios} activeScenarioId={activeScenarioId} isRunning={isRunning} onSelectScenario={runScenario} /><PipelineVisualizer execution={execution} />
      </div>}
      {!isDemoMode && (activeTab === "visualizer" || activeTab === "scenarios") && unavailablePanel("Live pipeline unavailable", "The API does not provide live scenario or pipeline events. Switch to demo data to run the 8 local scenarios.")}
      {activeTab === "approvals" && panelContent("Approvals", approvals, (items) => <ApprovalList approvals={items} onSelect={(item) => { setSelectedApproval(item); setIsApprovalModalOpen(true); }} />)}
      {isDemoMode && activeTab === "buyer" && <BuyerArea />}
      {isDemoMode && activeTab === "merchant" && <MerchantArea />}
      {isDemoMode && activeTab === "org" && <OrgArea />}
      {isDemoMode && activeTab === "security" && <SecurityArea />}
      {!isDemoMode && activeTab === "buyer" && unavailablePanel("Buyer dashboard unavailable", "The live API does not expose buyer dashboard totals or agent limits.")}
      {!isDemoMode && activeTab === "org" && unavailablePanel("Organization dashboard unavailable", "The live API does not expose department budgets or governance chains.")}
      {!isDemoMode && activeTab === "merchant" && <div className="space-y-4">
        {unavailablePanel("Merchant dashboard unavailable", "Merchant stock reservations and dashboard totals are not supplied by the live catalog endpoint.")}
        {panelContent("Catalog", catalog, (data) => <section aria-label="Live catalog" className="bg-white border border-slate-200 rounded-xl p-5">
          <h2 className="font-bold">Live catalog</h2>
          <p>{data.products.length === 0 ? "No products returned by the live API." : `${data.products.length} products returned by the live API.`}</p>
          <pre className="mt-3 overflow-auto text-xs whitespace-pre-wrap">{JSON.stringify(data.products, null, 2)}</pre>
        </section>)}
      </div>}
      {!isDemoMode && activeTab === "security" && <div className="space-y-4">
        {unavailablePanel("Security dashboard unavailable", "The live API does not expose incidents, quarantines, or audit-chain verification for this panel.")}
        {panelContent("Metrics", metrics, (data) => <section aria-label="Live metrics" className="bg-white border border-slate-200 rounded-xl p-5">
          <h2 className="font-bold">Live metrics</h2><p>Reported status: {data.status ?? "Unknown"}</p>
          <pre className="mt-3 overflow-auto text-xs whitespace-pre-wrap">{JSON.stringify(data.metrics, null, 2)}</pre>
        </section>)}
      </div>}
    </main>
    <ApprovalModal item={selectedApproval} isOpen={isApprovalModalOpen} onClose={() => setIsApprovalModalOpen(false)}
      onApprove={(id, reason) => handleDecision(id, "APPROVED", reason)} onReject={(id, reason) => handleDecision(id, "REJECTED", reason)} />
    <footer className="bg-slate-950 border-t border-slate-800 py-5 text-center text-xs text-slate-400">
      <div className="px-4 font-mono">AgentPay Control Plane • Deterministic policy boundary • Integer minor units • Fail-closed governance</div>
    </footer>
  </div>;
};
