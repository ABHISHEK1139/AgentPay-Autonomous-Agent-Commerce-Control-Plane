import test from "node:test";
import assert from "node:assert/strict";
import { DEMO_SCENARIOS } from "../src/services/scenarioData.ts";
import { MOCK_APPROVAL_ITEMS } from "../src/services/mockData.ts";

test("Demo Scenarios 1–8 completeness per §112", () => {
  assert.equal(DEMO_SCENARIOS.length, 8, "Must contain all 8 scenarios");

  const expectedOutcomes = [
    "ALLOW",
    "REVIEW",
    "DENY",
    "PRICE_MISMATCH",
    "INVENTORY_MISMATCH",
    "RECONCILIATION",
    "EVIDENCE_CONFLICT",
    "DENY",
  ];

  DEMO_SCENARIOS.forEach((scen, idx) => {
    assert.equal(scen.number, idx + 1, `Scenario number must match index + 1`);
    assert.equal(
      scen.expectedOutcome,
      expectedOutcomes[idx],
      `Scenario ${idx + 1} outcome mismatch`
    );

    // Each scenario must have all 10 inspectable pipeline steps (§111)
    assert.equal(scen.steps.length, 10, `Scenario ${idx + 1} must contain all 10 steps`);

    const stepIds = scen.steps.map((s) => s.id);
    const expectedStepIds = [
      "USER_INTENT",
      "AGENT_IDENTITY",
      "PRODUCT_DISCOVERY",
      "EVIDENCE",
      "RECOMMENDATION",
      "JEV",
      "POLICY",
      "APPROVAL",
      "PAYMENT",
      "ORDER",
    ];
    assert.deepEqual(stepIds, expectedStepIds, `Scenario ${idx + 1} step sequence mismatch`);
  });
});

test("Human Approval Screen displays all 11 decision context fields per §66", () => {
  assert.ok(MOCK_APPROVAL_ITEMS.length > 0, "Must contain approval items");

  for (const item of MOCK_APPROVAL_ITEMS) {
    // 1. WHO
    assert.ok(item.who && item.who.agentId && item.who.principalId, "Missing WHO field");
    // 2. WHAT
    assert.ok(item.what && item.what.actionType && item.what.domain, "Missing WHAT field");
    // 3. WHY
    assert.ok(item.why && item.why.intentPurpose, "Missing WHY field");
    // 4. HOW MUCH
    assert.ok(item.howMuch && typeof item.howMuch.amountMinor === "number", "Missing HOW MUCH field");
    // 5. MERCHANT
    assert.ok(item.merchant && item.merchant.name, "Missing MERCHANT field");
    // 6. PRODUCT
    assert.ok(item.product && item.product.productId, "Missing PRODUCT field");
    // 7. EVIDENCE
    assert.ok(item.evidence && item.evidence.priceSource && item.evidence.hashSha256, "Missing EVIDENCE field");
    // 8. POLICY
    assert.ok(item.policy && item.policy.triggeredRule, "Missing POLICY field");
    // 9. RISK
    assert.ok(item.risk && item.risk.level && typeof item.risk.score === "number", "Missing RISK field");
    // 10. RECOMMENDATION
    assert.ok(item.recommendation && item.recommendation.advisor && item.recommendation.action, "Missing RECOMMENDATION field");
    // 11. CONFLICTS
    assert.ok(Array.isArray(item.conflicts), "Missing CONFLICTS field");
  }
});

test("Emergency Kill Switch state transitions per §21 and §67", async () => {
  const { apiService } = await import("../src/services/api.ts");

  // Initial state should not be paused
  let state = await apiService.getEmergencyState();
  assert.equal(state.isPaused, false);

  // Trigger emergency pause
  state = await apiService.triggerEmergencyPause("sec_operator_42", "Threat detection simulation");
  assert.equal(state.isPaused, true);
  assert.equal(state.pausedBy, "sec_operator_42");

  // Resume operations
  state = await apiService.triggerEmergencyResume("sec_admin");
  assert.equal(state.isPaused, false);
});

test("Frontend ARIA and keyboard accessibility contracts per §121", async () => {
  const fs = await import("node:fs");
  const path = await import("node:path");
  const url = await import("node:url");

  const __dirname = path.dirname(url.fileURLToPath(import.meta.url));
  const srcDir = path.resolve(__dirname, "../src");

  // 1. Modal dialog ARIA & Escape key handling
  const modalContent = fs.readFileSync(path.join(srcDir, "components/ui/Modal.tsx"), "utf-8");
  assert.ok(modalContent.includes('role={role}'), "Modal must specify dialog role");
  assert.ok(modalContent.includes('aria-modal="true"'), "Modal must set aria-modal='true'");
  assert.ok(modalContent.includes('aria-labelledby="modal-title"'), "Modal must set aria-labelledby");
  assert.ok(modalContent.includes('key === "Escape"'), "Modal must handle Escape key for keyboard dismissal");
  assert.ok(modalContent.includes('e.key !== "Tab"'), "Modal must trap Tab navigation inside the dialog");
  assert.ok(modalContent.includes("previouslyFocused?.focus()"), "Modal must restore focus on close");
  assert.ok(modalContent.includes('aria-label="Close dialog"'), "Close button must have accessible label");

  // 2. Emergency Banner Alert ARIA
  const bannerContent = fs.readFileSync(path.join(srcDir, "features/emergency/EmergencyBanner.tsx"), "utf-8");
  assert.ok(bannerContent.includes('role="alert"'), "EmergencyBanner must have role='alert'");
  assert.ok(bannerContent.includes('aria-live="assertive"'), "EmergencyBanner must have aria-live='assertive'");
  assert.ok(bannerContent.includes('aria-atomic="true"'), "EmergencyBanner must have aria-atomic='true'");

  // 3. Kill Switch button state and dialog popup ARIA
  const killBtnContent = fs.readFileSync(path.join(srcDir, "features/emergency/KillSwitchButton.tsx"), "utf-8");
  assert.ok(killBtnContent.includes('aria-pressed='), "KillSwitchButton must indicate pressed state");
  assert.ok(killBtnContent.includes('aria-haspopup="dialog"'), "KillSwitchButton must declare popup dialog");
  assert.ok(killBtnContent.includes('aria-label='), "KillSwitchButton must provide accessible label");

  // 4. Navigation Tablist and Tab ARIA
  const navContent = fs.readFileSync(path.join(srcDir, "components/layout/Navbar.tsx"), "utf-8");
  assert.ok(navContent.includes('role="tablist"'), "Navbar must provide role='tablist'");
  assert.ok(navContent.includes('role="tab"'), "Navbar items must have role='tab'");
  assert.ok(navContent.includes('aria-selected='), "Navbar tabs must track aria-selected");
  assert.ok(navContent.includes('aria-controls='), "Navbar tabs must bind aria-controls");

  // 5. Main Content Tabpanel ARIA
  const appContent = fs.readFileSync(path.join(srcDir, "app/App.tsx"), "utf-8");
  assert.ok(appContent.includes('role="tabpanel"'), "App active area must have role='tabpanel'");
  assert.ok(appContent.includes('aria-labelledby='), "App active area must bind aria-labelledby");

  // 6. Approval Queue Region and List ARIA
  const approvalListContent = fs.readFileSync(path.join(srcDir, "features/approval/ApprovalList.tsx"), "utf-8");
  assert.ok(approvalListContent.includes('role="region"'), "ApprovalList must define landmark region");
  assert.ok(approvalListContent.includes('role="list"'), "ApprovalList must declare role='list'");
  assert.ok(approvalListContent.includes('role="listitem"'), "Approval items must declare role='listitem'");
});

test("Control Center Live API authenticated integration and fallbacks per §14, §21, §66, §67", async () => {
  const { ControlCenterApiService } = await import("../src/services/api.ts");
  const service = new ControlCenterApiService();

  // 1. Initial configuration in demo mode
  assert.equal(service.isDemoMode, true);
  assert.equal(service.tenantId, "");

  // 2. Configure live API credentials and base URL
  service.setDemoMode(false);
  assert.equal(service.isDemoMode, false);
  service.setBaseUrl("http://localhost:8000/");
  assert.equal(service.baseUrl, "http://localhost:8000");
  service.setAuthToken("tok_admin_live_123");
  service.setTenantId("tenant_live_alpha");

  // 3. Header builder verification (§14, §49)
  const headers = service.buildHeaders({ "X-Custom": "val" });
  assert.equal(headers["Content-Type"], "application/json");
  assert.equal(headers["X-Tenant-ID"], "tenant_live_alpha");
  assert.equal(headers["Authorization"], "Bearer tok_admin_live_123");
  assert.equal(headers["X-Custom"], "val");

  // 4. Intercept fetch calls to verify live endpoint routing and header transmission
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    calls.push({ url: String(url), options });
    if (String(url).endsWith("/api/v1/emergency/status")) {
      return {
        ok: true,
        json: async () => ({
          status: "healthy",
          paused: false,
          emergency_paused: false,
          metadata: { scope: "ALL" },
        }),
      };
    }
    if (String(url).endsWith("/api/v1/emergency/pause")) {
      return {
        ok: true,
        json: async () => ({
          emergency_paused: true,
          paused: true,
          status: "PAUSED",
          metadata: {
            paused_at: "2026-11-25T03:00:00Z",
            operator_id: "op_test",
            reason: "live threat containment",
            scope: "TENANT:tenant_live_alpha",
          },
        }),
      };
    }
    if (String(url).endsWith("/api/v1/approvals")) {
      return {
        ok: true,
        json: async () => ({
          approvals: [
            {
              approval_id: "appr_live_99",
              tenant_id: "tenant_live_alpha",
              agent_id: "ag_live_77",
              principal_id: "usr_live_88",
              action_id: "act_live_99",
              action_version: 2,
              status: "PENDING",
              amount_minor: 450000,
              currency: "INR",
              merchant_id: "merch_live_01",
              resource_id: "prod_live_01",
              requested_at: "2026-11-25T02:55:00Z",
            },
          ],
        }),
      };
    }
    if (String(url).includes("/api/v1/approvals/appr_live_99/approve")) {
      return {
        ok: true,
        json: async () => ({ status: "APPROVED", approver_id: "sec_admin_01" }),
      };
    }
    if (String(url).endsWith("/api/v1/metrics")) {
      return {
        ok: true,
        json: async () => ({ status: "healthy", metrics: { http_requests: 42 } }),
      };
    }
    if (String(url).endsWith("/api/v1/actions")) {
      return {
        ok: true,
        json: async () => ({ status: "COMPLETED", decision: "ALLOW", order_id: "ord_live_77" }),
      };
    }
    if (String(url).endsWith("/agent/catalog")) {
      return {
        ok: true,
        json: async () => ({ products: [{ product_id: "prod_01" }] }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  try {
    // Probe emergency status
    const emState = await service.getEmergencyState();
    assert.equal(emState.isPaused, false);
    assert.equal(calls[0].url, "http://localhost:8000/api/v1/emergency/status");
    assert.equal(calls[0].options.headers["Authorization"], "Bearer tok_admin_live_123");
    assert.equal(calls[0].options.headers["X-Tenant-ID"], "tenant_live_alpha");

    // Probe emergency pause
    const pausedState = await service.triggerEmergencyPause("op_test", "live threat containment");
    assert.equal(pausedState.isPaused, true);
    assert.equal(pausedState.pausedAt, "2026-11-25T03:00:00Z");
    assert.equal(pausedState.pausedBy, "op_test");
    assert.equal(pausedState.reason, "live threat containment");
    assert.equal(calls[1].url, "http://localhost:8000/api/v1/emergency/pause");
    assert.equal(calls[1].options.method, "POST");

    // Probe approvals queue: all 11 ApprovalContextView fields populated without crash/NaN
    const approvals = await service.getApprovals();
    assert.equal(approvals.length, 1);
    const liveItem = approvals[0];
    assert.equal(liveItem.id, "appr_live_99");
    assert.equal(liveItem.actionVersion, 2);
    assert.equal(liveItem.who.agentId, "ag_live_77");
    assert.equal(liveItem.who.principalId, "usr_live_88");
    assert.notEqual(liveItem.who.principalId, "usr_buyer_42");
    assert.notEqual(liveItem.who.agentId, "ag_procure_01");
    assert.equal(liveItem.risk.factors, null, "Unreported risk factors must remain unknown");
    assert.ok(
      typeof liveItem.howMuch.formatted === "string" &&
        liveItem.howMuch.formatted.length > 0 &&
        !liveItem.howMuch.formatted.includes("NaN"),
      "howMuch.formatted must be a valid formatted currency string"
    );
    assert.equal(liveItem.policy.singleActionLimitMinor, null);
    assert.equal(liveItem.policy.currentDailySpentMinor, null);
    assert.equal(liveItem.policy.dailyLimitMinor, null);
    assert.equal(liveItem.merchant.merchantId, "merch_live_01");
    assert.equal(liveItem.product.sku, null);
    assert.equal(liveItem.recommendation.rationale, null);
    assert.equal(calls[2].url, "http://localhost:8000/api/v1/approvals");

    // Probe metrics
    const metrics = await service.getMetrics();
    assert.equal(metrics.status, "healthy");
    assert.equal(calls[3].url, "http://localhost:8000/api/v1/metrics");

    // Probe action execution
    const actionResult = await service.executeAction({ action_id: "act_test" });
    assert.equal(actionResult.status, "COMPLETED");

    // Probe catalog
    const catalog = await service.getCatalog();
    assert.equal(catalog.products.length, 1);
  } finally {
    // Restore fetch
    globalThis.fetch = originalFetch;
  }

  // F-47: offline live panels are unavailable; fixture/cache fallbacks conceal failures.
  globalThis.fetch = async () => {
    throw new Error("Network connection refused");
  };

  try {
    await assert.rejects(() => service.getEmergencyState(), /Live emergency status unavailable/);
    await assert.rejects(() => service.getApprovals(), /Live approvals unavailable/);
    await assert.rejects(() => service.getMetrics(), /Live metrics unavailable/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("Live emergency mutations never fabricate success when the API is unreachable", async () => {
  const { ControlCenterApiService } = await import("../src/services/api.ts");
  const service = new ControlCenterApiService();
  const originalFetch = globalThis.fetch;
  service.setDemoMode(false);
  service.setBaseUrl("http://localhost:8000");
  service.setAuthToken("tok_admin_live_123");
  service.setTenantId("tenant_live_alpha");
  globalThis.fetch = async () => {
    throw new Error("Network connection refused");
  };

  try {
    await assert.rejects(
      () => service.triggerEmergencyPause("sec_operator_01", "containment"),
      /Emergency pause could not reach the live API/
    );
    await assert.rejects(() => service.getEmergencyState(), /Live emergency status unavailable/);

    service.setDemoMode(true);
    await service.triggerEmergencyPause("sec_operator_01", "local drill");
    service.setDemoMode(false);
    await assert.rejects(
      () => service.triggerEmergencyResume("sec_operator_01"),
      /Emergency resume could not reach the live API/
    );
    await assert.rejects(() => service.getEmergencyState(), /Live emergency status unavailable/);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("Approval resolution grants then executes on live API and never fabricates success", async () => {
  const { ControlCenterApiService } = await import("../src/services/api.ts");
  const originalFetch = globalThis.fetch;

  const configure = async (svc) => {
    svc.setDemoMode(false);
    svc.setBaseUrl("http://localhost:8000");
    svc.setAuthToken("tok_admin_live_123");
    svc.setTenantId("tenant_live_alpha");
    // F-47: live decisions must use the current server queue, never seeded demo IDs.
    const savedFetch = globalThis.fetch;
    globalThis.fetch = async () => ({ ok: true, json: async () => ({ approvals: [{
      approval_id: "app_mon_991", tenant_id: "tenant_live_alpha", status: "PENDING",
      action_id: "act_mon_4k_991", action_version: 1, amount_minor: 800000, currency: "INR",
      agent_id: "ag_live_77", principal_id: "usr_live_88", merchant_id: "merch_live_01",
      resource_id: "prod_mon_4k", variant_id: "var_mon_27_ips",
    }] }) });
    try { await svc.getApprovals(); } finally { globalThis.fetch = savedFetch; }
    return svc;
  };

  // Case 1: backend grants and executes → exactly one grant and one execute call
  {
    const service = await configure(new ControlCenterApiService());
    const calls = [];
    globalThis.fetch = async (url, options = {}) => {
      calls.push({ url: String(url), options });
      if (String(url).endsWith("/approve")) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            approval_id: "app_mon_991",
            status: "APPROVED",
            approver_id: "sec_admin_01",
          }),
        };
      }
      if (String(url).endsWith("/execute")) {
        return { ok: true, status: 200, json: async () => ({ status: "COMPLETED", order_id: "ord_live_991" }) };
      }
      return { ok: false, status: 404, statusText: "Not Found", json: async () => ({}) };
    };
    try {
      const approved = await service.resolveApproval(
        "app_mon_991",
        "APPROVED",
        "verified necessity"
      );
      assert.equal(approved.status, "APPROVED");
      assert.equal(calls.length, 2, "Must grant then execute exactly once each");
      assert.ok(calls[0].url.endsWith("/api/v1/approvals/app_mon_991/approve"));
      assert.ok(calls[1].url.endsWith("/api/v1/approvals/app_mon_991/execute"));
      assert.equal(calls[0].options.method, "POST");
      assert.equal(calls[1].options.method, "POST");
      const grantBody = JSON.parse(calls[0].options.body);
      assert.equal(
        grantBody.approver_id,
        undefined,
        "The browser must never assert who approved; the server derives it from the credential"
      );
      assert.equal(grantBody.reason, "verified necessity");
      const execBody = JSON.parse(calls[1].options.body);
      assert.equal(execBody.action_id, "act_mon_4k_991");
      assert.equal(execBody.amount_minor, 800000);
      assert.equal(execBody.currency, "INR");
      assert.ok(
        approved.policy.triggeredRule.includes("executed"),
        "Execution outcome must be recorded in the approval note"
      );
      assert.ok(
        approved.policy.triggeredRule.includes("sec_admin_01"),
        "The note must name the server-confirmed approver"
      );
    } finally {
      globalThis.fetch = originalFetch;
    }
  }

  // Case 2: backend rejects the grant → fail closed, no execution attempt, no local fabrication
  {
    const service = await configure(new ControlCenterApiService());
    const calls = [];
    globalThis.fetch = async (url, options = {}) => {
      calls.push({ url: String(url), options });
      return {
        ok: false,
        status: 403,
        statusText: "Forbidden",
        json: async () => ({
          error: { code: "AGENT_CANNOT_APPROVE", message: "Agent cannot approve" },
        }),
      };
    };
    try {
      await assert.rejects(
        () => service.resolveApproval("app_mon_991", "APPROVED"),
        /AGENT_CANNOT_APPROVE/
      );
      assert.equal(calls.length, 1, "Execute must not be attempted after a failed grant");
    } finally {
      globalThis.fetch = originalFetch;
    }
  }

  // Case 3: grant succeeds but execution is refused by the backend → surfaced, not hidden
  {
    const service = await configure(new ControlCenterApiService());
    globalThis.fetch = async (url) => {
      if (String(url).endsWith("/approve")) {
        return { ok: true, status: 200, json: async () => ({ status: "APPROVED" }) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: "FAILED", rejection_reason: "Evidence conflict detected" }),
      };
    };
    try {
      const failed = await service.resolveApproval("app_mon_991", "APPROVED");
      assert.equal(failed.status, "APPROVED");
      assert.ok(failed.policy.triggeredRule.includes("execution FAILED"));
      assert.ok(failed.policy.triggeredRule.includes("Evidence conflict detected"));
    } finally {
      globalThis.fetch = originalFetch;
    }
  }

  // Case 4: execute HTTP failure after grant → explicit rejection with the error code
  {
    const service = await configure(new ControlCenterApiService());
    globalThis.fetch = async (url) => {
      if (String(url).endsWith("/approve")) {
        return { ok: true, status: 200, json: async () => ({ status: "APPROVED" }) };
      }
      return {
        ok: false,
        status: 422,
        statusText: "Unprocessable Entity",
        json: async () => ({
          error: { code: "APPROVAL_BINDING_MISMATCH", message: "amount mismatch" },
        }),
      };
    };
    try {
      await assert.rejects(
        () => service.resolveApproval("app_mon_991", "APPROVED"),
        /execution failed[\s\S]*APPROVAL_BINDING_MISMATCH/
      );
    } finally {
      globalThis.fetch = originalFetch;
    }
  }

  // Case 5: demo mode keeps the deterministic local simulation and never contacts the network
  {
    const service = new ControlCenterApiService();
    let demoCalls = 0;
    globalThis.fetch = async () => {
      demoCalls += 1;
      throw new Error("network must not be called in demo mode");
    };
    try {
      const demoUpdated = await service.resolveApproval(
        "app_mon_991",
        "REJECTED",
        "not needed"
      );
      assert.equal(demoUpdated.status, "REJECTED");
      assert.equal(demoCalls, 0, "Demo mode must not contact the backend");
    } finally {
      globalThis.fetch = originalFetch;
    }
  }
});

test("Live emergency status parses metadata fields and live empty approvals queue stays empty", async () => {
  const { ControlCenterApiService } = await import("../src/services/api.ts");
  const service = new ControlCenterApiService();
  const originalFetch = globalThis.fetch;
  service.setDemoMode(false);
  service.setBaseUrl("http://localhost:8000");
  service.setAuthToken("tok_admin_live_123");
  service.setTenantId("tenant_01");

  globalThis.fetch = async (url) => {
    if (String(url).endsWith("/api/v1/emergency/status")) {
      return {
        ok: true,
        json: async () => ({
          paused: true,
          emergency_paused: true,
          scopes: ["TENANT:tenant_01"],
          metadata: {
            paused_at: "2026-11-25T02:15:00Z",
            operator_id: "usr_admin_01",
            reason: "Anomaly containment",
            scope: "TENANT:tenant_01",
          },
        }),
      };
    }
    if (String(url).endsWith("/api/v1/approvals")) {
      return {
        ok: true,
        json: async () => ({ approvals: [] }),
      };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };

  try {
    const status = await service.getEmergencyState();
    assert.equal(status.isPaused, true);
    assert.equal(status.pausedAt, "2026-11-25T02:15:00Z");
    assert.equal(status.pausedBy, "usr_admin_01");
    assert.equal(status.reason, "Anomaly containment");
    assert.equal(status.scope, "TENANT");

    const approvals = await service.getApprovals();
    assert.deepEqual(
      approvals,
      [],
      "Live 200 empty approvals queue must return [] rather than stale MOCK_APPROVAL_ITEMS"
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("Frontend index.html, vite.config.ts, and built dist enforce strict CSP with locally bundled Tailwind CSS", async () => {
  const fs = await import("node:fs");
  const path = await import("node:path");
  const url = await import("node:url");

  const __dirname = path.dirname(url.fileURLToPath(import.meta.url));
  const webRoot = path.resolve(__dirname, "..");
  const indexPath = path.join(webRoot, "index.html");
  const indexHtml = fs.readFileSync(indexPath, "utf-8");

  // 1. Assert strict Content-Security-Policy meta tag without unsafe-inline or CDN
  assert.ok(
    indexHtml.includes('http-equiv="Content-Security-Policy"'),
    "index.html must define Content-Security-Policy meta tag"
  );
  assert.ok(indexHtml.includes("default-src 'self'"), "CSP must define default-src 'self'");
  assert.ok(indexHtml.includes("script-src 'self'"), "CSP must enforce script-src 'self'");
  assert.ok(indexHtml.includes("style-src 'self'"), "CSP must enforce style-src 'self'");
  assert.ok(indexHtml.includes("object-src 'none'"), "CSP must disallow plugins via object-src 'none'");
  assert.ok(!indexHtml.includes("'unsafe-inline'"), "index.html CSP must not allow 'unsafe-inline'");
  assert.ok(!indexHtml.includes("cdn.tailwindcss.com"), "index.html must not reference Tailwind CDN");

  // 2. Assert zero external http(s) scripts and zero inline <script> blocks in index.html
  const scriptSrcRegex = /<script\b[^>]*\bsrc=["']([^"']+)["'][^>]*>/gi;
  let match;
  while ((match = scriptSrcRegex.exec(indexHtml)) !== null) {
    assert.ok(
      !match[1].startsWith("http://") && !match[1].startsWith("https://"),
      `index.html must not load external script ${match[1]}`
    );
  }
  const inlineScriptRegex = /<script(?![^>]*\bsrc=)[^>]*>[\s\S]*?<\/script>/gi;
  assert.equal(
    inlineScriptRegex.test(indexHtml),
    false,
    "index.html must not contain inline <script> blocks"
  );

  // 3. Verify vite.config.ts has strict CSP and security headers configured
  const viteConfig = fs.readFileSync(path.join(webRoot, "vite.config.ts"), "utf-8");
  assert.ok(viteConfig.includes("X-Content-Type-Options"), "vite.config.ts must configure X-Content-Type-Options");
  assert.ok(viteConfig.includes("X-Frame-Options"), "vite.config.ts must configure X-Frame-Options");
  assert.ok(viteConfig.includes("Content-Security-Policy"), "vite.config.ts must configure Content-Security-Policy");
  assert.ok(!viteConfig.includes("'unsafe-inline'"), "vite.config.ts CSP must not allow 'unsafe-inline'");
  assert.ok(!viteConfig.includes("cdn.tailwindcss.com"), "vite.config.ts CSP must not allow cdn.tailwindcss.com");

  // 4. Verify built dist/index.html and compiled dist/assets/*.css (no raw @tailwind directives)
  const distIndexPath = path.join(webRoot, "dist", "index.html");
  const distAssetsDir = path.join(webRoot, "dist", "assets");
  assert.ok(fs.existsSync(distIndexPath), "apps/web/dist/index.html must exist");
  const distHtml = fs.readFileSync(distIndexPath, "utf-8");
  assert.ok(!distHtml.includes("cdn.tailwindcss.com"), "dist/index.html must not include Tailwind CDN");
  assert.ok(!distHtml.includes("'unsafe-inline'"), "dist/index.html must not allow 'unsafe-inline'");
  assert.equal(inlineScriptRegex.test(distHtml), false, "dist/index.html must have zero inline scripts");

  const cssFiles = fs.readdirSync(distAssetsDir).filter((f) => f.endsWith(".css"));
  assert.ok(cssFiles.length > 0, "apps/web/dist/assets must contain compiled CSS");
  const compiledCss = fs.readFileSync(path.join(distAssetsDir, cssFiles[0]), "utf-8");
  assert.ok(!compiledCss.includes("@tailwind "), "Built CSS must not contain unprocessed @tailwind directives");
  assert.ok(
    compiledCss.includes(".bg-slate-100") && compiledCss.includes("--tw-"),
    "Built CSS must contain compiled Tailwind rules"
  );

  // 5. Verify MerchantArea protocol badges match current specs
  const merchantArea = fs.readFileSync(
    path.join(webRoot, "src/features/dashboard/MerchantArea.tsx"),
    "utf-8"
  );
  for (const expectedBadge of ["ACP 2026-04-17", "AP2 v0.2", "x402 v2", "UAP (experimental)"]) {
    assert.ok(
      merchantArea.includes(expectedBadge),
      `MerchantArea.tsx must display updated protocol badge '${expectedBadge}'`
    );
  }
});


