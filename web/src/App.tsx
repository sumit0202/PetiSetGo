import { useCallback, useEffect, useState } from "react";
import { api, identity, type AppConfig, type LocalUser } from "./api";
import { Evidence } from "./screens/Evidence";
import { Manual } from "./screens/Manual";
import { Receiver } from "./screens/Receiver";
import { Supervisor } from "./screens/Supervisor";
import { Trace } from "./screens/Trace";

const TABS = [
  { id: "receive", label: "Receive", roles: ["receiver"] },
  { id: "manual", label: "Manual", roles: ["receiver"] },
  { id: "trace", label: "Trace", roles: ["receiver", "supervisor"] },
  { id: "supervisor", label: "Supervisor", roles: ["supervisor"] },
  { id: "evidence", label: "Evidence", roles: ["receiver", "supervisor"] },
] as const;

function useHash(): [string, (h: string) => void] {
  const [hash, setHash] = useState(() => location.hash.replace("#/", "") || "receive");
  useEffect(() => {
    const on = () => setHash(location.hash.replace("#/", "") || "receive");
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return [hash, (h) => (location.hash = `#/${h}`)];
}

export function App() {
  const [config, setConfig] = useState<AppConfig | null>(null);
  const [me, setMe] = useState<LocalUser | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useHash();

  const loadMe = useCallback(async () => {
    try {
      setMe(await api<LocalUser>("/api/me"));
      setError(null);
    } catch (e) {
      setMe(null);
      setError((e as Error).message);
    }
  }, []);

  useEffect(() => {
    api<AppConfig>("/api/config")
      .then((c) => {
        setConfig(c);
        if ((c.app_env === "local" || c.public_demo) && !identity.get() && c.local_users.length) {
          identity.set((c.local_users.find((u) => u.role === "receiver") ?? c.local_users[0]).uid);
        }
        return loadMe();
      })
      .catch((e) => setError(`Server unreachable: ${(e as Error).message}`));
  }, [loadMe]);

  if (!config) return <div className="page">{error ?? "Loading…"}</div>;
  const site = me?.site_ids[0] ?? "sabzi-depot";
  const tabs = me ? TABS.filter((t) => (t.roles as readonly string[]).includes(me.role)) : [];
  const current = tabs.find((t) => t.id === tab)?.id ?? tabs[0]?.id;

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          PetiSetGo <span className="muted">· {site}</span>
        </div>
        {(config.app_env === "local" || config.public_demo) && (
          <div className="local-id" title="Emulator-only identity selector. The hosted app ignores it.">
            <span className="tag">LOCAL DEMO IDENTITY · emulator only</span>
            <select
              value={identity.get() ?? ""}
              onChange={(e) => {
                identity.set(e.target.value);
                loadMe();
              }}
              aria-label="Local demo identity"
            >
              {config.local_users.map((u) => (
                <option key={u.uid} value={u.uid}>
                  {u.display_name}
                </option>
              ))}
            </select>
            {me?.role === "supervisor" && config.uses_emulator && (
              <button
                className="link"
                onClick={() =>
                  confirm("Reset Sabzi Depot demo data in the emulator?") &&
                  api("/api/admin/reset", { body: {} }).then(() => location.reload()).catch((e) => setError(e.message))
                }
              >
                Reset demo data
              </button>
            )}
          </div>
        )}
      </header>
      <nav className="tabs" aria-label="Screens">
        {tabs.map((t) => (
          <button key={t.id} className={t.id === current ? "on" : ""} onClick={() => setTab(t.id)} aria-current={t.id === current ? "page" : undefined}>
            {t.label}
          </button>
        ))}
      </nav>
      {error && <div className="alert">{error}</div>}
      {me && (
        <main>
          {current === "receive" && <Receiver config={config} site={site} />}
          {current === "manual" && <Manual site={site} />}
          {current === "trace" && <Trace site={site} />}
          {current === "supervisor" && <Supervisor site={site} />}
          {current === "evidence" && <Evidence site={site} config={config} isSupervisor={me.role === "supervisor"} />}
        </main>
      )}
    </div>
  );
}
