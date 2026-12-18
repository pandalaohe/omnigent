import { useEffect, useMemo, useState } from "react";
import { TEST_NOTICE_ENTRY } from "@/pages/settings/search/catalog/general";
import { settingsControlProps } from "@/pages/settings/search/settingsControl";
import { fetchTestEnvironments, type TestEnvironment } from "@/lib/testEnvironmentsApi";
import { fetchTestNotices, saveTestNotices, type TestNoticePolicy } from "./testNoticesApi";
import { t } from "./taskBoardText";
import "./taskAttention.css";

const POLICIES: readonly TestNoticePolicy[] = ["failures", "all", "off"];

export function TestNoticeSettings() {
  const [saved, setSaved] = useState<Record<string, TestNoticePolicy>>({});
  const [environments, setEnvironments] = useState<TestEnvironment[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    void Promise.allSettled([fetchTestNotices(), fetchTestEnvironments()]).then(
      ([notices, environmentResult]) => {
        if (cancelled) return;
        if (notices.status === "fulfilled") {
          setSaved(notices.value.environments);
        } else {
          setLoadFailed(true);
          setError(t("testNotices.loadFailed"));
        }
        // Environment snapshots are only a label source; saved keys still render on failure.
        if (environmentResult.status === "fulfilled") {
          setEnvironments(environmentResult.value);
        }
        setLoaded(true);
      },
    );
    return () => {
      cancelled = true;
    };
  }, []);

  const rows = useMemo(() => {
    const labels = new Map(environments.map((environment) => [environment.id, environment.label]));
    const ids = new Set([
      ...environments.map((environment) => environment.id),
      ...Object.keys(saved),
    ]);
    return [...ids]
      .map((id) => ({ id, label: labels.get(id) ?? id }))
      .sort(
        (left, right) => left.label.localeCompare(right.label) || left.id.localeCompare(right.id),
      );
  }, [environments, saved]);

  const changePolicy = async (environmentId: string, policy: TestNoticePolicy) => {
    const next: Record<string, TestNoticePolicy> = {};
    for (const [id, value] of Object.entries(saved)) {
      if (id !== environmentId) next[id] = value;
    }
    if (policy !== "failures") next[environmentId] = policy;
    setBusy(true);
    setError(null);
    setStatus(null);
    try {
      const document = await saveTestNotices({ v: 1, environments: next });
      setSaved(document.environments);
      setStatus(t("testNotices.saved"));
    } catch {
      setError(t("testNotices.saveFailed"));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-label={t("testNotices.title")}>
      <h2>{t("testNotices.title")}</h2>
      {error && (
        <p role="alert" className="tb-attn-error">
          {error}
        </p>
      )}
      {status && (
        <p role="status" className="tb-attn-ok">
          {status}
        </p>
      )}
      <p className="tb-attn-ck-meta">{t("testNotices.help")}</p>
      {loaded &&
        rows.map((row) => (
          <div key={row.id} className="tb-setting-row">
            <div>
              <b>{row.label}</b>
            </div>
            <div className="tb-setting-control">
              <select
                {...settingsControlProps(TEST_NOTICE_ENTRY, "environment", { runtime: row.label })}
                disabled={busy || loadFailed}
                value={saved[row.id] ?? "failures"}
                onChange={(event) =>
                  void changePolicy(row.id, event.target.value as TestNoticePolicy)
                }
              >
                {POLICIES.map((policy) => (
                  <option key={policy} value={policy}>
                    {t(`testNotices.policy.${policy}`)}
                  </option>
                ))}
              </select>
            </div>
          </div>
        ))}
    </section>
  );
}
