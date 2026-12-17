import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Host } from "@/hooks/useHosts";
import type * as UseHostsModule from "@/hooks/useHosts";
import { ChoiceLinkEditor } from "./ChoiceLinkEditor";
import type { ChoiceLink } from "./sessionChoiceData";

const catalog = vi.hoisted(() => ({
  data: [] as { id: string; start_efforts?: string[]; efforts?: string[] }[],
}));
vi.mock("@/hooks/useHosts", async (original) => ({
  ...(await original<typeof UseHostsModule>()),
  useHostModelOptions: () => catalog,
  refreshHostModelOptions: async () => [],
}));
afterEach(cleanup);
beforeEach(() => {
  catalog.data = [{ id: "provider-a/x" }];
});

function Editor({ initial }: { initial?: string }) {
  const [link, setLink] = useState<ChoiceLink>({ agent: "agent-a", model: initial });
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
        meters={[]}
        onChange={setLink}
        onRemove={() => {}}
        removable={false}
        meterPicked
        onPickMeter={() => {}}
      />
      <output aria-label="Saved model">{link.model}</output>
      <output aria-label="Saved permission tier">{link.permissionTier ?? "none"}</output>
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

it("uses start_efforts and shows Required vs Not used effort placeholders", () => {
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
  const datalist = document.querySelector("#" + effortInput.getAttribute("list")!);
  expect(Array.from(datalist?.querySelectorAll("option") ?? []).map((o) => o.value)).toEqual([
    "low",
    "high",
  ]);
  expect(effortInput).toBeInTheDocument();
  unmount();

  render(<AgLinkEditor initial="gemini-pro-orchestrator-neon" />);
  expect(screen.getByLabelText("Link effort")).toHaveAttribute("placeholder", "Not used");
});
