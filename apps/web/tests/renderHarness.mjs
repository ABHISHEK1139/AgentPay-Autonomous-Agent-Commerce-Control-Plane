import { readFileSync, existsSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, extname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
const require = createRequire(process.env.AGENTPAY_WEB_TEST_DEPENDENCIES || import.meta.url);
const React = require("react");
const ts = require("typescript");
const srcRoot = fileURLToPath(new URL("../src/", import.meta.url));

// Compile TSX in memory with the package's existing TypeScript dependency.
// No source/build artifacts are written and no additional test runtime is installed.
export function loadWebModule(relativePath, overrides = {}) {
  const cache = new Map();
  const load = (filename) => {
    if (cache.has(filename)) return cache.get(filename).exports;
    const module = { exports: {} };
    cache.set(filename, module);
    const source = ts.transpileModule(readFileSync(filename, "utf8"), {
      compilerOptions: {
        target: ts.ScriptTarget.ES2022,
        module: ts.ModuleKind.CommonJS,
        jsx: ts.JsxEmit.React,
        esModuleInterop: true,
      },
      fileName: filename,
    }).outputText;
    const localRequire = (specifier) => {
      if (Object.hasOwn(overrides, specifier)) return overrides[specifier];
      if (!specifier.startsWith(".")) return require(specifier);
      const candidate = resolve(dirname(filename), specifier);
      const path = extname(candidate)
        ? candidate
        : [".ts", ".tsx", ".js"].map((suffix) => candidate + suffix).find(existsSync);
      if (!path) throw new Error(`Cannot resolve ${specifier} from ${filename}`);
      return load(path);
    };
    new Function("require", "module", "exports", source)(localRequire, module, module.exports);
    return module.exports;
  };
  return load(resolve(srcRoot, relativePath));
}

// Exercise the actual App event handlers and effect boundaries without a browser.
// Child components stay opaque; separate SSR tests render the money/approval views.
export function appHarness(apiService) {
  const slots = [];
  let cursor = 0;
  let effects = [];
  const hooks = {
    ...React,
    useState(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = typeof initial === "function" ? initial() : initial;
      return [slots[index], (next) => {
        slots[index] = typeof next === "function" ? next(slots[index]) : next;
      }];
    },
    useRef(initial) {
      const index = cursor++;
      if (!(index in slots)) slots[index] = { current: initial };
      return slots[index];
    },
    useEffect(callback, deps) {
      const index = cursor++;
      const previous = slots[index];
      if (!previous || !deps || deps.some((value, i) => !Object.is(value, previous.deps?.[i]))) {
        effects.push(() => {
          previous?.cleanup?.();
          slots[index] = { deps, cleanup: callback() };
        });
      }
    },
  };
  const children = [
    "Navbar", "ApprovalList", "ApprovalModal", "BuyerArea", "MerchantArea", "OrgArea",
    "SecurityArea", "EmergencyBanner", "PipelineVisualizer", "ScenarioRunner",
  ];
  const overrides = { react: hooks, "../services/api": { apiService } };
  for (const name of children) {
    const folder = name === "Navbar" ? "components/layout"
      : ["BuyerArea", "MerchantArea", "OrgArea", "SecurityArea"].includes(name) ? "features/dashboard"
      : name.startsWith("Approval") ? "features/approval"
      : name === "EmergencyBanner" ? "features/emergency"
      : name === "PipelineVisualizer" ? "features/pipeline" : "features/scenarios";
    const component = () => null;
    Object.defineProperty(component, "name", { value: name });
    overrides[`../${folder}/${name}`] = { [name]: component };
  }
  const { App } = loadWebModule("app/App.tsx", overrides);
  let tree;
  return {
    render() { cursor = 0; tree = App({}); return tree; },
    flushEffects() { const pending = effects; effects = []; pending.forEach((fn) => fn()); },
    nodes(predicate) {
      const found = [];
      const visit = (node) => {
        if (Array.isArray(node)) return node.forEach(visit);
        if (!node || typeof node !== "object") return;
        if (predicate(node)) found.push(node);
        visit(node.props?.children);
      };
      visit(tree);
      return found;
    },
    child(name) { return this.nodes((node) => node.type?.name === name)[0]; },
    text() {
      const values = [];
      const visit = (node) => {
        if (Array.isArray(node)) return node.forEach(visit);
        if (typeof node === "string" || typeof node === "number") values.push(String(node));
        else if (node && typeof node === "object") visit(node.props?.children);
      };
      visit(tree);
      return values.join(" ");
    },
  };
}
