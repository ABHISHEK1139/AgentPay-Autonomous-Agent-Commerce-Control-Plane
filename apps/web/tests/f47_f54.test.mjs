import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
const dependencyRequire = createRequire(process.env.AGENTPAY_WEB_TEST_DEPENDENCIES || import.meta.url);
const React = dependencyRequire("react");
const { renderToStaticMarkup } = dependencyRequire("react-dom/server");
import { ControlCenterApiService, formatMinorCurrency } from "../src/services/api.ts";
import { MOCK_APPROVAL_ITEMS, MOCK_BUYER_AGENTS, MOCK_MERCHANT_PRODUCTS, MOCK_ORG_DEPARTMENTS } from "../src/services/mockData.ts";
import { DEMO_SCENARIOS } from "../src/services/scenarioData.ts";
import { appHarness, loadWebModule } from "./renderHarness.mjs";

const liveService = () => {
  const service = new ControlCenterApiService();
  service.setDemoMode(false);
  service.setBaseUrl("http://localhost:8000");
  service.setTenantId("tenant_live");
  service.setAuthToken("test-token");
  return service;
};
const response = (body) => ({ ok: true, status: 200, json: async () => body });
const record = (extra = {}) => ({
  approval_id: "appr_sparse", tenant_id: "tenant_live", status: "PENDING",
  action_id: "act_sparse", action_version: 1, amount_minor: 1000, currency: "JPY",
  agent_id: "agent_sparse", principal_id: "user_sparse", merchant_id: "merchant_sparse",
  resource_id: "product_sparse", requested_at: "2026-11-30T00:00:00Z", ...extra,
});
const numeric = (formatted) => (formatted.includes("-") ? "-" : "") + (formatted.match(/\d[\d,]*(?:\.\d+)?/)?.[0].replaceAll(",", "") ?? "");
const render = (component, props) => renderToStaticMarkup(React.createElement(component, props));
const flush = async (harness) => {
  harness.render();
  harness.flushEffects();
  for (let i = 0; i < 8; i++) await Promise.resolve();
  harness.render();
};

// Corrects the unfinished JPY substring and ISK /1000 expectations: ISO Table A.1
// (SIX, published 2026-09-17) gives both currencies exponent 0. 1000 JPY == 1000,
// 1234 ISK == 1234. ICU may use a currency symbol or code; compare the full number.
test("F-54 currency formatting uses exact ISO values and never invents defaults", () => {
  for (const [minor, code, expected] of [
    [1000, "JPY", "1000"], [1234, "ISK", "1234"], [1234, "CLP", "1234"],
    [1234, "KWD", "1.234"], [1234, "IQD", "1.234"], [1234, "LYD", "1.234"],
    [12345, "CLF", "1.2345"], [12345, "UYW", "1.2345"],
    [1234, "USD", "12.34"], [1234, "INR", "12.34"], [-1234, "KWD", "-1.234"],
    [-1, "KWD", "-0.001"], [0, "JPY", "0"],
    [Number.MAX_SAFE_INTEGER, "KWD", "9007199254740.991"],
    [Number.MAX_SAFE_INTEGER, "USD", "90071992547409.91"],
  ]) assert.equal(numeric(formatMinorCurrency(minor, code)), expected, code);
  assert.equal(formatMinorCurrency(1234, ""), "1234 unknown currency minor units");
  assert.match(formatMinorCurrency(1234, "NOPE"), /^1234 .*NOPE.*unknown currency.*minor units$/);
  assert.equal(numeric(formatMinorCurrency(1234, " kwd ")), "1.234");
});

test("F-54 every backend currency and active ISO snapshot has the correct exponent", () => {
  const backend = readFileSync(new URL("../../api/src/agentpay/domain/currencies.py", import.meta.url), "utf8");
  const entries = [...backend.matchAll(/CurrencyInfo\(code="([A-Z]{3})", exponent=(\d)/g)];
  assert.ok(entries.length > 50, "Backend parity test must cover the real registry");
  for (const [, code, exponent] of entries) {
    assert.equal(numeric(formatMinorCurrency(123456, code)), (123456 / 10 ** Number(exponent)).toFixed(Number(exponent)), code);
  }
  const snapshot = JSON.parse(readFileSync(new URL("./iso4217-active.snapshot.json", import.meta.url), "utf8"));
  assert.ok(Object.keys(snapshot.exponents).length > 170, "Cover active currencies beyond the backend subset");
  for (const [code, exponent] of Object.entries(snapshot.exponents)) {
    // ESC-07: backend deliberately retains XTS with a synthetic exponent 2.
    if (code === "XTS") continue;
    const formatted = formatMinorCurrency(123456, code);
    if (exponent === null) assert.match(formatted, /minor units/, code);
    else assert.equal(numeric(formatted), (123456 / 10 ** exponent).toFixed(exponent), code);
  }
});

test("F-47 every live operation requires explicit tenant and memory credential before fetch", async () => {
  const service = new ControlCenterApiService();
  service.setDemoMode(false);
  service.setBaseUrl("http://localhost:8000");
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => { calls++; return response({}); };
  try {
    assert.equal(service.tenantId, "");
    for (const operation of [
      () => service.getEmergencyState(), () => service.getApprovals(), () => service.getMetrics(),
      () => service.getCatalog(), () => service.triggerEmergencyPause("operator", "contain"),
      () => service.triggerEmergencyResume("operator"), () => service.executeAction({}),
    ]) await assert.rejects(operation, /tenant|bearer|signed in/i);
    assert.equal(calls, 0);
    service.setTenantId("tenant_live");
    await assert.rejects(() => service.getApprovals(), /bearer|signed in/i);
    assert.equal(calls, 0);
    service.setAuthToken("memory-secret");
    assert.equal(service.buildHeaders().Authorization, "Bearer memory-secret");
    service.signOut();
    assert.equal(service.authToken, "");
    assert.equal(service.tenantId, "");
    assert.equal(service.buildHeaders().Authorization, undefined);
    await assert.rejects(() => service.getMetrics(), /tenant|bearer|signed in/i);
    assert.equal(calls, 0);
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 live reads fail closed on offline, HTTP, invalid JSON, and malformed bodies", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  const operations = [
    ["emergency status", () => service.getEmergencyState()], ["approvals", () => service.getApprovals()],
    ["metrics", () => service.getMetrics()], ["catalog", () => service.getCatalog()],
  ];
  try {
    for (const [kind, fetcher] of [
      ["offline", async () => { throw new Error("offline"); }],
      ["HTTP", async () => ({ ok: false, status: 403, json: async () => ({ error: { code: "FORBIDDEN" } }) })],
      ["JSON", async () => ({ ok: true, json: async () => { throw new Error("bad JSON"); } })],
      ["malformed", async () => response({})],
      ["null", async () => response(null)],
    ]) {
      globalThis.fetch = fetcher;
      for (const [label, operation] of operations) {
        await assert.rejects(operation, /Live|response|JSON/, `${kind}: ${label} must be unavailable`);
      }
    }
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 a failed refresh discards live approval cache and cannot authorize stale facts", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => response({ approvals: [record({ risk_score: 0.1, merchant_verified: true })] });
    assert.equal((await service.getApprovals()).length, 1);
    globalThis.fetch = async () => { throw new Error("offline"); };
    await assert.rejects(() => service.getApprovals(), /Live approvals unavailable/);
    await assert.rejects(() => service.resolveApproval("appr_sparse", "APPROVED"), /current approval queue|refresh/i);
    globalThis.fetch = async () => response({ approvals: [] });
    assert.deepEqual(await service.getApprovals(), [], "A server-confirmed empty queue remains valid");
    globalThis.fetch = async () => response({ products: [] });
    assert.deepEqual((await service.getCatalog()).products, [], "A server-confirmed empty catalog remains valid");
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 live approvals preserve only supplied facts and do not reuse earlier context", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => response({ approvals: [record({ merchant_verified: true, risk_score: 0.1 })] });
    await service.getApprovals();
    globalThis.fetch = async () => response({ approvals: [record()] });
    const [item] = await service.getApprovals();
    for (const value of [
      item.risk.level, item.risk.score, item.risk.factors, item.merchant.isVerified,
      item.merchant.trustScore, item.evidence.hashSha256, item.evidence.priceSource,
      item.evidence.observedPriceMinor, item.evidence.inventorySnapshot, item.evidence.snapshotTimestamp,
      item.recommendation.confidence, item.recommendation.rationale, item.conflicts,
      item.policy.singleActionLimitMinor, item.policy.policyVersion, item.expiresAt,
    ]) assert.equal(value, null, "Missing facts must remain unknown");
    assert.equal(item.howMuch.currency, "JPY");
    assert.equal(numeric(item.howMuch.formatted), "1000");
    const { ApprovalContextView } = loadWebModule("features/approval/ApprovalContextView.tsx");
    const { ApprovalList } = loadWebModule("features/approval/ApprovalList.tsx");
    const html = render(ApprovalContextView, { item });
    assert.match(html, /Unknown/);
    assert.doesNotMatch(html, /Verified Merchant|85\/100|pending-evidence-digest|0 conflicting|NaN|Invalid Date/);
    assert.match(render(ApprovalList, { approvals: [item], onSelect() {} }), /Unknown/);
    globalThis.fetch = async () => response({ approvals: [{ approval_id: "minimal" }] });
    const [minimal] = await service.getApprovals();
    assert.equal(minimal.howMuch.amountMinor, null);
    assert.equal(minimal.howMuch.currency, null);
    assert.equal(minimal.createdAt, null);
    assert.match(render(ApprovalContextView, { item: minimal }), /Unknown/);
    assert.doesNotMatch(render(ApprovalList, { approvals: [minimal], onSelect() {} }), /NaN|Invalid Date|1970/);
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 200 responses cannot fabricate successful emergency or approval mutations", async () => {
  const originalFetch = globalThis.fetch;
  try {
    for (const body of [{}, null, { paused: "false" }]) {
      globalThis.fetch = async () => response(body);
      await assert.rejects(() => liveService().triggerEmergencyPause("operator", "contain"), /paused|response|confirm/i);
      await assert.rejects(() => liveService().triggerEmergencyResume("operator"), /paused|response|confirm/i);
    }
    const service = liveService();
    globalThis.fetch = async () => response({ approvals: [record()] });
    await service.getApprovals();
    let calls = 0;
    globalThis.fetch = async () => { calls++; return response({}); };
    await assert.rejects(() => service.resolveApproval("appr_sparse", "APPROVED"), /confirm|status|response/i);
    assert.equal(calls, 1, "Unconfirmed grants must never execute");
    await assert.rejects(() => service.executeAction({}), /status|response/i);
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 live emergency mutations let the server derive operator identity", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, options) => {
    calls.push(JSON.parse(options.body));
    return response({ paused: String(url).endsWith("/pause"), metadata: { operator_id: "server-principal", scope: "TENANT:tenant_live" } });
  };
  try {
    const state = await service.triggerEmergencyPause("untrusted-browser-principal", "contain");
    assert.equal(state.pausedBy, "server-principal");
    await service.triggerEmergencyResume("hardcoded-demo-principal");
    for (const body of calls) assert.equal(body.operator_id, undefined, "A browser must not assert the actor from a demo ID");
    const { EmergencyControlsModal } = loadWebModule("features/emergency/EmergencyControlsModal.tsx");
    const html = render(EmergencyControlsModal, { isOpen: true, isDemoMode: false, onClose() {}, onConfirm() {} });
    assert.doesNotMatch(html, /emergency-operator-id/);
    assert.match(html, /authenticated credential|bearer token/);
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 in-flight responses cannot repopulate a signed-out live queue", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  let release;
  globalThis.fetch = () => new Promise((resolve) => { release = resolve; });
  try {
    const pending = service.getApprovals();
    service.setAuthToken("");
    release(response({ approvals: [record()] }));
    await assert.rejects(() => pending, /connection|changed|signed out/i);
    service.setAuthToken("replacement-token");
    await assert.rejects(() => service.resolveApproval("appr_sparse", "APPROVED"), /current approval queue|refresh/i);
  } finally { globalThis.fetch = originalFetch; }
});

for (const [label, invoke, body] of [
  ["approval queue", (service) => service.getApprovals(), { approvals: [record()] }],
  ["emergency status", (service) => service.getEmergencyState(), { paused: false }],
  ["metrics", (service) => service.getMetrics(), { status: "healthy", metrics: {} }],
  ["catalog", (service) => service.getCatalog(), { products: [] }],
  ["emergency pause", (service) => service.triggerEmergencyPause("operator", "contain"), { paused: true }],
  ["emergency resume", (service) => service.triggerEmergencyResume("operator"), { paused: false }],
  ["action execution", (service) => service.executeAction({}), { status: "COMPLETED" }],
]) {
  test(`F-47 ${label} discards credentials replaced before the public operation resumes`, async () => {
    const service = liveService();
    const originalFetch = globalThis.fetch;
    globalThis.fetch = async () => ({ ok: true, json: async () => {
      // Replace the credential after liveRequest's validation but before its caller resumes.
      queueMicrotask(() => queueMicrotask(() => service.setAuthToken("replacement-token")));
      return body;
    } });
    try {
      await assert.rejects(() => invoke(service), /connection|changed|signed out/i);
      await assert.rejects(() => service.resolveApproval("appr_sparse", "APPROVED"), /current approval queue|refresh/i);
    } finally { globalThis.fetch = originalFetch; }
  });
}

test("F-47 malformed metric status cannot reach the live panel as a renderable fact", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  try {
    for (const status of [{ healthy: true }, ["healthy"], 1, true, ""]) {
      globalThis.fetch = async () => response({ status, metrics: {} });
      await assert.rejects(() => service.getMetrics(), /status|response/i);
    }
    for (const status of [undefined, null, "healthy", "unavailable"]) {
      globalThis.fetch = async () => response({ status, metrics: {} });
      assert.equal((await service.getMetrics()).status, status ?? undefined);
    }
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 approval grant cannot execute after credentials change between awaited phases", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => response({ approvals: [record()] });
    await service.getApprovals();
    const calls = [];
    globalThis.fetch = async (url) => {
      calls.push(String(url));
      return { ok: true, json: async () => {
        if (String(url).endsWith("/approve")) {
          // Change connection after JSON's liveRequest check but before its caller resumes.
          queueMicrotask(() => queueMicrotask(() => service.setAuthToken("replacement-token")));
          return { status: "APPROVED" };
        }
        return { status: "COMPLETED" };
      } };
    };
    await assert.rejects(() => service.resolveApproval("appr_sparse", "APPROVED"), /connection|changed|signed out/i);
    assert.equal(calls.length, 1, "Do not execute a grant under a replacement credential");
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 an unconfirmed decision requires a fresh queue before retry", async () => {
  const service = liveService();
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => response({ approvals: [record()] });
    await service.getApprovals();
    let calls = 0;
    globalThis.fetch = async () => { calls++; throw new Error("offline"); };
    await assert.rejects(() => service.resolveApproval("appr_sparse", "APPROVED"), /unavailable/);
    await assert.rejects(() => service.resolveApproval("appr_sparse", "APPROVED"), /current approval queue|refresh/i);
    assert.equal(calls, 1, "Do not retry an uncertain mutation without rereading the server");
  } finally { globalThis.fetch = originalFetch; }
});

test("F-47 live mode cannot run fixture scenarios; all eight demo scenarios need no network", async (t) => {
  const service = liveService();
  assert.deepEqual(service.getScenarios(), []);
  await assert.rejects(() => service.executeScenario("scen_1"), /demo|simulation/i);
  service.setDemoMode(true);
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async () => { calls++; throw new Error("Demo must not contact the network"); };
  t.mock.timers.enable({ apis: ["setInterval"] });
  try {
    assert.equal(service.getScenarios().length, 8);
    await service.getApprovals(); await service.getEmergencyState(); await service.getMetrics(); await service.getCatalog();
    const runs = service.getScenarios().map((scenario) => service.executeScenario(scenario.id));
    t.mock.timers.tick(4000);
    const executions = await Promise.all(runs);
    assert.equal(executions.length, 8);
    executions.forEach((execution, index) => {
      assert.equal(execution.scenarioId, DEMO_SCENARIOS[index].id);
      assert.equal(execution.steps.length, 10);
      assert.ok(execution.steps.every((step) => step.status !== "IDLE"));
    });
    assert.equal(calls, 0);
  } finally { globalThis.fetch = originalFetch; }
});

for (const [currency, amount, expected] of [["JPY", 1234, "1234"], ["KWD", 1234, "1.234"], ["CLF", 12345, "1.2345"], ["NOPE", 1234, "1234"]]) {
  test(`F-54 rendered approval, dashboard, scenario, pipeline amounts use ${currency}`, () => {
    const money = formatMinorCurrency(amount, currency);
    const expectedText = currency === "NOPE" ? /1234 .*unknown currency.*minor units/ : new RegExp(expected.replace(".", "\\."));
    const { ApprovalContextView } = loadWebModule("features/approval/ApprovalContextView.tsx");
    const approval = structuredClone(MOCK_APPROVAL_ITEMS[0]);
    approval.howMuch = { amountMinor: amount, currency, formatted: "stale formatting" };
    approval.policy.singleActionLimitMinor = amount;
    approval.policy.currentDailySpentMinor = amount;
    approval.policy.dailyLimitMinor = amount;
    const approvalHtml = render(ApprovalContextView, { item: approval });
    assert.match(approvalHtml, expectedText);
    assert.doesNotMatch(approvalHtml, /stale formatting/);
    const { ScenarioCard } = loadWebModule("features/scenarios/ScenarioCard.tsx");
    const scenario = structuredClone(DEMO_SCENARIOS[0]);
    scenario.parameters = { ...scenario.parameters, currency, agentAmountMinor: amount, autonomousLimitMinor: amount };
    const { PipelineVisualizer } = loadWebModule("features/pipeline/PipelineVisualizer.tsx");
    const execution = { executionId: "exec", scenarioId: scenario.id, actionId: "act", tenantId: "tenant", agentId: "agent", currency, amountMinor: amount, overallStatus: "COMPLETED", startedAt: "2026-11-30T00:00:00Z", steps: [] };
    for (const html of [render(ScenarioCard, { scenario, isActive: false, isRunning: false, onRun() {} }), render(PipelineVisualizer, { execution })]) {
      assert.ok(html.includes(money), `Expected rendered exact amount ${money}`);
    }
    const mock = { MOCK_BUYER_AGENTS: [{ ...MOCK_BUYER_AGENTS[0], currency, singleLimitMinor: amount, dailyLimitMinor: amount, dailySpentMinor: amount }],
      MOCK_MERCHANT_PRODUCTS: [{ ...MOCK_MERCHANT_PRODUCTS[0], currency, priceMinor: amount }],
      MOCK_ORG_DEPARTMENTS: [{ ...MOCK_ORG_DEPARTMENTS[0], currency, budgetAllocatedMinor: amount, budgetSpentMinor: amount }] };
    for (const name of ["BuyerArea", "MerchantArea", "OrgArea"]) {
      const { [name]: Component } = loadWebModule(`features/dashboard/${name}.tsx`, { "../../services/mockData": mock });
      const html = render(Component, {});
      assert.ok(html.includes(money), `${name} must render ${money}`);
      assert.doesNotMatch(html, /₹/, `${name} must not inject INR for ${currency}`);
    }
  });
}

test("F-47 App connects through a labeled memory-only form, clears credentials on sign-out, and isolates live panels", async () => {
  const service = new ControlCenterApiService();
  // Resolve scenario animation immediately so this test exercises transitions without timers.
  service.executeScenario = async () => ({ scenarioId: "scen_1", steps: [] });
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (url) => {
    calls++;
    if (String(url).endsWith("/approvals")) return response({ approvals: [record()] });
    throw new Error("offline");
  };
  try {
    const harness = appHarness(service);
    await flush(harness);
    await harness.child("Navbar").props.onToggleDemoMode();
    await flush(harness);
    assert.match(harness.text(), /not signed in/i);
    assert.equal(harness.child("ScenarioRunner"), undefined, "Demo scenario tiles must not appear in live mode");
    assert.equal(harness.child("PipelineVisualizer"), undefined, "Old demo execution must be hidden");
    assert.equal(calls, 0, "Unsigned live mode must not issue requests");
    const token = harness.nodes((node) => node.type === "input" && node.props.type === "password")[0];
    const tenant = harness.nodes((node) => node.type === "input" && /tenant/i.test(node.props.id ?? ""))[0];
    const url = harness.nodes((node) => node.type === "input" && node.props.type === "url")[0];
    assert.ok(token && tenant && url, "Connection form needs token, tenant, URL inputs");
    for (const input of [token, tenant, url]) assert.ok(harness.nodes((node) => node.type === "label" && node.props.htmlFor === input.props.id).length);
    token.props.onChange({ target: { value: "memory-ui-token" } });
    tenant.props.onChange({ target: { value: "tenant_live" } });
    url.props.onChange({ target: { value: "http://localhost:8000" } });
    harness.render();
    const form = harness.nodes((node) => node.type === "form")[0];
    assert.ok(form);
    await form.props.onSubmit({ preventDefault() {} });
    await flush(harness);
    assert.equal(service.authToken, "memory-ui-token");
    assert.equal(service.tenantId, "tenant_live");
    assert.equal(harness.nodes((node) => node.type === "input" && node.props.type === "password")[0].props.value, "");
    assert.match(harness.text(), /emergency.*unavailable/i);
    harness.child("Navbar").props.onTabChange("approvals"); await flush(harness);
    assert.equal(harness.child("ApprovalList").props.approvals[0].id, "appr_sparse", "Approval success remains visible when emergency fails");
    for (const [tab, component] of [["buyer", "BuyerArea"], ["merchant", "MerchantArea"], ["org", "OrgArea"], ["security", "SecurityArea"]]) {
      harness.child("Navbar").props.onTabChange(tab); await flush(harness);
      assert.equal(harness.child(component), undefined, `${component} fixtures cannot appear in live mode`);
      assert.match(harness.text(), /unavailable/i);
    }
    const signout = harness.nodes((node) => node.type === "button" && /sign out/i.test(String(node.props.children)))[0];
    assert.ok(signout);
    await signout.props.onClick(); await flush(harness);
    assert.equal(service.authToken, "");
    assert.equal(service.tenantId, "");
    assert.match(harness.text(), /not signed in/i);
    assert.equal(harness.child("ApprovalList"), undefined);
    const app = readFileSync(new URL("../src/app/App.tsx", import.meta.url), "utf8");
    const api = readFileSync(new URL("../src/services/api.ts", import.meta.url), "utf8");
    assert.doesNotMatch(app + api, /localStorage|sessionStorage|document\.cookie|URLSearchParams/);
  } finally { globalThis.fetch = originalFetch; }
});
