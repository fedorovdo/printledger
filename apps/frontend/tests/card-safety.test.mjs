import assert from "node:assert/strict";
import { after, before, test } from "node:test";

import { build } from "esbuild";
import { chromium } from "playwright";

// Keep the same React root and route component mounted while changing the route ID.
const entry = `
import { createRoot } from "react-dom/client";
import { I18nProvider } from "./lib/i18n";
import { demoFetch } from "./lib/demo-data";
import { fetchAllPages } from "./lib/api";
import Printer from "./app/printers/[id]/PrinterCardClient";
import Cartridge from "./app/cartridges/[id]/CartridgeCardClient";
import Operations from "./app/operations/page";

const root = createRoot(document.getElementById("root"));
window.navigate = (type, id) => {
  window.routeId = id;
  const Page = { Printer, Cartridge, Operations }[type];
  root.render(<I18nProvider><Page /></I18nProvider>);
};
window.demoFetch = demoFetch;
window.fetchAllPages = fetchAllPages;
`;

let browser;
let bundle;
before(async () => {
  const result = await build({
    stdin: { contents: entry, resolveDir: process.cwd(), loader: "tsx" },
    bundle: true,
    write: false,
    jsx: "automatic",
    define: {
      "process.env.NODE_ENV": '"production"',
      "process.env.NEXT_PUBLIC_DEMO_MODE": '"false"',
      "process.env.NEXT_PUBLIC_API_BASE_URL": '""',
      "process.env.NEXT_PUBLIC_API_URL": '""',
    },
    plugins: [{
      name: "test-router",
      setup(build) {
        build.onResolve({ filter: /^next\/(navigation|link)$/ }, ({ path }) => ({ path, namespace: "router" }));
        build.onLoad({ filter: /.*/, namespace: "router" }, ({ path }) => ({
          contents: path === "next/navigation"
            ? "export const useParams = () => ({ id: String(window.routeId) })"
            : "export default function Link(props) { return <a {...props}/> }",
          loader: "jsx",
          resolveDir: process.cwd(),
        }));
      },
    }],
  });
  bundle = result.outputFiles[0].text;
  browser = await chromium.launch({ channel: process.env.PRINTLEDGER_TEST_BROWSER });
});
after(() => browser?.close());

async function mount(t) {
  const page = await browser.newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(4000);
  const requests = [];
  const writes = [];
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  const state = { fail: false, delay: null, wrongId: false, historySize: 0 };
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path === "/") {
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    }
    requests.push(url);
    const write = request.method() !== "GET";
    if (write) writes.push({ path, data: request.postDataJSON() });
    if (state.delay?.path === path) {
      const delay = state.delay;
      state.delay = null;
      delay.started.resolve();
      await delay.release.promise;
    }
    if (write) return route.fulfill({ json: { id: 900 } });
    const after = Number(url.searchParams.get("after_id") ?? url.searchParams.get("offset"));
    if (path === "/api/locations") {
      if (state.fail && after === 500) return route.fulfill({ status: 503, json: { detail: "Page two failed" } });
      const length = Math.min(500, (state.catalogSize ?? 1001) - after);
      return route.fulfill({ json: Array.from({ length }, (_, i) => ({
        id: after + i + 1, display_name: "Office", is_active: true, organization_id: 1,
      })) });
    }
    if (path === "/api/cartridge-transactions" && state.historySize) {
      if (state.fail && url.searchParams.has("before_id")) {
        return route.fulfill({ status: 503, json: { detail: "Page two failed" } });
      }
      const limit = Number(url.searchParams.get("limit"));
      const end = Number(url.searchParams.get("before_id") ?? state.historySize + 1) - 1;
      const rows = Array.from({ length: Math.min(limit, end) }, (_, index) => ({
        id: end - index, created_at: "2026-04-01T08:00:00.123456Z", cartridge_model_id: 3,
        printer_id: 2, transaction_type: "install", quantity: 1, comment: "Row " + (end - index),
      }));
      return route.fulfill({ json: rows });
    }
    const result = await page.evaluate((path) => window.demoFetch(path), path);
    if (path === "/api/printers/2/installed-cartridges") result[0].id = 777;
    if (state.wrongId && /^\/api\/(printers|cartridge-models)\/\d+$/.test(path)) result.id = 1;
    return route.fulfill({ json: result });
  });
  await page.goto("http://localhost/");
  await page.evaluate(() => {
    window.process = { env: {} };
    localStorage.setItem("printledger-locale", "en");
  });
  await page.addScriptTag({ content: bundle });
  const navigate = (type, id) => page.evaluate(([type, id]) => window.navigate(type, id), [type, id]);
  const heading = (name) => page.getByRole("heading", { name, exact: true }).waitFor();
  const form = (title) => page.locator("form").filter({ has: page.getByRole("heading", { name: title }) });
  return { page, state, requests, writes, navigate, heading, form };
}

function delayRequest(state, path) {
  const started = Promise.withResolvers();
  const release = Promise.withResolvers();
  state.delay = { path, started, release };
  return { started: started.promise, release: release.resolve };
}

const cards = [
  { type: "Printer", path: "/api/printers", id: 2, first: "INV-1001", second: "INV-1002", option: "3" },
  { type: "Cartridge", path: "/api/cartridge-models", id: 3, first: "HP CF259A", second: "Brother TN-2375", option: "2" },
];

for (const { type, path, id, first, second, option } of cards) {
  test(type + " clears previous data, edit state and selections on a page-two 503", async (t) => {
    const { page, navigate, heading, state, writes, form } = await mount(t);
    await navigate(type, 1);
    await heading(first);
    await form("Install cartridge").locator("select").first().selectOption("1");
    await page.getByRole("button", { name: "Edit", exact: true }).click();
    state.fail = true;
    await navigate(type, id);
    await page.getByText("Page two failed", { exact: false }).waitFor();
    assert.doesNotMatch(await page.locator("body").innerText(), new RegExp(first));
    assert.equal(await page.locator("form, [role=dialog], button.danger").count(), 0);
    assert.equal(writes.length, 0);
  });

  test(type + " ignores a delayed read after rapid navigation", async (t) => {
    const { page, state, navigate, heading } = await mount(t);
    const delayed = delayRequest(state, path + "/1");
    await navigate(type, 1);
    await delayed.started;
    assert.equal(await page.locator("form, button.danger").count(), 0);
    assert.equal(await page.locator("button:enabled").count(), 0);
    await navigate(type, id);
    await heading(second);
    delayed.release();
    await page.waitForTimeout(100);
    assert.equal(await page.locator("h1").innerText(), second);
  });

  test(type + " rejects a mismatched entity response", async (t) => {
    const { page, navigate, state, writes } = await mount(t);
    state.wrongId = true;
    await navigate(type, id);
    await page.locator(".message.error").waitFor();
    assert.equal(await page.locator("form").count(), 0);
    assert.equal(writes.length, 0);
  });

  test(type + " sends correct installation IDs and ignores late mutation results", async (t) => {
    const { page, state, navigate, heading, form, writes, requests } = await mount(t);
    await navigate(type, id);
    await heading(second);
    const install = form("Install cartridge");
    await install.locator("select").first().selectOption(option);
    const delayed = delayRequest(state, "/api/cartridge-transactions/install");
    await install.locator("button[type=submit]").click();
    await delayed.started;
    assert.equal(writes[0].data.printer_id, 2);
    assert.equal(writes[0].data.cartridge_model_id, 3);
    await navigate(type, 1);
    await heading(first);
    assert.equal(await install.locator("select").first().inputValue(), "");
    const count = requests.length;
    delayed.release();
    await page.waitForTimeout(100);
    assert.equal(requests.length, count);
    assert.equal(await page.locator(".message.success").count(), 0);
    assert.equal(await page.locator("h1").innerText(), first);
  });

  test(type + " blocks every mutation after a failed same-entity refresh", async (t) => {
    const { page, state, navigate, heading, form, writes } = await mount(t);
    await navigate(type, id);
    await heading(second);
    assert.equal(await page.locator("form").count(), type === "Printer" ? 6 : 5);
    await page.getByRole("button", { name: "Edit", exact: true }).click();
    assert.equal(await page.locator("form").count(), type === "Printer" ? 7 : 6);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    const install = form("Install cartridge");
    await install.locator("select").first().selectOption(option);
    state.fail = true;
    await install.locator("button[type=submit]").click();
    await page.getByText("Page two failed", { exact: false }).waitFor();
    await heading(second);
    assert.equal(await page.locator("form, button.danger").count(), 0);
    assert.equal(await page.getByRole("button", { name: "Edit", exact: true }).isEnabled(), false);
    assert.equal(writes.length, 1);
  });
}

test("removal uses the installed cartridge ID and shows its model", async (t) => {
  const { navigate, heading, form, writes, page } = await mount(t);
  await navigate("Printer", 2);
  await heading("INV-1002");
  const remove = form("Remove cartridge");
  const select = remove.locator("select").first();
  await select.selectOption("777");
  assert.match(await select.innerText(), /Brother TN-2375/);
  await remove.locator("input").fill("Test");
  await remove.locator("button[type=submit]").click();
  await page.locator(".message.success").waitFor();
  assert.equal(writes[0].data.installed_cartridge_id, 777);
});

test("catalog traversal uses the last ID, including on an exact page boundary", async (t) => {
  const { page, requests, state } = await mount(t);
  const ids = await page.evaluate(async () => {
    const rows = await window.fetchAllPages("/api/locations?active=true");
    return rows.map((row) => row.id);
  });
  assert.deepEqual(ids, Array.from({ length: 1001 }, (_, index) => index + 1));
  assert.deepEqual(requests.map((url) => url.searchParams.get("after_id")), [null, "500", "1000"]);
  assert.ok(requests.every((url) => !url.searchParams.has("offset") && url.searchParams.has("active")));
  state.catalogSize = 1000;
  requests.length = 0;
  const size = await page.evaluate(async () => (await window.fetchAllPages("/api/locations")).length);
  assert.equal(size, 1000);
  assert.deepEqual(requests.map((url) => url.searchParams.get("after_id")), [null, "500", "1000"]);
});

test("history refresh is bounded, older pages use a precise cursor and full refresh is explicit", async (t) => {
  const { page, state, requests, navigate } = await mount(t);
  state.historySize = 10001;
  await page.clock.install();
  await navigate("Operations");
  const historyRequests = () => requests.filter((url) => url.pathname === "/api/cartridge-transactions");
  const rows = page.locator("tbody tr");
  const refresh = page.getByRole("button", { name: "Refresh full history" });
  const older = page.getByRole("button", { name: "Load older operations" });
  await older.waitFor();
  assert.equal(await rows.count(), 500);
  assert.equal(historyRequests().length, 1);
  await page.clock.fastForward(30000);
  await page.waitForFunction(() => !document.querySelector(".refresh-button:disabled"));
  assert.equal(historyRequests().length, 2);
  assert.equal(requests.length, 4);

  await older.click();
  await rows.nth(999).waitFor();
  assert.equal(historyRequests().length, 3);
  const cursor = historyRequests().at(-1).searchParams;
  assert.equal(cursor.get("before_id"), "9502");
  assert.equal(cursor.get("before_created_at"), "2026-04-01T08:00:00.123456Z");
  await page.clock.fastForward(30000);
  assert.equal(historyRequests().length, 3);

  state.fail = true;
  await refresh.click();
  await page.getByText("Page two failed", { exact: false }).waitFor();
  assert.equal(await rows.count(), 1000);
  state.fail = false;
  const previous = historyRequests().length;
  await refresh.click();
  await rows.nth(10000).waitFor({ timeout: 15000 });
  assert.equal(await rows.count(), 10001);
  assert.equal(historyRequests().length - previous, 21);
  assert.equal(await older.count(), 0);
});
