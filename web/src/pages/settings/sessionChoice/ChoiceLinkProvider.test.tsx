import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Host } from "@/hooks/useHosts";
import type * as UseHostsModule from "@/hooks/useHosts";
import type { NativeModelOption } from "@/lib/types";
import type { UsageAccountView } from "@/pages/usageBoard/usageBoardData";
import { ChoiceLinkEditor } from "./ChoiceLinkEditor";
import type * as SessionChoiceDataModule from "./sessionChoiceData";
import type { ChoiceLink, ChoiceMeters } from "./sessionChoiceData";

const catalog = vi.hoisted(() => ({ data: [] as Partial<NativeModelOption>[] }));
const choiceMeters = vi.hoisted(() => ({
  data: undefined as ChoiceMeters | undefined,
  isPending: false,
  isError: false,
}));
vi.mock("@/hooks/useHosts", async (original) => ({
  ...(await original<typeof UseHostsModule>()),
  useHostModelOptions: () => catalog,
  refreshHostModelOptions: async () => [],
}));
vi.mock("./sessionChoiceData", async (original) => ({
  ...(await original<typeof SessionChoiceDataModule>()),
  useChoiceMeters: () => choiceMeters,
}));
afterEach(cleanup);
beforeEach(() => {
  catalog.data = [{ id: "provider-a/x" }];
  choiceMeters.data = undefined;
  choiceMeters.isPending = false;
  choiceMeters.isError = false;
});

const METERS = [
  { id: "pool-official", display_name: "Official" },
  { id: "pool-krill", display_name: "Krill" },
] as unknown as UsageAccountView[];

function Editor({ initial, meter, effort }: { initial?: string; meter?: string; effort?: string }) {
  const [link, setLink] = useState<ChoiceLink>({ agent: "agent-a", model: initial, meter, effort });
  const [changes, setChanges] = useState(0);
  const [client] = useState(() => new QueryClient());
  return (
    <QueryClientProvider client={client}>
      <ChoiceLinkEditor
        link={link}
        agents={[
          {
            id: "agent-a",
            name: "agent-a",
            display_name: "Agent A",
            harness: "codex",
            product: "codex",
          },
        ]}
        host={{ host_id: "host-a", configured_harnesses: { codex: true } } as unknown as Host}
        meters={METERS}
        onChange={(next) => {
          setChanges((n) => n + 1);
          setLink(next);
        }}
        onRemove={() => {}}
        removable={false}
        meterPicked
        onPickMeter={() => {}}
      />
      <output aria-label="Saved model">{link.model}</output>
      <output aria-label="Saved permission tier">{link.permissionTier ?? "none"}</output>
      <output aria-label="Saved effort">{link.effort ?? "none"}</output>
      <output aria-label="Change count">{changes}</output>
    </QueryClientProvider>
  );
}

it("picks the sole provider and saves the full id", async () => {
  render(<Editor />);
  fireEvent.change(screen.getByLabelText("Link model"), { target: { value: "provider-a/x" } });
  fireEvent.click(await screen.findByRole("option", { name: /provider-a\/x/i }));
  expect(screen.getByLabelText("Saved model")).toHaveTextContent("provider-a/x");
  expect(screen.queryByLabelText("Link provider")).not.toBeInTheDocument();
});

it("shows a provider choice for competing offers of the same model", () => {
  catalog.data = [{ id: "provider-a/x" }, { id: "provider-b/x" }];
  render(<Editor initial="provider-a/x" />);
  fireEvent.change(screen.getByLabelText("Link provider"), { target: { value: "provider-b/x" } });
  expect(screen.getByLabelText("Saved model")).toHaveTextContent("provider-b/x");
});

it("keeps an absent saved provider visible until it is replaced with a listed id", async () => {
  catalog.data = [{ id: "provider-a/x" }, { id: "provider-b/x" }];
  render(<Editor initial="old/x" />);
  expect(screen.getByRole("option", { name: "old (not offered here)" })).toBeInTheDocument();
  expect(screen.getByLabelText("Saved model")).toHaveTextContent("old/x");
  fireEvent.change(screen.getByLabelText("Link model"), { target: { value: "provider-b/x" } });
  fireEvent.click(await screen.findByRole("option", { name: /provider-b\/x/i }));
  expect(screen.getByLabelText("Saved model")).toHaveTextContent("provider-b/x");
});

it("edits optional link permissionTier and omits it when reset to Host default", () => {
  render(<Editor />);
  const select = screen.getByLabelText("Link permission tier");
  expect(select).toHaveValue("");
  expect(screen.getByLabelText("Saved permission tier")).toHaveTextContent("none");
  fireEvent.change(select, { target: { value: "accept-edits" } });
  expect(screen.getByLabelText("Saved permission tier")).toHaveTextContent("accept-edits");
  fireEvent.change(select, { target: { value: "" } });
  expect(screen.getByLabelText("Saved permission tier")).toHaveTextContent("none");
});

it("lists a model that repeats its id once, provider prefix included", async () => {
  catalog.data = [{ id: "cxrouter/gpt-6.3-astra", displayName: "gpt-6.3-astra" }];
  render(<Editor />);
  fireEvent.change(screen.getByLabelText("Link model"), { target: { value: "astra" } });
  const option = await screen.findByRole("option", { name: "cxrouter/gpt-6.3-astra" });
  expect(option).toHaveTextContent(/^cxrouter\/gpt-6\.3-astra$/);
});

it("suggests the harness's efforts even when reopening or using default model, and keeps a typed one", async () => {
  catalog.data = [
    {
      id: "provider-a/x",
      supportedReasoningEfforts: [
        { reasoningEffort: "low", description: "" },
        { reasoningEffort: "high", description: "" },
      ],
    },
  ];
  const { rerender } = render(<Editor />);
  const effort = screen.getByLabelText("Link effort");
  fireEvent.click(effort);
  expect(await screen.findByRole("option", { name: "low" })).toBeInTheDocument();
  expect(screen.getByRole("option", { name: "high" })).toBeInTheDocument();
  fireEvent.click(screen.getByRole("option", { name: "high" }));
  expect(screen.getByLabelText("Saved effort")).toHaveTextContent("high");

  // Reopening with an existing effort still offers every suggestion.
  fireEvent.click(effort);
  expect(await screen.findByRole("option", { name: "low" })).toBeInTheDocument();

  fireEvent.change(effort, { target: { value: "turbo" } });
  fireEvent.keyDown(effort, { key: "Enter" });
  expect(screen.getByLabelText("Saved effort")).toHaveTextContent("turbo");
  rerender(<Editor initial="provider-a/x" />);
});

it("shows the pool cxrouter's live route judges now and labels the stored meter as fallback", () => {
  choiceMeters.data = {
    products: { codex: "codex" },
    codex_route: { route: "official", at: 1, pool: "pool-official", fallback_pool: null },
    meters: [],
    running: {},
    floors: {},
  };
  const { rerender } = render(<Editor initial="cxrouter/gpt-x" meter="pool-krill" />);
  expect(screen.getByText("Fallback meter · quota counter")).toBeInTheDocument();
  const note = screen.getByRole("note", { name: "cxrouter live route" });
  expect(note).toHaveTextContent("Judged now: Official (route official)");
  expect(note).toHaveTextContent(
    "Stored fallback (Krill) applies when that pool is at a quota line.",
  );

  choiceMeters.data = {
    ...choiceMeters.data,
    codex_route: { route: "krill", at: 2, pool: "pool-krill", fallback_pool: "pool-krill" },
  };
  rerender(<Editor initial="cxrouter/gpt-x" meter="pool-krill" />);
  expect(screen.getByRole("note", { name: "cxrouter live route" })).toHaveTextContent(
    "Judged now: Krill (route krill, matching the stored fallback).",
  );

  choiceMeters.data = {
    ...choiceMeters.data,
    codex_route: { route: null, at: null, pool: null, fallback_pool: null },
  };
  rerender(<Editor initial="cxrouter/gpt-x" meter="pool-krill" />);
  expect(screen.getByRole("note", { name: "cxrouter live route" })).toHaveTextContent(
    "No live route is reported right now, so admission uses the stored fallback (Krill).",
  );

  // Configured fallback_pool overriding stored link.meter labels stored meter honestly.
  choiceMeters.data = {
    ...choiceMeters.data,
    codex_route: {
      route: "official",
      at: 3,
      pool: "pool-official",
      fallback_pool: "pool-official",
    },
  };
  rerender(<Editor initial="cxrouter/gpt-x" meter="pool-krill" />);
  expect(screen.getByText("Stored meter · quota counter")).toBeInTheDocument();
  expect(screen.getByRole("note", { name: "cxrouter live route" })).toHaveTextContent(
    "Judged now: Official (route official, matching the configured fallback).",
  );

  // Missing codex_route, loading, and fetch errors must not assert "No live route is reported".
  choiceMeters.data = { products: { codex: "codex" }, meters: [], running: {}, floors: {} };
  rerender(<Editor initial="cxrouter/gpt-x" meter="pool-krill" />);
  expect(screen.getByRole("note", { name: "cxrouter live route" })).toHaveTextContent(
    "Live route status is unavailable here",
  );

  choiceMeters.data = undefined;
  choiceMeters.isPending = true;
  rerender(<Editor initial="cxrouter/gpt-x" meter="pool-krill" />);
  expect(screen.getByRole("note", { name: "cxrouter live route" })).toHaveTextContent(
    "Checking live route right now",
  );

  choiceMeters.isPending = false;
  choiceMeters.isError = true;
  rerender(<Editor initial="cxrouter/gpt-x" meter="pool-krill" />);
  expect(screen.getByRole("note", { name: "cxrouter live route" })).toHaveTextContent(
    "Live route check failed",
  );
});

it("does not fire onChange when focusing and leaving Effort unchanged", () => {
  render(<Editor initial="provider-a/x" effort="high" />);
  const effort = screen.getByLabelText("Link effort");
  fireEvent.focus(effort);
  fireEvent.click(effort);
  fireEvent.blur(effort);
  expect(screen.getByLabelText("Change count")).toHaveTextContent("0");
});

it("keeps the plain meter label for links outside cxrouter", () => {
  choiceMeters.data = {
    products: { codex: "codex" },
    codex_route: { route: "official", at: 1, pool: "pool-official", fallback_pool: null },
    meters: [],
    running: {},
    floors: {},
  };
  render(<Editor initial="provider-a/x" meter="pool-krill" />);
  expect(screen.getByText("Meter · quota counter")).toBeInTheDocument();
  expect(screen.queryByRole("note", { name: "cxrouter live route" })).not.toBeInTheDocument();
});

it("uses start_efforts and shows Required vs Not used effort placeholders", async () => {
  catalog.data = [
    { id: "model-with-start-efforts", start_efforts: ["low", "high"] },
    { id: "gemini-pro-orchestrator-neon", efforts: [] },
  ];
  const AgLinkEditor = ({ initial }: { initial: string }) => {
    const [link, setLink] = useState<ChoiceLink>({ agent: "agent-ag", model: initial });
    const [client] = useState(() => new QueryClient());
    return (
      <QueryClientProvider client={client}>
        <ChoiceLinkEditor
          link={link}
          agents={[
            {
              id: "agent-ag",
              name: "agent-ag",
              display_name: "AG O",
              harness: "ag-acp",
              product: "ag",
            },
          ]}
          host={{ host_id: "host-a", configured_harnesses: { "ag-acp": true } } as unknown as Host}
          meters={[]}
          onChange={setLink}
          onRemove={() => {}}
          removable={false}
          meterPicked
          onPickMeter={() => {}}
        />
      </QueryClientProvider>
    );
  };
  const { unmount } = render(<AgLinkEditor initial="model-with-start-efforts" />);
  const effortInput = screen.getByLabelText("Link effort");
  expect(effortInput).toHaveAttribute("placeholder", "Required");
  fireEvent.click(effortInput);
  expect(await screen.findByRole("option", { name: "low" })).toBeInTheDocument();
  expect(screen.getByRole("option", { name: "high" })).toBeInTheDocument();
  unmount();

  render(<AgLinkEditor initial="gemini-pro-orchestrator-neon" />);
  expect(screen.getByLabelText("Link effort")).toHaveAttribute("placeholder", "Not used");
});
