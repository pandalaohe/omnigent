import { authenticatedFetch } from "@/lib/identity";

export type TestNoticePolicy = "failures" | "all" | "off";

export interface TestNoticesDocument {
  v: 1;
  environments: Record<string, TestNoticePolicy>;
}

const POLICIES: readonly TestNoticePolicy[] = ["failures", "all", "off"];

function parseDocument(value: unknown): TestNoticesDocument {
  const environments: Record<string, TestNoticePolicy> = {};
  if (value && typeof value === "object") {
    const raw = (value as { environments?: unknown }).environments;
    if (raw && typeof raw === "object" && !Array.isArray(raw)) {
      for (const [id, policy] of Object.entries(raw)) {
        if (typeof policy === "string" && (POLICIES as readonly string[]).includes(policy)) {
          environments[id] = policy as TestNoticePolicy;
        }
      }
    }
  }
  return { v: 1, environments };
}

export async function fetchTestNotices(): Promise<TestNoticesDocument> {
  const response = await authenticatedFetch("/v1/me/test-notices", { cache: "no-store" });
  if (!response.ok) throw new Error(`Test notices request failed (${response.status})`);
  return parseDocument(await response.json());
}

export async function saveTestNotices(document: TestNoticesDocument): Promise<TestNoticesDocument> {
  const response = await authenticatedFetch("/v1/me/test-notices", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ v: 1, environments: document.environments }),
  });
  if (!response.ok) throw new Error(`Test notices save failed (${response.status})`);
  return parseDocument(await response.json());
}
