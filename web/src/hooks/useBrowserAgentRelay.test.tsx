import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import type * as NativeBridge from "@/lib/nativeBridge";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// supportsBrowser gates the whole relay; force it true so the hook registers.
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridge>()),
  isElectronShell: () => true,
  supportsBrowser: () => true,
}));

import type * as Identity from "@/lib/identity";
// The relay POSTs claim + result through authenticatedFetch; mock it so we can
// script the claim response and inspect the result POST body.
const authenticatedFetch = vi.fn();
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof Identity>()),
  authenticatedFetch: (...args: unknown[]) => authenticatedFetch(...args),
  subscribeIdentity: () => () => {},
}));
const getSessionSlim = vi.fn();
vi.mock("@/lib/sessionsApi", () => ({
  getSessionSlim: (...args: unknown[]) => getSessionSlim(...args),
}));
import { setSessionHost, setSessionParent } from "@/lib/sessionHost";
import { readArcaHostId, writeArcaHostId } from "@/lib/arcaHost";

import { emitBrowserActionRequest, onBrowserActionSettled } from "@/lib/browserActionBus";
import { useBrowserActivity } from "@/lib/browserActivity";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { browserViewId, useBrowserTabs } from "./useBrowserTabs";
import type { BrowserActionRequestEvent } from "@/lib/events";
import { useBrowserAgentRelay } from "./useBrowserAgentRelay";
import { buildBrowserActionScriptForExecution } from "../../electron/src/browserActionScript.mjs";
import { fetchSessionHostId } from "@/lib/fetchSessionHostId";
import legacyActions from "../../electron/test/fixtures/browserActions-v0.18.json";

const CONV = "conv_relay";
const renderRelay = (visibleId: string | null | undefined = CONV, client = new QueryClient()) => {
  return renderHook(({ id }) => useBrowserAgentRelay(id), {
    initialProps: { id: visibleId },
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
};

/** Build a `browser.action_request` event for the bus. */
function actionEvent(
  action: string,
  args: Record<string, unknown> = {},
  actionId = "baction_1",
): BrowserActionRequestEvent {
  return { type: "browser_action_request", actionId, action, args };
}

/** A Response-like stub for authenticatedFetch. */
function jsonResponse(body: unknown, ok = true): Response {
  return {
    ok,
    json: () => Promise.resolve(body),
  } as unknown as Response;
}

/** Install a `window.omnigentDesktop` bridge; returns the mock so tests assert
 *  on the exact calls / scripted JS. */
function installBridge(overrides: Record<string, unknown> = {}) {
  const bridge = {
    browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: true, created: true }),
    browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: false }),
    browserScreenshot: vi
      .fn()
      .mockResolvedValue({ ok: true, dataUrl: "data:image/png;base64,AAA" }),
    browserExecute: vi.fn().mockResolvedValue({ ok: true, result: "ok" }),
    browserClose: vi.fn().mockResolvedValue({ ok: true }),
    browserPerformAction: undefined,
    ...overrides,
  };
  (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = bridge;
  return bridge;
}

function executedJs(bridge: ReturnType<typeof installBridge>): string {
  return String(bridge.browserExecute.mock.lastCall?.[1] ?? "");
}

/** Mount the relay and dispatch one action through the bus, then wait for the
 *  full claim → dispatch → result chain to settle. When the claim is expected
 *  to win, wait for the result POST; otherwise (drop paths) just wait for the
 *  single claim fetch to have fired. */
async function runAction(
  evt: BrowserActionRequestEvent,
  opts: { client?: QueryClient; expectResult?: boolean; source?: string } = {},
): Promise<void> {
  const { client = new QueryClient(), expectResult = true, source = CONV } = opts;
  renderRelay(CONV, client);
  emitBrowserActionRequest(evt, source);
  if (expectResult) {
    await vi.waitFor(() => {
      expect(
        authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
      ).toBe(true);
    });
  } else {
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalled());
    // Give the (dropped) handler a couple of turns to prove it does nothing more.
    await Promise.resolve();
    await Promise.resolve();
  }
}

/** The claim_token the winning-claim response carries in most tests. */
const WON = jsonResponse({ claimed: true, claim_token: "tok_1" });

/** Read the result body POSTed back for the last action_result call. */
function postedResult(): Record<string, unknown> {
  const call = [...authenticatedFetch.mock.calls]
    .reverse()
    .find((c) => String(c[0]).includes("/browser/action_result/"));
  if (!call) throw new Error("no action_result POST recorded");
  return JSON.parse((call[1] as { body: string }).body) as Record<string, unknown>;
}

const resultCount = () =>
  authenticatedFetch.mock.calls.filter((c) => String(c[0]).includes("/browser/action_result/"))
    .length;

async function sendClaimed(action: string, args: Record<string, unknown>, count: number) {
  act(() => emitBrowserActionRequest(actionEvent(action, args, `action-${count}`), CONV));
  await vi.waitFor(() => expect(resultCount()).toBe(count));
  return postedResult().result as Record<string, unknown>;
}

beforeEach(() => {
  writeArcaHostId(null);
  authenticatedFetch.mockReset();
  getSessionSlim.mockReset().mockImplementation(async (id: string) => ({
    id,
    hostId: null,
    parentSessionId: null,
  }));
  for (const id of [CONV, "conv_visible_B", "conv_background_A", "parent", "middle", "root"]) {
    setSessionHost(id, null);
    setSessionParent(id, null);
  }
});

afterEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = undefined;
});

describe("useBrowserAgentRelay — claim-first protocol", () => {
  it("marks the target active while a claimed action waits for the native page", async () => {
    let finish!: (result: { ok: boolean; result: string }) => void;
    installBridge({
      browserExecute: vi.fn(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      ),
    });
    authenticatedFetch.mockResolvedValue(WON);
    const activity = renderHook(() => useBrowserActivity("activity-session"));
    renderRelay();
    act(() =>
      emitBrowserActionRequest(actionEvent("click", { selector: "a" }), "activity-session"),
    );
    await vi.waitFor(() => expect(activity.result.current).toBe(true));
    await act(async () => {
      finish({ ok: false, result: "failed" });
    });
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(activity.result.current).toBe(true);
  });
  it("navigates the user-selected tab after winning the claim", async () => {
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["tab-one"],
      selectedBrowserId: "tab-one",
    });
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));

    await runAction(actionEvent("navigate", { url: "https://example.com/next" }));

    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      browserViewId(CONV, "tab-one"),
      "https://example.com/next",
      undefined,
      { force: true, agent: true },
    );
  });

  it("drops the action when the claim is lost (no dispatch, no result POST)", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(jsonResponse({ claimed: false }));

    await runAction(actionEvent("navigate", { url: "https://example.com" }), {
      expectResult: false,
    });

    // Only the claim fetch fired; no dispatch, no result POST.
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(
      authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
    ).toBe(false);
  });

  it("drops the action when the claim call is not ok", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(jsonResponse({}, false));

    await runAction(actionEvent("screenshot"), { expectResult: false });

    expect(bridge.browserScreenshot).not.toHaveBeenCalled();
  });

  it("drops the action when the claim fetch throws", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockRejectedValueOnce(new Error("network"));

    await runAction(actionEvent("screenshot"), { expectResult: false });

    expect(bridge.browserScreenshot).not.toHaveBeenCalled();
  });

  it("on a won claim, dispatches and POSTs the result with the claim token", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));

    await runAction(actionEvent("navigate", { url: "https://example.com" }));

    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "https://example.com",
      undefined,
      {
        force: true,
        agent: true,
      },
    );
    const body = postedResult();
    expect(body.claim_token).toBe("tok_1");
    expect((body.result as { ok: boolean }).ok).toBe(true);
  });

  it("tells this window how an action it ran ended, with the result it posts", async () => {
    installBridge();
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));
    const settled = vi.fn();
    const stop = onBrowserActionSettled(settled);
    const event = actionEvent("navigate", { url: "https://example.com" });

    await runAction(event);
    stop();

    expect(settled).toHaveBeenCalledOnce();
    expect(settled).toHaveBeenCalledWith(event, CONV, postedResult().result);
  });

  it("keeps the consent continuation token when a newer navigation finishes during host refresh", async () => {
    let resolveFresh!: (session: unknown) => void;
    const fresh = new Promise((resolve) => {
      resolveFresh = resolve;
    });
    const session = { id: CONV, hostId: "host-a", parentSessionId: null };
    getSessionSlim.mockResolvedValueOnce(session).mockReturnValue(fresh);
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValue(jsonResponse({}));
    let first = true;
    let currentToken = "consent-a";
    let loaded = "";
    const bridge = installBridge({
      browserOpenOrNavigate: vi.fn(
        async (
          _viewId: string,
          url: string,
          _bounds?: unknown,
          opts?: NativeBridge.BrowserHostOptions,
        ) => {
          if (first) {
            first = false;
            return { ok: false, retryWithFreshHost: true, navigationRetryToken: currentToken };
          }
          if (opts?.navigationRetryToken && opts.navigationRetryToken !== currentToken) {
            return { ok: false, error: "navigation superseded or closed" };
          }
          currentToken = "newer";
          loaded = url;
          return { ok: true };
        },
      ),
    });
    const pending = runAction(actionEvent("navigate", { url: "http://localhost:5173" }));
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledTimes(2));
    await bridge.browserOpenOrNavigate(CONV, "https://example.com/newer", undefined, {});
    resolveFresh(session);
    await pending;
    expect(bridge.browserOpenOrNavigate).toHaveBeenLastCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      expect.objectContaining({ navigationRetryToken: "consent-a" }),
    );
    expect(postedResult().result).toEqual({ ok: false, error: "navigation superseded or closed" });
    expect(loaded).toBe("https://example.com/newer");
  });

  it("tells this window when an action it ran failed, with the error it posts", async () => {
    installBridge({
      browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: false, error: "blocked host" }),
    });
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));
    const settled = vi.fn();
    const stop = onBrowserActionSettled(settled);
    const event = actionEvent("navigate", { url: "https://example.com" });

    await runAction(event);
    stop();

    const posted = postedResult().result as { ok: boolean; error?: string };
    expect(posted).toMatchObject({ ok: false });
    expect(settled).toHaveBeenCalledOnce();
    expect(settled).toHaveBeenCalledWith(event, CONV, posted);
  });

  it("says nothing of an action another window claimed", async () => {
    installBridge();
    authenticatedFetch.mockResolvedValueOnce(jsonResponse({ claimed: false }));
    const settled = vi.fn();
    const stop = onBrowserActionSettled(settled);

    await runAction(actionEvent("screenshot"), { expectResult: false });
    stop();

    expect(settled).not.toHaveBeenCalled();
  });

  it("routes claim, dispatch, and result to the delivering conversation, not the mounted one", async () => {
    // A background conversation (A) issues a browser action while a different
    // conversation (B) is on screen and owns the relay. Every hop must target A:
    // claiming at B is rejected as an owner mismatch, so nothing executes and
    // A's browser tool times out. This is what background streams made reachable.
    const VISIBLE = "conv_visible_B";
    const BACKGROUND = "conv_background_A";
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));

    renderRelay(VISIBLE);
    emitBrowserActionRequest(actionEvent("navigate", { url: "https://a" }), BACKGROUND);

    await vi.waitFor(() => {
      expect(
        authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
      ).toBe(true);
    });

    const claimUrl = String(
      authenticatedFetch.mock.calls.find((c) =>
        String(c[0]).includes("/browser/action_claim/"),
      )![0],
    );
    expect(claimUrl).toContain(`/v1/sessions/${BACKGROUND}/browser/action_claim/`);
    expect(claimUrl).not.toContain(VISIBLE);

    // Dispatch targeted A's WebContentsView, and the result posted to A.
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(BACKGROUND, "https://a", undefined, {
      force: true,
      agent: true,
    });
    const resultUrl = String(
      authenticatedFetch.mock.calls.find((c) =>
        String(c[0]).includes("/browser/action_result/"),
      )![0],
    );
    expect(resultUrl).toContain(`/v1/sessions/${BACKGROUND}/browser/action_result/`);
  });

  it("completes the source session's screenshot when the visible session changes mid-claim", async () => {
    const bridge = installBridge();
    let resolveClaim!: (response: Response) => void;
    authenticatedFetch
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveClaim = resolve;
          }),
      )
      .mockResolvedValue(jsonResponse({}));
    const hook = renderRelay(CONV);
    emitBrowserActionRequest(actionEvent("screenshot"), "conv_background_A");
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    hook.rerender({ id: "conv_visible_B" });
    resolveClaim(WON);
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: true,
        data_url: "data:image/png;base64,AAA",
        data: { tab_id: "agent-browser" },
      }),
    );
    expect(bridge.browserScreenshot).toHaveBeenCalledWith("conv_background_A");
    expect(authenticatedFetch.mock.calls[0][0]).toContain(
      "/v1/sessions/conv_background_A/browser/action_claim/",
    );
    expect(authenticatedFetch.mock.calls[1][0]).toContain(
      "/v1/sessions/conv_background_A/browser/action_result/",
    );
  });

  it("cancels a pending claimed action when leaving all conversations", async () => {
    const bridge = installBridge();
    let resolveClaim!: (response: Response) => void;
    authenticatedFetch
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveClaim = resolve;
          }),
      )
      .mockResolvedValue(jsonResponse({}));
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), "conv_background_A");
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    hook.rerender({ id: null });
    resolveClaim(WON);
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(bridge.browserScreenshot).not.toHaveBeenCalled();
    emitBrowserActionRequest(actionEvent("screenshot", {}, "later"), "conv_background_A");
    expect(authenticatedFetch).toHaveBeenCalledTimes(2);
  });
});

describe("useBrowserAgentRelay — session tabs", () => {
  const renderWithTabs = () => {
    const client = new QueryClient();
    return renderHook(
      () => {
        const tabs = useBrowserTabs(CONV);
        useBrowserAgentRelay(CONV);
        return tabs;
      },
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    );
  };

  it("follows the user's selected tab through snapshot, click, type, and screenshot", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn(async (id: string) => ({
        exists: true,
        title: id.endsWith("tab-first") ? "First page" : "Second page",
        url: id.endsWith("tab-first") ? "https://example.com/first" : "https://example.com/second",
      })),
      browserExecute: vi.fn(async (_id: string, js: string) => ({
        ok: true,
        result: js.includes("__omni_snapshot_id__ =")
          ? JSON.stringify({
              snapshot_id: "snapshot-second",
              tree: "- button [ref=1]",
              title: "Second page",
              url: "https://example.com/second",
            })
          : "ok",
      })),
    });
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["tab-first", "tab-second"],
      selectedBrowserId: "tab-second",
    });
    const hook = renderWithTabs();
    expect(hook.result.current.selected).toBe("tab-second");

    const snapshot = await sendClaimed("snapshot", {}, 1);
    expect(bridge.browserExecute).toHaveBeenCalledWith(
      browserViewId(CONV, "tab-second"),
      expect.any(String),
    );
    expect(snapshot.data).toMatchObject({
      tab_id: "tab-second",
      snapshot_id: "snapshot-second",
      tabs: [
        {
          tab_id: "tab-first",
          title: "",
          url: "",
          selected: false,
        },
        {
          tab_id: "tab-second",
          title: "Second page",
          url: "https://example.com/second",
          selected: true,
        },
      ],
    });
    expect(await sendClaimed("click", { selector: "button.save" }, 2)).toMatchObject({ ok: true });
    expect(bridge.browserExecute).toHaveBeenLastCalledWith(
      browserViewId(CONV, "tab-second"),
      expect.any(String),
    );
    expect(await sendClaimed("type", { selector: "input.name", text: "Mira" }, 3)).toMatchObject({
      ok: true,
    });
    expect(bridge.browserExecute).toHaveBeenLastCalledWith(
      browserViewId(CONV, "tab-second"),
      expect.any(String),
    );
    expect(await sendClaimed("screenshot", {}, 4)).toMatchObject({
      ok: true,
      data: { tab_id: "tab-second" },
    });
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(browserViewId(CONV, "tab-second"));
    expect(hook.result.current.selected).toBe("tab-second");
  });

  it("targets a nonselected own tab and rejects foreign, closed, and raw view IDs", async () => {
    const bridge = installBridge({ browserClose: vi.fn().mockResolvedValue({ ok: true }) });
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["tab-one", "tab-two"],
      selectedBrowserId: "tab-two",
    });
    const hook = renderWithTabs();

    await sendClaimed("click", { tab_id: "tab-one", selector: "button.save" }, 1);
    expect(bridge.browserExecute).toHaveBeenCalledWith(
      browserViewId(CONV, "tab-one"),
      expect.any(String),
    );
    expect(hook.result.current.selected).toBe("tab-two");
    await act(async () => {
      await hook.result.current.close("tab-one");
    });
    writeSessionWorkspaceState("other-session", {
      openBrowsers: ["foreign-tab"],
      selectedBrowserId: "foreign-tab",
    });

    for (const tabId of ["tab-one", "foreign-tab"]) {
      // oxlint-disable-next-line no-await-in-loop -- Each action result has its own assertion.
      const outcome = await sendClaimed(
        "navigate",
        { tab_id: tabId, url: "https://example.com" },
        resultCount() + 1,
      );
      expect(outcome.error).toMatch(/tab_id is not an open tab in this session/);
    }
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(hook.result.current.tabs).toEqual(["tab-two"]);
    expect(hook.result.current.selected).toBe("tab-two");
  });

  it.each([false, "throws", "missing"])(
    "does not claim a named tab absent from this window (%s)",
    async (probe) => {
      writeSessionWorkspaceState(CONV, { openBrowsers: ["tab-one"] });
      const bridge = installBridge({
        browserHasView:
          probe === "missing"
            ? undefined
            : probe === "throws"
              ? vi.fn().mockRejectedValue(new Error("closed"))
              : vi.fn().mockResolvedValue({ exists: false }),
      });
      renderRelay();
      await act(async () => {
        emitBrowserActionRequest(actionEvent("click", { tab_id: "tab-one", selector: "a" }), CONV);
      });
      expect(authenticatedFetch).not.toHaveBeenCalled();
      expect(bridge.browserExecute).not.toHaveBeenCalled();
    },
  );

  it("surfaces an explicitly targeted screenshot tab", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["tab-one", "tab-two"],
      selectedBrowserId: "tab-two",
    });
    const hook = renderWithTabs();
    const result = await sendClaimed("screenshot", { tab_id: "tab-one" }, 1);
    expect(result).toMatchObject({ ok: true, data: { tab_id: "tab-one" } });
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(browserViewId(CONV, "tab-one"));
    expect(hook.result.current.selected).toBe("tab-one");
  });

  it("persists a background session's claimed target without its tab hook mounted", async () => {
    const background = "conv_background_A";
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(background, {
      openBrowsers: ["tab-one", "tab-two"],
      selectedBrowserId: "tab-two",
    });
    renderRelay(CONV);
    act(() =>
      emitBrowserActionRequest(
        actionEvent("navigate", { tab_id: "tab-one", url: "https://example.com/a" }),
        background,
      ),
    );
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      browserViewId(background, "tab-one"),
      "https://example.com/a",
      undefined,
      { force: true, agent: true },
    );
    expect(readSessionWorkspaceState(background).selectedBrowserId).toBe("tab-one");
  });

  it("rejects missing snapshot identity and a ref from another tab", async () => {
    const bridge = installBridge({
      browserExecute: vi.fn(async (viewId: string, js: string) => {
        (window as unknown as { __omni_snapshot_id__?: string }).__omni_snapshot_id__ =
          viewId === browserViewId(CONV, "tab-one") ? "snap-one" : "snap-two";
        try {
          const value: unknown = window.eval(js);
          return { ok: true, result: typeof value === "string" ? value : JSON.stringify(value) };
        } catch (error) {
          return { ok: false, error: (error as Error).message };
        }
      }),
    });
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["tab-one", "tab-two"],
      selectedBrowserId: "tab-two",
    });
    renderWithTabs();

    const missing = await sendClaimed("click", { tab_id: "tab-one", ref: 1 }, 1);
    expect(missing.error).toMatch(/snapshot_id is required with ref/);
    expect(bridge.browserExecute).not.toHaveBeenCalled();

    const wrong = await sendClaimed(
      "click",
      {
        tab_id: "tab-two",
        ref: 1,
        snapshot_id: "snap-one",
      },
      2,
    );
    expect(wrong.error).toMatch(/snapshot snap-one was superseded by snap-two/);
    expect(bridge.browserExecute).toHaveBeenCalledWith(
      browserViewId(CONV, "tab-two"),
      expect.any(String),
    );
  });

  it("keeps lookup errors clear when Electron hides thrown page exceptions", async () => {
    const generic =
      "Script failed to execute, this normally means an error was thrown. Check the renderer console for the error.";
    let refs: Map<number, { deref: () => Element | undefined }> | undefined;
    const bridge = installBridge({
      browserExecute: vi.fn(async (_viewId: string, js: string) => {
        (window as unknown as { __omni_snapshot_id__?: string }).__omni_snapshot_id__ = "snap-b";
        (window as unknown as { __omni_refs__?: typeof refs }).__omni_refs__ = refs;
        try {
          const value: unknown = window.eval(js);
          return { ok: true, result: typeof value === "string" ? value : JSON.stringify(value) };
        } catch {
          return { ok: false, error: generic };
        }
      }),
    });
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["tab-a", "tab-b"],
      selectedBrowserId: "tab-b",
    });
    renderWithTabs();

    const stale = await sendClaimed("click", { ref: 1, snapshot_id: "snap-a" }, 1);
    expect(stale.error).toBe(
      "snapshot snap-a was superseded by snap-b — call browser_snapshot again",
    );
    expect(bridge.browserExecute).toHaveBeenCalledWith(
      browserViewId(CONV, "tab-b"),
      expect.any(String),
    );

    const noSnapshot = await sendClaimed("click", { ref: 1, snapshot_id: "snap-b" }, 2);
    expect(noSnapshot.error).toBe("no snapshot in this page — call browser_snapshot first");
    refs = new Map();
    const absentRef = await sendClaimed("click", { ref: 1, snapshot_id: "snap-b" }, 3);
    expect(absentRef.error).toBe("ref 1 not in snapshot — call browser_snapshot again");
    refs.set(1, { deref: () => undefined });
    const collected = await sendClaimed("type", { ref: 1, snapshot_id: "snap-b", text: "hi" }, 4);
    expect(collected.error).toBe("ref 1 was garbage-collected — call browser_snapshot again");
    const missing = await sendClaimed("type", { selector: "#absent", text: "hello" }, 5);
    expect(missing.error).toBe("selector not found: #absent");

    const button = document.createElement("button");
    button.id = "present";
    button.scrollIntoView = vi.fn();
    const onClick = vi.fn();
    button.addEventListener("click", onClick);
    document.body.append(button);
    const success = await sendClaimed("click", { selector: "#present" }, 6);
    expect(success).toEqual({ ok: true });
    expect(onClick).toHaveBeenCalledTimes(1);
    button.remove();
  });

  it("opens the reserved tab for the first navigation and reports a missing browser view", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn().mockResolvedValue({ exists: false }),
      browserScreenshot: vi.fn().mockResolvedValue({ ok: false, error: "No browser view" }),
    });
    authenticatedFetch.mockResolvedValue(WON);
    const hook = renderWithTabs();
    const missing = await sendClaimed("screenshot", {}, 1);
    expect(missing).toEqual({ ok: false, error: "No browser view" });
    expect(hook.result.current.tabs).toEqual([]);
    const opened = await sendClaimed("navigate", { url: "https://example.com/start" }, 2);
    expect(opened).toMatchObject({ ok: true, data: { tab_id: "agent-browser" } });
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "https://example.com/start",
      undefined,
      { force: true, agent: true },
    );
    expect(hook.result.current.tabs).toEqual(["agent-browser"]);
    expect(hook.result.current.selected).toBe("agent-browser");
  });

  it("restores a legacy reserved view when capturing it", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn().mockResolvedValue({ exists: true, url: "https://example.com" }),
    });
    authenticatedFetch.mockResolvedValue(WON);
    const hook = renderWithTabs();
    const outcome = await sendClaimed("screenshot", {}, 1);
    expect(outcome).toMatchObject({ ok: true, data: { tab_id: "agent-browser" } });
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV);
    expect(hook.result.current.tabs).toEqual(["agent-browser"]);
  });

  it("reuses the selected tab, creates a new one on request, and keeps the resolved target after selection changes", async () => {
    let resolveHost!: (session: unknown) => void;
    getSessionSlim.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveHost = resolve;
        }),
    );
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["tab-one", "tab-two"],
      selectedBrowserId: "tab-one",
    });
    const hook = renderWithTabs();
    act(() =>
      emitBrowserActionRequest(
        actionEvent("navigate", { url: "https://example.com/a" }, "nav-one"),
        CONV,
      ),
    );
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    act(() => hook.result.current.select("tab-two"));
    resolveHost({ id: CONV, hostId: null, parentSessionId: null });
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(hook.result.current.selected).toBe("tab-one");
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      browserViewId(CONV, "tab-one"),
      "https://example.com/a",
      undefined,
      { force: true, agent: true },
    );

    const next = await sendClaimed("navigate", { url: "https://example.com/b", new_tab: true }, 2);
    const newId = (next.data as { tab_id: string }).tab_id;
    expect(newId).not.toBe("tab-one");
    expect(newId).not.toBe("tab-two");
    expect(hook.result.current.selected).toBe(newId);
    expect(bridge.browserOpenOrNavigate).toHaveBeenLastCalledWith(
      browserViewId(CONV, newId),
      "https://example.com/b",
      undefined,
      { force: true, agent: true },
    );
    const invalid = await sendClaimed(
      "navigate",
      {
        tab_id: "tab-one",
        new_tab: true,
        url: "https://example.com/c",
      },
      3,
    );
    expect(invalid.error).toMatch(/cannot be used together/);
    expect(hook.result.current.tabs).toHaveLength(3);
  });

  it("does not change tabs or surface a losing claim", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValue(jsonResponse({ claimed: false }));
    writeSessionWorkspaceState(CONV, { openBrowsers: ["tab-one"], selectedBrowserId: "tab-one" });
    const hook = renderWithTabs();
    act(() =>
      emitBrowserActionRequest(
        actionEvent("navigate", {
          url: "https://example.com",
          new_tab: true,
        }),
        CONV,
      ),
    );
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    await Promise.resolve();
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(hook.result.current.tabs).toEqual(["tab-one"]);
    expect(hook.result.current.selected).toBe("tab-one");
  });

  it("does not create a new tab when its claim resolves after relay unmount", async () => {
    let resolveClaim!: (response: Response) => void;
    authenticatedFetch
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveClaim = resolve;
          }),
      )
      .mockResolvedValue(jsonResponse({}));
    installBridge();
    const hook = renderRelay();
    emitBrowserActionRequest(
      actionEvent("navigate", {
        url: "https://example.com",
        new_tab: true,
      }),
      CONV,
    );
    await vi.waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    hook.unmount();
    resolveClaim(WON);
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(readSessionWorkspaceState(CONV).openBrowsers ?? []).toEqual([]);
    expect(readSessionWorkspaceState(CONV).selectedBrowserId).toBeUndefined();
  });

  it("does not create a tab after host lookup outlives the relay", async () => {
    let resolveHost!: (session: unknown) => void;
    getSessionSlim.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveHost = resolve;
        }),
    );
    authenticatedFetch.mockResolvedValue(WON);
    installBridge();
    const hook = renderRelay();
    emitBrowserActionRequest(
      actionEvent("navigate", {
        url: "https://example.com",
        new_tab: true,
      }),
      CONV,
    );
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    hook.unmount();
    resolveHost({ id: CONV, hostId: null, parentSessionId: null });
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(readSessionWorkspaceState(CONV).openBrowsers ?? []).toEqual([]);
    expect(readSessionWorkspaceState(CONV).selectedBrowserId).toBeUndefined();
  });

  it("does not create the reserved tab after host lookup outlives the relay", async () => {
    let resolveHost!: (session: unknown) => void;
    getSessionSlim.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveHost = resolve;
        }),
    );
    authenticatedFetch.mockResolvedValue(WON);
    installBridge();
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("navigate", { url: "https://example.com" }), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    hook.unmount();
    resolveHost({ id: CONV, hostId: null, parentSessionId: null });
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(readSessionWorkspaceState(CONV).openBrowsers ?? []).toEqual([]);
    expect(readSessionWorkspaceState(CONV).selectedBrowserId).toBeUndefined();
  });

  it("does not restore a legacy view after metadata lookup outlives the relay", async () => {
    let resolveView!: (view: { exists: boolean }) => void;
    authenticatedFetch.mockResolvedValue(WON);
    installBridge({
      browserHasView: vi.fn(
        () =>
          new Promise((resolve) => {
            resolveView = resolve;
          }),
      ),
    });
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), CONV);
    await vi.waitFor(() => expect(resolveView).toBeDefined());
    hook.unmount();
    resolveView({ exists: true });
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(readSessionWorkspaceState(CONV).openBrowsers ?? []).toEqual([]);
    expect(readSessionWorkspaceState(CONV).selectedBrowserId).toBeUndefined();
  });

  it("does not recreate a target closed while host lookup is pending", async () => {
    let resolveHost!: (session: unknown) => void;
    getSessionSlim.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveHost = resolve;
        }),
    );
    authenticatedFetch.mockResolvedValue(WON);
    const bridge = installBridge({ browserClose: vi.fn().mockResolvedValue({ ok: true }) });
    writeSessionWorkspaceState(CONV, { openBrowsers: ["tab-one"], selectedBrowserId: "tab-one" });
    const hook = renderWithTabs();
    emitBrowserActionRequest(actionEvent("navigate", { url: "https://example.com" }), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    await act(async () => {
      await hook.result.current.close("tab-one");
    });
    resolveHost({ id: CONV, hostId: null, parentSessionId: null });
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect(readSessionWorkspaceState(CONV).openBrowsers).toEqual([]);
    expect((postedResult().result as { error: string }).error).toMatch(/no longer open/);
  });

  it("does not reopen a tab while its native close reply is pending", async () => {
    let resolveHost!: (session: unknown) => void;
    let finishClose!: (result: { ok: boolean }) => void;
    getSessionSlim.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveHost = resolve;
        }),
    );
    authenticatedFetch.mockResolvedValue(WON);
    const bridge = installBridge({
      browserClose: vi.fn(
        () =>
          new Promise((resolve) => {
            finishClose = resolve;
          }),
      ),
    });
    writeSessionWorkspaceState(CONV, { openBrowsers: ["tab-one"], selectedBrowserId: "tab-one" });
    const hook = renderWithTabs();
    emitBrowserActionRequest(actionEvent("navigate", { url: "https://example.com" }), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    const pendingClose = hook.result.current.close("tab-one");
    expect(bridge.browserClose).toHaveBeenCalledWith(browserViewId(CONV, "tab-one"));
    expect(readSessionWorkspaceState(CONV).openBrowsers).toEqual(["tab-one"]);
    resolveHost({ id: CONV, hostId: null, parentSessionId: null });
    await vi.waitFor(() => expect(resultCount()).toBe(1));
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect((postedResult().result as { error: string }).error).toMatch(/closing/);
    await act(async () => {
      finishClose({ ok: true });
      await pendingClose;
    });
    expect(readSessionWorkspaceState(CONV).openBrowsers).toEqual([]);
  });

  it("rejects a selected closing tab but allows an explicit new tab", async () => {
    let finishClose!: (result: { ok: boolean }) => void;
    authenticatedFetch.mockResolvedValue(WON);
    const bridge = installBridge({
      browserClose: vi.fn(
        () =>
          new Promise((resolve) => {
            finishClose = resolve;
          }),
      ),
    });
    writeSessionWorkspaceState(CONV, { openBrowsers: ["tab-one"], selectedBrowserId: "tab-one" });
    const hook = renderWithTabs();
    const pendingClose = hook.result.current.close("tab-one");
    const implicit = await sendClaimed("navigate", { url: "https://example.com/a" }, 1);
    expect(implicit.error).toMatch(/closing/);
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    const explicit = await sendClaimed(
      "navigate",
      {
        url: "https://example.com/b",
        new_tab: true,
      },
      2,
    );
    expect(explicit.ok).toBe(true);
    const newId = (explicit.data as { tab_id: string }).tab_id;
    expect(newId).not.toBe("tab-one");
    await act(async () => {
      finishClose({ ok: true });
      await pendingClose;
    });
    expect(readSessionWorkspaceState(CONV).openBrowsers).toEqual([newId]);
  });

  it("lists loaded and blank own tabs even when the selected blank tab has no view", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn(async (id: string) =>
        id === browserViewId(CONV, "loaded")
          ? { exists: true, title: "Loaded", url: "https://example.com" }
          : { exists: false },
      ),
      browserExecute: vi.fn(async (id: string) =>
        id === browserViewId(CONV, "loaded")
          ? {
              ok: true,
              result: JSON.stringify({ snapshot_id: "s-loaded", tree: "- heading [ref=1]" }),
            }
          : { ok: false, error: "No browser view" },
      ),
    });
    authenticatedFetch.mockResolvedValue(WON);
    writeSessionWorkspaceState(CONV, {
      openBrowsers: ["loaded", "blank"],
      selectedBrowserId: "blank",
    });
    renderWithTabs();
    const unavailable = await sendClaimed("snapshot", {}, 1);
    expect(unavailable).toMatchObject({
      ok: false,
      error: "No browser view",
      data: {
        tab_id: "blank",
        tabs: [
          { tab_id: "loaded", title: "", url: "", selected: false },
          { tab_id: "blank", title: "", url: "", selected: true },
        ],
      },
    });
    const loaded = await sendClaimed("snapshot", { tab_id: "loaded" }, 2);
    expect(loaded).toMatchObject({ ok: true, data: { tab_id: "loaded", snapshot_id: "s-loaded" } });
    expect(bridge.browserExecute).toHaveBeenLastCalledWith(
      browserViewId(CONV, "loaded"),
      expect.any(String),
    );
  });
});

describe("useBrowserAgentRelay — action dispatch", () => {
  beforeEach(() => {
    // Every dispatch test wins the claim, then a benign result POST.
    authenticatedFetch.mockResolvedValue(WON);
  });
  it("derives inherited provenance from the source session, never model args or visible host", async () => {
    const bridge = installBridge();
    writeArcaHostId("arca-host");
    setSessionHost(CONV, "local-host");
    setSessionHost("parent", "arca-host");
    setSessionParent("conv_background_A", "parent");
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: id === "parent" ? "arca-host" : null,
      parentSessionId: id === "parent" ? null : "parent",
    }));
    await runAction(
      actionEvent("navigate", {
        url: "http://localhost:5173",
        sourceHostId: "forged",
        sessionHostProtocol: 1,
        isArca: true,
      }),
      { source: "conv_background_A" },
    );
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      {
        force: true,
        agent: true,
        sourceHostId: "arca-host",
        sessionHostProtocol: 1,
        rememberedArcaHostId: "arca-host",
      },
    );
    expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual(["conv_background_A", "parent"]);
  });

  it.each([
    { name: "recovery", response: { ok: true }, remembersHost: true },
    { name: "SSH", response: { ok: true, sshPreviewHost: true }, remembersHost: false },
    {
      name: "trusted remote",
      response: { ok: true, trustedRemotePreviewHost: true },
      remembersHost: false,
    },
  ])("isolates preview identity: $name", async ({ response, remembersHost }) => {
    const bridge = installBridge({
      browserOpenOrNavigate: vi.fn().mockResolvedValue(response),
    });
    const client = new QueryClient();
    client.setQueryData(
      ["hosts", { includeSandbox: false }],
      [
        {
          host_id: "actual-arca-host-b",
          name: "Jackson's arca",
          owner: "jackson",
          status: "online",
        },
      ],
    );
    writeArcaHostId("remembered-host-a");
    setSessionHost("conv_background_A", "actual-arca-host-b");
    getSessionSlim.mockResolvedValue({
      id: "conv_background_A",
      hostId: "actual-arca-host-b",
      parentSessionId: null,
    });

    const preferencesBeforeNavigation = { ...localStorage };
    await runAction(actionEvent("navigate", { url: "http://localhost:5173" }), {
      client,
      source: "conv_background_A",
    });

    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      {
        force: true,
        agent: true,
        sourceHostId: "actual-arca-host-b",
        sessionHostProtocol: 1,
        rememberedArcaHostId: "remembered-host-a",
        sourceIsArcaHost: true,
      },
    );
    if (!remembersHost) {
      expect({ ...localStorage }).toMatchObject(preferencesBeforeNavigation);
      return;
    }
    expect(readArcaHostId()).toBe("actual-arca-host-b");
  });

  it("loads a child's own host before granting eligibility from a parent-list hint", async () => {
    const bridge = installBridge();
    setSessionHost("parent", "arca-host");
    setSessionParent("conv_background_A", "parent");
    getSessionSlim.mockResolvedValue({
      id: "conv_background_A",
      hostId: "other-host",
      parentSessionId: "parent",
    });
    await runAction(actionEvent("navigate", { url: "http://localhost:5173" }), {
      source: "conv_background_A",
    });
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "other-host", sessionHostProtocol: 1 },
    );
  });

  it("uses the current remote host after a move despite another window's cached local host", async () => {
    const bridge = installBridge();
    const client = new QueryClient();
    client.setQueryData(["session", "conv_background_A"], {
      id: "conv_background_A",
      hostId: "local-host",
      parentSessionId: "parent",
    });
    setSessionHost("parent", "arca-host");
    setSessionParent("conv_background_A", "parent");
    getSessionSlim.mockResolvedValue({
      id: "conv_background_A",
      hostId: "remote-host",
      parentSessionId: "parent",
    });
    renderRelay(CONV, client);
    emitBrowserActionRequest(
      actionEvent("navigate", { url: "http://localhost:5173" }),
      "conv_background_A",
    );
    await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
    expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith("conv_background_A");
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      "conv_background_A",
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "remote-host", sessionHostProtocol: 1 },
    );
  });

  it("reads an unloaded intermediate's own host instead of borrowing a distant Arca hint", async () => {
    const bridge = installBridge();
    setSessionParent(CONV, "middle");
    setSessionParent("middle", "root");
    setSessionHost("root", "arca-host");
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: id === "middle" ? "other-host" : null,
      parentSessionId: id === CONV ? "middle" : "root",
    }));
    await runAction(actionEvent("navigate", { url: "http://localhost:5173" }));
    expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual([CONV, "middle"]);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "other-host", sessionHostProtocol: 1 },
    );
  });

  it("revalidates every hostless ancestry hop despite cached ancestor snapshots", async () => {
    const bridge = installBridge();
    const client = new QueryClient();
    client.setQueryData(["session", "middle"], {
      id: "middle",
      hostId: null,
      parentSessionId: "root",
    });
    client.setQueryData(["session", "root"], {
      id: "root",
      hostId: "arca-host",
      parentSessionId: null,
    });
    setSessionParent(CONV, "middle");
    setSessionParent("middle", "root");
    setSessionHost("root", "arca-host");
    getSessionSlim.mockImplementation(async (id: string) => ({
      id,
      hostId: id === "root" ? "arca-host" : null,
      parentSessionId: id === CONV ? "middle" : id === "middle" ? "root" : null,
    }));
    renderRelay(CONV, client);
    emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), CONV);
    await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
    expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual([CONV, "middle", "root"]);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      { force: true, agent: true, sourceHostId: "arca-host", sessionHostProtocol: 1 },
    );
  });

  it.each(["lookup failure", "cycle"])(
    "does not borrow a distant host hint when authoritative ancestry ends in %s",
    async (failure) => {
      const bridge = installBridge();
      const client = new QueryClient();
      client.setQueryData(["session", "root"], {
        id: "root",
        hostId: "arca-host",
        parentSessionId: null,
      });
      setSessionParent(CONV, "middle");
      setSessionParent("middle", "root");
      setSessionHost("root", "arca-host");
      getSessionSlim.mockImplementation(async (id: string) => {
        if (id === "middle" && failure === "lookup failure") {
          throw new Error("ancestor unavailable");
        }
        return { id, hostId: null, parentSessionId: id === CONV ? "middle" : CONV };
      });
      renderRelay(CONV, client);
      emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), CONV);
      await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
      expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual([CONV, "middle"]);
      expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
        CONV,
        "http://localhost:5173",
        undefined,
        { force: true, agent: true },
      );
    },
  );

  it.each(["http://localhost:5173", "https://example.com"])(
    "does not authorize an inherited hint after the source lookup fails (%s)",
    async (url) => {
      const bridge = installBridge();
      setSessionHost("parent", "arca-host");
      setSessionParent("conv_background_A", "parent");
      getSessionSlim.mockRejectedValue(new Error("source unavailable"));
      await runAction(actionEvent("navigate", { url }), { source: "conv_background_A" });
      expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
        "conv_background_A",
        url,
        undefined,
        { force: true, agent: true },
      );
      expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual(["conv_background_A"]);
    },
  );

  it("fetches missing source metadata and leaves failed/unknown resolution unprivileged", async () => {
    const bridge = installBridge();
    getSessionSlim.mockRejectedValue(new Error("unknown session"));
    await runAction(actionEvent("navigate", { url: "http://localhost:5173", isArca: true }));
    expect(getSessionSlim).toHaveBeenCalledWith(CONV);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
      CONV,
      "http://localhost:5173",
      undefined,
      { force: true, agent: true },
    );
  });

  it.each(["source", "ancestor"])(
    "keeps a pending %s lookup tied to its source across visible-session switches",
    async (pendingHop) => {
      const bridge = installBridge();
      let resolvePending!: (host: unknown) => void;
      const pending = new Promise((resolve) => {
        resolvePending = resolve;
      });
      const sourceId = "conv_background_A";
      const pendingId = pendingHop === "source" ? sourceId : "parent";
      getSessionSlim.mockImplementation((id: string) =>
        id === pendingId
          ? pending
          : Promise.resolve({ id, hostId: null, parentSessionId: "parent" }),
      );
      const hook = renderRelay();
      emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), sourceId);
      await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(pendingId));
      hook.rerender({ id: "conv_visible_B" });
      setSessionHost("conv_visible_B", "local-host");
      resolvePending({ id: pendingId, hostId: "arca-host", parentSessionId: null });
      await vi.waitFor(() =>
        expect(postedResult().result).toEqual({
          ok: true,
          data: { final_url: "http://localhost:5173", tab_id: "agent-browser" },
        }),
      );
      expect(getSessionSlim.mock.calls.map(([id]) => id)).toEqual(
        pendingHop === "source" ? [sourceId] : [sourceId, "parent"],
      );
      expect(bridge.browserOpenOrNavigate).toHaveBeenCalledWith(
        sourceId,
        "http://localhost:5173",
        undefined,
        { force: true, agent: true, sourceHostId: "arca-host", sessionHostProtocol: 1 },
      );
      expect(authenticatedFetch.mock.calls[1][0]).toContain(
        "/v1/sessions/conv_background_A/browser/action_result/",
      );
    },
  );

  it("does not dispatch a stale metadata resolution after relay unmount", async () => {
    const bridge = installBridge();
    let resolve!: (source: unknown) => void;
    getSessionSlim.mockImplementation(
      () =>
        new Promise((r) => {
          resolve = r;
        }),
    );
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("navigate", { url: "http://localhost:5173" }), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledWith(CONV));
    hook.unmount();
    resolve({ id: CONV, hostId: "arca-host", parentSessionId: null });
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
  });

  it("navigate: reports the final_url and marks it agent+force", async () => {
    installBridge();
    await runAction(actionEvent("navigate", { url: "https://myhost/page" }));
    expect((postedResult().result as { data: { final_url: string } }).data.final_url).toBe(
      "https://myhost/page",
    );
  });

  it("navigate: empty url is rejected before touching the bridge", async () => {
    const bridge = installBridge();
    await runAction(actionEvent("navigate", { url: "" }));
    expect(bridge.browserOpenOrNavigate).not.toHaveBeenCalled();
    expect((postedResult().result as { ok: boolean; error: string }).error).toMatch(
      /url is required/,
    );
  });

  it("navigate: surfaces the bridge error when the registry rejects", async () => {
    installBridge({
      browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: false, error: "blocked host" }),
    });
    await runAction(actionEvent("navigate", { url: "https://x" }));
    expect((postedResult().result as { error: string }).error).toBe("blocked host");
  });

  it("screenshot: returns the data_url from the bridge", async () => {
    installBridge();
    await runAction(actionEvent("screenshot"));
    expect((postedResult().result as { data_url: string }).data_url).toBe(
      "data:image/png;base64,AAA",
    );
  });

  it("screenshot: reports 'No browser open' when the bridge has no image", async () => {
    installBridge({ browserScreenshot: vi.fn().mockResolvedValue({ ok: false }) });
    await runAction(actionEvent("screenshot"));
    expect((postedResult().result as { error: string }).error).toMatch(/No browser open/);
  });

  it("snapshot: parses the executed JSON tree", async () => {
    const bridge = installBridge({
      browserPerformAction: vi
        .fn()
        .mockResolvedValue({ ok: true, result: JSON.stringify({ snapshot_id: "s1", tree: "x" }) }),
    });
    await runAction(actionEvent("snapshot"));
    expect(bridge.browserPerformAction).toHaveBeenCalledWith("conv_relay", "snapshot", undefined);
    expect((postedResult().result as { data: { snapshot_id: string } }).data.snapshot_id).toBe(
      "s1",
    );
  });

  it("snapshot: reports a parse error on non-JSON output", async () => {
    installBridge({
      browserPerformAction: vi.fn().mockResolvedValue({ ok: true, result: "not json" }),
    });
    await runAction(actionEvent("snapshot"));
    expect((postedResult().result as { error: string }).error).toMatch(/snapshot parse failed/);
  });

  it.each(
    legacyActions.requests.filter(({ args }) => !("ref" in args && !("snapshot_id" in args))),
  )(
    "supports an older desktop's $action transport with its main-owned template",
    async ({ action, args }) => {
      const browserExecute = vi.fn().mockResolvedValue({ ok: true, result: "{}" });
      installBridge({ browserPerformAction: undefined, browserExecute });
      await runAction(actionEvent(action, args));
      expect(browserExecute).toHaveBeenCalledWith(
        CONV,
        buildBrowserActionScriptForExecution(action as "snapshot" | "click" | "type", args),
      );
      expect(postedResult().result).toMatchObject({ ok: true });
    },
  );

  it.each(legacyActions.requests.filter(({ args }) => "ref" in args && !("snapshot_id" in args)))(
    "rejects a numeric $action ref from an older caller without snapshot identity",
    async ({ action, args }) => {
      const browserExecute = vi.fn();
      installBridge({ browserPerformAction: undefined, browserExecute });
      await runAction(actionEvent(action, args));
      expect(browserExecute).not.toHaveBeenCalled();
      expect((postedResult().result as { error: string }).error).toMatch(/snapshot_id is required/);
    },
  );

  it("prefers typed actions when a desktop also offers legacy compatibility", async () => {
    const browserExecute = vi.fn();
    const browserPerformAction = vi.fn().mockResolvedValue({ ok: true, result: "ok" });
    const bridge = installBridge({ browserExecute, browserPerformAction });
    await runAction(actionEvent("click", { ref: 1, snapshot_id: "snap-1" }));
    expect(bridge.browserPerformAction).toHaveBeenCalledWith(CONV, "click", {
      ref: 1,
      snapshot_id: "snap-1",
    });
    expect(browserExecute).not.toHaveBeenCalled();
  });

  it.each([
    { action: "click", args: { ref: 7, snapshot_id: "snap-9" } },
    { action: "click", args: { selector: "button.submit" } },
    { action: "type", args: { ref: 3, snapshot_id: "snap-3", text: "hello" } },
  ])("forwards $action with $args and returns its result", async ({ action, args }) => {
    const bridge = installBridge({
      browserPerformAction: vi.fn().mockResolvedValue({ ok: true, result: "ok" }),
    });
    await runAction(actionEvent(action, args));
    expect(bridge.browserPerformAction).toHaveBeenCalledWith("conv_relay", action, args);
    expect((postedResult().result as { ok: boolean }).ok).toBe(true);
  });

  it("click: passes the selector to the legacy main-owned script", async () => {
    const bridge = installBridge();
    await runAction(actionEvent("click", { selector: "button.submit" }));
    const js = executedJs(bridge);
    expect(js).toContain('document.querySelector("button.submit")');
  });

  it("type: sets the value via the native setter and dispatches input/change", async () => {
    const bridge = installBridge();
    await runAction(actionEvent("type", { ref: 3, snapshot_id: "snap-3", text: "hello" }));
    const js = executedJs(bridge);
    expect(js).toContain('"hello"'); // text JSON-escaped into the payload
    expect(js).toContain("input");
    expect(js).toContain("change");
    expect((postedResult().result as { ok: boolean }).ok).toBe(true);
  });

  it("click: surfaces the in-page execute error", async () => {
    installBridge({
      browserPerformAction: vi
        .fn()
        .mockResolvedValue({ ok: false, error: "selector not found: x" }),
    });
    await runAction(actionEvent("click", { selector: "x" }));
    expect((postedResult().result as { error: string }).error).toBe("selector not found: x");
  });

  it("unknown action is reported, not dispatched", async () => {
    installBridge();
    await runAction(actionEvent("teleport"));
    expect((postedResult().result as { error: string }).error).toMatch(
      /Unknown browser action: teleport/,
    );
  });

  it.each(["snapshot", "click", "type"])("%s: missing browser action bridge", async (action) => {
    installBridge({ browserPerformAction: undefined, browserExecute: undefined });
    await runAction(actionEvent(action, { ref: 1, snapshot_id: "snap-1", text: "x" }));
    expect((postedResult().result as { error: string }).error).toMatch(
      /does not support the browser pane/,
    );
  });

  it("navigate: missing open bridge → 'does not support the browser pane'", async () => {
    installBridge({ browserOpenOrNavigate: undefined });
    await runAction(actionEvent("navigate", { url: "https://x" }));
    expect((postedResult().result as { error: string }).error).toMatch(
      /does not support the browser pane/,
    );
  });

  it("dispatch surfaces a thrown in-page/IPC error as {ok:false} (outer catch)", async () => {
    installBridge({
      browserPerformAction: vi.fn().mockRejectedValue(new Error("execute blew up")),
    });
    await runAction(actionEvent("click", { selector: "x" }));
    expect((postedResult().result as { ok: boolean; error: string }).error).toBe("execute blew up");
  });

  it("screenshot: a rejected capture IPC call still posts {ok:false} (outer catch)", async () => {
    installBridge({
      browserScreenshot: vi.fn().mockRejectedValue(new Error("capture IPC blew up")),
    });
    await runAction(actionEvent("screenshot"));
    expect((postedResult().result as { ok: boolean; error: string }).error).toBe(
      "capture IPC blew up",
    );
  });
});

describe("useBrowserAgentRelay — hidden pane handling", () => {
  beforeEach(() => {
    authenticatedFetch.mockResolvedValue(WON);
  });

  it("snapshot: reports the hidden-pane error when the page has no layout size", async () => {
    const innerWidth = Object.getOwnPropertyDescriptor(window, "innerWidth");
    const innerHeight = Object.getOwnPropertyDescriptor(window, "innerHeight");
    Object.defineProperty(window, "innerWidth", { configurable: true, value: 0 });
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 0 });
    try {
      const bridge = installBridge({
        browserExecute: vi.fn(async (_id: string, js: string) => ({
          ok: true,
          result: window.eval(js),
        })),
      });
      await runAction(actionEvent("snapshot"));
      expect(bridge.browserExecute).toHaveBeenCalled();
      expect(postedResult().result).toEqual({
        ok: false,
        error:
          "the page has no layout size because its browser pane is hidden; open this session's Browser tab and retry",
        data: { tab_id: "agent-browser", tabs: [] },
      });
    } finally {
      Object.defineProperty(window, "innerWidth", innerWidth!);
      Object.defineProperty(window, "innerHeight", innerHeight!);
    }
  });

  it("snapshot: succeeds when the page has layout and credential protection", async () => {
    const bridge = installBridge({
      browserExecute: vi.fn(async (_id: string, js: string) => ({
        ok: true,
        result: window.eval(js),
      })),
    });
    document.documentElement.setAttribute("data-omnigent-credential-watch", "fake-document");
    try {
      await runAction(actionEvent("snapshot"));
      expect(bridge.browserExecute).toHaveBeenCalled();
      expect((postedResult().result as { ok: boolean }).ok).toBe(true);
    } finally {
      document.documentElement.removeAttribute("data-omnigent-credential-watch");
    }
  });

  it("screenshot: retries while the pane is hidden and returns the data URL once surfaced", async () => {
    vi.useFakeTimers();
    try {
      installBridge({
        browserScreenshot: vi
          .fn()
          .mockResolvedValueOnce({ ok: false, noSurface: true })
          .mockResolvedValueOnce({ ok: true, dataUrl: "data:image/png;base64," })
          .mockResolvedValueOnce({ ok: true, dataUrl: "data:image/png;base64,REAL" }),
      });
      authenticatedFetch.mockResolvedValueOnce(WON).mockResolvedValueOnce(jsonResponse({}));
      renderRelay();
      emitBrowserActionRequest(actionEvent("screenshot"), CONV);
      await vi.advanceTimersByTimeAsync(500);
      expect(postedResult().result).toEqual({
        ok: true,
        data_url: "data:image/png;base64,REAL",
        data: { tab_id: "agent-browser" },
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("screenshot: gives up with the pane-hidden message when the shell keeps returning an empty image", async () => {
    vi.useFakeTimers();
    try {
      const bridge = installBridge({
        browserScreenshot: vi
          .fn()
          .mockResolvedValue({ ok: true, dataUrl: "data:image/png;base64," }),
      });
      renderRelay();
      emitBrowserActionRequest(actionEvent("screenshot"), CONV);
      await vi.advanceTimersByTimeAsync(3500);
      expect(bridge.browserScreenshot.mock.calls.length).toBeGreaterThan(1);
      expect(postedResult().result).toEqual({
        ok: false,
        error:
          "screenshot needs this session's browser pane on screen and it is hidden (another session or panel tab is showing); browser_snapshot, browser_click and browser_type work while it is hidden",
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("screenshot: returns a non-surface failure immediately without retrying", async () => {
    const bridge = installBridge({
      browserScreenshot: vi.fn().mockResolvedValue({ ok: false, error: "capture blew up" }),
    });
    await runAction(actionEvent("screenshot"));
    expect(bridge.browserScreenshot).toHaveBeenCalledTimes(1);
    expect(postedResult().result).toEqual({ ok: false, error: "capture blew up" });
  });
});

describe("useBrowserAgentRelay — result POST resilience", () => {
  it("swallows a failing result POST (best-effort; server timeout covers it)", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    installBridge();
    // Claim wins, but the result POST rejects — must not throw out of the handler.
    authenticatedFetch
      .mockResolvedValueOnce(WON)
      .mockRejectedValueOnce(new Error("result POST network error"));

    renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), CONV);

    await vi.waitFor(() => {
      // Both the claim and the (failed) result POST were attempted.
      expect(authenticatedFetch).toHaveBeenCalledTimes(2);
    });
    // The postResult catch logged rather than throwing.
    await vi.waitFor(() => expect(warn).toHaveBeenCalled());
    warn.mockRestore();
  });

  it("does nothing when the shell exposes no bridge at handler time", async () => {
    // isElectronShell() is mocked true (hook registers), but omnigentDesktop is
    // absent — getBrowserDesktop() returns null, so the handler bails before claim.
    (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = undefined;

    renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), CONV);
    await Promise.resolve();
    await Promise.resolve();

    expect(authenticatedFetch).not.toHaveBeenCalled();
  });
});

describe("saved login relay", () => {
  it("returns only status for a filled login and supports older shells", async () => {
    const fill = vi
      .fn()
      .mockResolvedValue({ ok: true, filled: true, password: "fake-private-value" });
    installBridge({ browserFillSavedLogin: fill });
    authenticatedFetch.mockResolvedValue(WON);
    await runAction(actionEvent("fill_saved_login"));
    expect(postedResult().result).toEqual({ ok: true, filled: true });
    expect(fill).toHaveBeenCalledWith(CONV);
    expect(JSON.stringify(authenticatedFetch.mock.calls)).not.toContain("fake-private-value");
  });
  it("does not execute scripts when the shell lacks saved login filling", async () => {
    const bridge = installBridge();
    authenticatedFetch.mockResolvedValue(WON);
    await runAction(actionEvent("fill_saved_login"));
    expect(postedResult().result).toMatchObject({
      ok: false,
      error: "This desktop app version cannot fill saved logins.",
    });
    expect(bridge.browserExecute).not.toHaveBeenCalled();
  });
});

describe("useBrowserAgentRelay — privileged reads", () => {
  beforeEach(() => authenticatedFetch.mockResolvedValue(WON));

  it.each(
    ["screenshot", "snapshot", "click", "type"].flatMap((action) => [
      { action, privilege: { hostIsThisMachine: true } },
      { action, privilege: { hostIsThisMachine: false, sshPreviewHost: true } },
      { action, privilege: { hostIsThisMachine: false, trustedRemotePreviewHost: true } },
    ]),
  )(
    "fetches a fresh host for $action after a privileged navigation ($privilege)",
    async ({ action, privilege }) => {
      const bridge = installBridge({
        browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: true, ...privilege }),
        browserHasView: vi.fn().mockResolvedValue({ exists: true, ...privilege }),
        browserPerformAction: vi.fn().mockResolvedValue({ ok: true, result: "{}" }),
      });
      const client = new QueryClient();
      client.setQueryData(["session", CONV], {
        id: CONV,
        hostId: "local-host",
        parentSessionId: null,
      });
      getSessionSlim.mockResolvedValue({ id: CONV, hostId: "local-host", parentSessionId: null });
      renderRelay(CONV, client);
      emitBrowserActionRequest(
        actionEvent("navigate", { url: "http://127.0.0.1:5173" }, "nav"),
        CONV,
      );
      await vi.waitFor(() => expect(postedResult().result).toHaveProperty("ok", true));
      expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
      getSessionSlim.mockResolvedValue({ id: CONV, hostId: "remote-host", parentSessionId: null });
      emitBrowserActionRequest(actionEvent(action, { ref: "e1", text: "hello" }, "read"), CONV);
      const opts = {
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
        trustedRemotePreviewProtocol: 1,
        sourceHostId: "remote-host",
      };
      await vi.waitFor(() => {
        if (action === "screenshot")
          expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, opts);
        else
          expect(bridge.browserPerformAction).toHaveBeenCalledWith(
            CONV,
            action,
            action === "snapshot" ? undefined : { ref: "e1", text: "hello" },
            opts,
          );
      });
      expect(getSessionSlim).toHaveBeenCalledTimes(2);
    },
  );

  it("a second window with stale cached metadata sends the current host for an existing local view", async () => {
    const browserHasView = vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: true });
    const bridge = installBridge({ browserHasView });
    const firstClient = new QueryClient();
    firstClient.setQueryData(["session", CONV], {
      id: CONV,
      hostId: "local-host",
      parentSessionId: null,
    });
    const firstWindow = renderRelay(CONV, firstClient);
    firstWindow.unmount();
    const secondClient = new QueryClient();
    secondClient.setQueryData(["session", CONV], firstClient.getQueryData(["session", CONV]));
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "remote-host", parentSessionId: null });
    await runAction(actionEvent("screenshot"), { client: secondClient });
    expect(browserHasView).toHaveBeenCalledWith(CONV);
    expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, {
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
      trustedRemotePreviewProtocol: 1,
      sourceHostId: "remote-host",
    });
  });

  it.each([{ exists: true, hostIsThisMachine: false }, { exists: false }])(
    "skips host revalidation for view status %j",
    async (status) => {
      const bridge = installBridge({
        browserHasView: vi.fn().mockResolvedValue(status),
        browserPerformAction: vi.fn().mockResolvedValue({ ok: true }),
      });
      renderRelay();
      emitBrowserActionRequest(actionEvent("screenshot", {}, "screen"), CONV);
      await vi.waitFor(() =>
        expect(bridge.browserScreenshot).toHaveBeenCalledExactlyOnceWith(CONV),
      );
      emitBrowserActionRequest(actionEvent("click", { ref: "e1" }, "click"), CONV);
      await vi.waitFor(() =>
        expect(bridge.browserPerformAction).toHaveBeenCalledExactlyOnceWith(CONV, "click", {
          ref: "e1",
        }),
      );
      expect(getSessionSlim).not.toHaveBeenCalled();
    },
  );

  it.each(["screenshot", "snapshot", "click", "type"])(
    "retries %s once with fresh host options if the view becomes local after the probe",
    async (action) => {
      const error = "Current session host is required to read this browser view";
      const call = vi.fn().mockResolvedValueOnce({ ok: false, error }).mockResolvedValue({
        ok: true,
        result: "{}",
        dataUrl: "data:image/png;base64,AAA",
      });
      installBridge({ browserScreenshot: call, browserPerformAction: call });
      getSessionSlim.mockResolvedValue({ id: CONV, hostId: "fresh-host", parentSessionId: null });
      await runAction(actionEvent(action));
      expect(call).toHaveBeenCalledTimes(2);
      expect(call.mock.calls[0]).toEqual(
        action === "screenshot" ? [CONV] : [CONV, action, action === "snapshot" ? undefined : {}],
      );
      expect(call.mock.calls[1].at(-1)).toEqual({
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
        trustedRemotePreviewProtocol: 1,
        sourceHostId: "fresh-host",
      });
      expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
      expect(postedResult().result).toHaveProperty("ok", true);
    },
  );

  it("does not retry a desktop action after unmount during the retry host lookup", async () => {
    const browserScreenshot = vi.fn().mockResolvedValue({
      ok: false,
      error: "Current session host is required to read this browser view",
    });
    const bridge = installBridge({ browserScreenshot, browserPerformAction: vi.fn() });
    let resolveHost!: (source: unknown) => void;
    getSessionSlim.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveHost = resolve;
        }),
    );
    const hook = renderRelay();
    emitBrowserActionRequest(actionEvent("screenshot"), CONV);
    await vi.waitFor(() => expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV));
    expect(browserScreenshot).toHaveBeenCalledExactlyOnceWith(CONV);
    hook.unmount();
    resolveHost({ id: CONV, hostId: "local-host", parentSessionId: null });
    await vi.waitFor(() =>
      expect(postedResult().result).toEqual({
        ok: false,
        error: "browser relay context changed",
      }),
    );
    expect(browserScreenshot).toHaveBeenCalledExactlyOnceWith(CONV);
    expect(bridge.browserPerformAction).not.toHaveBeenCalled();
  });

  it.each([
    {
      privileged: false,
      error: "Current session host is required to read this browser view",
      calls: 2,
    },
    {
      privileged: true,
      error: "Current session host is required to read this browser view",
      calls: 1,
    },
    { privileged: false, error: "different error", calls: 1 },
  ])(
    "does not loop or retry unrelated/already validated failures: %j",
    async ({ privileged, error, calls }) => {
      const browserScreenshot = vi.fn().mockResolvedValue({ ok: false, error });
      installBridge({
        browserScreenshot,
        browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: privileged }),
      });
      await runAction(actionEvent("screenshot"));
      expect(browserScreenshot).toHaveBeenCalledTimes(calls);
      expect(getSessionSlim).toHaveBeenCalledTimes(privileged || calls === 2 ? 1 : 0);
      expect(postedResult().result).toEqual({ ok: false, error });
    },
  );

  it("omits host options when a navigation lookup fails", async () => {
    const bridge = installBridge();
    setSessionHost(CONV, "stale-local-host");
    getSessionSlim.mockRejectedValue(new Error("session unavailable"));
    await runAction(actionEvent("navigate", { url: "https://example.com" }));
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledExactlyOnceWith(
      CONV,
      "https://example.com",
      undefined,
      { force: true, agent: true },
    );
  });

  it.each([16, 17])("bounds host resolution with the binding at hop %i", async (hostHop) => {
    const bridge = installBridge();
    getSessionSlim.mockImplementation((id: string) => {
      const hop = id === CONV ? 1 : Number(id.slice("ancestor-".length));
      return Promise.resolve({
        id,
        hostId: hop === hostHop ? "local-host" : null,
        parentSessionId: `ancestor-${hop + 1}`,
      });
    });
    await runAction(actionEvent("navigate", { url: "https://example.com" }));
    expect(getSessionSlim).toHaveBeenCalledTimes(16);
    expect(bridge.browserOpenOrNavigate).toHaveBeenCalledExactlyOnceWith(
      CONV,
      "https://example.com",
      undefined,
      {
        force: true,
        agent: true,
        ...(hostHop === 16 ? { sourceHostId: "local-host", sessionHostProtocol: 1 } : {}),
      },
    );
  });

  it("sends an explicit unknown host when fresh resolution fails", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: true }),
    });
    getSessionSlim.mockRejectedValue(new Error("session unavailable"));
    await runAction(actionEvent("screenshot"));
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, {
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
      trustedRemotePreviewProtocol: 1,
      sourceHostId: null,
    });
  });

  it("revalidates the host when the view privilege probe rejects", async () => {
    const bridge = installBridge({
      browserHasView: vi.fn().mockRejectedValue(new Error("view unavailable")),
    });
    const client = new QueryClient();
    client.setQueryData(["session", CONV], {
      id: CONV,
      hostId: "local-host",
      parentSessionId: null,
    });
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "remote-host", parentSessionId: null });
    await runAction(actionEvent("screenshot"), { client });
    expect(getSessionSlim).toHaveBeenCalledExactlyOnceWith(CONV);
    expect(bridge.browserScreenshot).toHaveBeenCalledWith(CONV, {
      sessionHostProtocol: 1,
      sshPreviewProtocol: 1,
      trustedRemotePreviewProtocol: 1,
      sourceHostId: "remote-host",
    });
  });
});

describe("fetchSessionHostId — concurrent walks", () => {
  it("shares one ancestry walk, populates every caller's cache, and refetches after completion", async () => {
    const child = { id: CONV, hostId: null, parentSessionId: "parent" };
    const parent = { id: "parent", hostId: "local", parentSessionId: null };
    getSessionSlim.mockImplementation(async (id: string) => (id === CONV ? child : parent));
    const firstClient = new QueryClient();
    const secondClient = new QueryClient();
    expect(
      await Promise.all([
        fetchSessionHostId(CONV, { queryClient: firstClient }),
        fetchSessionHostId(CONV, { queryClient: secondClient }),
      ]),
    ).toEqual(["local", "local"]);
    expect(getSessionSlim.mock.calls).toEqual([[CONV], ["parent"]]);
    for (const client of [firstClient, secondClient]) {
      expect(client.getQueryData(["session", CONV])).toEqual(child);
      expect(client.getQueryData(["session", "parent"])).toEqual(parent);
    }
    getSessionSlim.mockResolvedValue({ ...child, hostId: "moved" });
    expect(await fetchSessionHostId(CONV)).toBe("moved");
    expect(getSessionSlim).toHaveBeenCalledTimes(3);
  });

  it("keeps different sessions independent and forgets a failed walk", async () => {
    getSessionSlim.mockImplementation(async (id: string) => {
      if (id === CONV) throw new Error("unavailable");
      return { id, hostId: "other-host", parentSessionId: null };
    });
    expect(
      await Promise.all([
        fetchSessionHostId(CONV),
        fetchSessionHostId(CONV),
        fetchSessionHostId("other"),
      ]),
    ).toEqual([null, null, "other-host"]);
    expect(getSessionSlim.mock.calls).toEqual([[CONV], ["other"]]);
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "recovered", parentSessionId: null });
    expect(await fetchSessionHostId(CONV)).toBe("recovered");
    expect(getSessionSlim).toHaveBeenCalledTimes(3);
  });
});

describe("useBrowserAgentRelay — extended browser actions", () => {
  beforeEach(() => {
    authenticatedFetch.mockResolvedValue(WON);
  });

  it("dispatches wait_for, dialog, upload, set_viewport and set_theme via browserPerformAction", async () => {
    const browserPerformAction = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        result: JSON.stringify({ matched: true, elapsed_ms: 10 }),
      })
      .mockResolvedValueOnce({
        ok: true,
        result: JSON.stringify({ armed: true, action: "accept" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        result: JSON.stringify({ uploaded: ["a.txt"], count: 1 }),
      })
      .mockResolvedValueOnce({
        ok: true,
        result: JSON.stringify({ width: 390, height: 844, mobile: true, preset: "mobile" }),
      })
      .mockResolvedValueOnce({ ok: true, result: JSON.stringify({ theme: "dark" }) });
    installBridge({ browserPerformAction });

    const cases: [string, Record<string, unknown>, Record<string, unknown>][] = [
      ["wait_for", { selector: "#ready", timeout_ms: 500 }, { matched: true, elapsed_ms: 10 }],
      ["dialog", { action: "accept" }, { armed: true, action: "accept" }],
      [
        "upload",
        { selector: "#file", paths: ["/opt/work/omnigent/a.txt"] },
        { uploaded: ["a.txt"], count: 1 },
      ],
      [
        "set_viewport",
        { preset: "mobile" },
        { width: 390, height: 844, mobile: true, preset: "mobile" },
      ],
      ["set_theme", { theme: "dark" }, { theme: "dark" }],
    ];
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "local-host", parentSessionId: null });

    renderRelay(CONV);
    for (const [idx, [action, args, expectedData]] of cases.entries()) {
      authenticatedFetch.mockClear();
      emitBrowserActionRequest(actionEvent(action, args, `baction_ext_${idx}`), CONV);
      // oxlint-disable-next-line no-await-in-loop -- sequential actions assert ordered responses
      await vi.waitFor(() => {
        expect(
          authenticatedFetch.mock.calls.some((c) =>
            String(c[0]).includes("/browser/action_result/"),
          ),
        ).toBe(true);
      });
      const posted = postedResult().result as { ok: boolean; data?: Record<string, unknown> };
      expect(posted.ok).toBe(true);
      expect(posted.data).toMatchObject(expectedData);
    }
    expect(browserPerformAction).toHaveBeenCalledTimes(cases.length);
  });

  it("requires snapshot_id when ref is passed to upload", async () => {
    const browserPerformAction = vi.fn();
    installBridge({ browserPerformAction });
    renderRelay(CONV);
    authenticatedFetch.mockClear();
    emitBrowserActionRequest(
      actionEvent("upload", { ref: 1, paths: ["/opt/work/omnigent/a.txt"] }, "baction_ref_0"),
      CONV,
    );
    await vi.waitFor(() => {
      expect(
        authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
      ).toBe(true);
    });
    const posted = postedResult().result as { ok: boolean; error?: string };
    expect(posted.ok).toBe(false);
    expect(posted.error).toMatch(/snapshot_id is required with ref/);
    expect(browserPerformAction).not.toHaveBeenCalled();
  });

  it("revalidates host provenance for extended actions on host-local views and fails cleanly on older desktops", async () => {
    const browserPerformAction = vi
      .fn()
      .mockResolvedValue({ ok: true, result: JSON.stringify({ theme: "light" }) });
    installBridge({
      browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: true }),
      browserPerformAction,
    });
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "local-host", parentSessionId: null });
    const first = renderRelay(CONV);
    emitBrowserActionRequest(actionEvent("set_theme", { theme: "light" }, "baction_host_1"), CONV);
    await vi.waitFor(() => {
      expect(
        authenticatedFetch.mock.calls.some((c) => String(c[0]).includes("/browser/action_result/")),
      ).toBe(true);
    });
    expect(browserPerformAction).toHaveBeenCalledWith(
      CONV,
      "set_theme",
      { theme: "light" },
      {
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
        trustedRemotePreviewProtocol: 1,
        sourceHostId: "local-host",
      },
    );
    first.unmount();

    // Older desktop without browserPerformAction fails cleanly without touching browserExecute.
    const oldBridge = installBridge({ browserPerformAction: undefined });
    authenticatedFetch.mockClear();
    await runAction(actionEvent("wait_for", { selector: "#ok" }, "baction_old_1"));
    const posted = postedResult().result as { ok: boolean; error?: string };
    expect(posted.ok).toBe(false);
    expect(posted.error).toMatch(/does not support browser_wait_for/);
    expect(oldBridge.browserExecute).not.toHaveBeenCalled();
  });

  it("always sends fresh host provenance for upload even on ordinary non-local web views", async () => {
    const browserPerformAction = vi
      .fn()
      .mockResolvedValue({ ok: true, result: JSON.stringify({ uploaded: ["a.txt"], count: 1 }) });
    installBridge({
      browserHasView: vi.fn().mockResolvedValue({ exists: true, hostIsThisMachine: false }),
      browserPerformAction,
    });
    getSessionSlim.mockResolvedValue({ id: CONV, hostId: "remote-host", parentSessionId: null });
    await runAction(
      actionEvent(
        "upload",
        { selector: "#file", paths: ["/opt/work/omnigent/a.txt"] },
        "baction_upload_prov",
      ),
    );
    expect(browserPerformAction).toHaveBeenCalledWith(
      CONV,
      "upload",
      { selector: "#file", paths: ["/opt/work/omnigent/a.txt"] },
      {
        sessionHostProtocol: 1,
        sshPreviewProtocol: 1,
        trustedRemotePreviewProtocol: 1,
        sourceHostId: "remote-host",
      },
    );
  });
});
