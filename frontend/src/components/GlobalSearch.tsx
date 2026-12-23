import { useEffect, useRef, useState } from "react";
import { api, type Account, type MsgHeader } from "../lib/api";
import { useLang } from "../lib/i18n";
import { Modal } from "./Modal";

type SearchResult = {
  account_id: number;
  account_label: string;
  folder: string;
  messages: MsgHeader[];
};

export function GlobalSearch({ accounts, onClose }: { accounts: Account[]; onClose: () => void }) {
  const { t } = useLang();
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SearchResult[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);
  const searchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  // Fokus auf das Eingabefeld beim Öffnen
  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  // Suche mit Debounce (300ms)
  useEffect(() => {
    if (searchTimer.current) clearTimeout(searchTimer.current);
    if (!query.trim()) {
      setResults([]);
      setError("");
      return;
    }

    searchTimer.current = setTimeout(async () => {
      setLoading(true);
      setError("");
      try {
        // Suche in allen Konten parallel
        const searches = accounts.map(async (acc) => {
          try {
            const res = await api.get<{ results: MsgHeader[]; truncated: boolean }>(
              `/mail/${acc.id}/search?q=${encodeURIComponent(query)}&all_folders=true&limit=20`
            );
            return {
              account_id: acc.id,
              account_label: acc.label || acc.email,
              folder: "All Folders",
              messages: res.results || [],
            };
          } catch {
            return null;
          }
        });

        const settled = await Promise.allSettled(searches);
        const successful = settled
          .filter((r): r is PromiseFulfilledResult<SearchResult | null> => r.status === "fulfilled")
          .map((r) => r.value)
          .filter((r): r is SearchResult => r !== null && r.messages.length > 0);

        setResults(successful);
      } catch (e) {
        setError((e as Error).message);
      } finally {
        setLoading(false);
      }
    }, 300);

    return () => {
      if (searchTimer.current) clearTimeout(searchTimer.current);
    };
  }, [query, accounts]);

  const totalResults = results.reduce((sum, r) => sum + r.messages.length, 0);

  return (
    <Modal label={t("globalSearch.title")} onClose={onClose}>
      <div className="stack" style={{ gap: "1rem", width: "min(600px, 90vw)", maxHeight: "80vh" }}>
        <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
          <h2 style={{ margin: 0, fontSize: "1.2rem" }}>🔍 {t("globalSearch.title")}</h2>
          <button type="button" className="ghost" onClick={onClose} aria-label={t("common.close")}>✕</button>
        </div>

        <input
          ref={inputRef}
          type="text"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={t("globalSearch.placeholder")}
          data-modal-focus
          style={{
            width: "100%",
            padding: "0.6rem 0.8rem",
            fontSize: "1rem",
            border: "1px solid var(--self-line)",
            borderRadius: "6px",
            background: "var(--self-bg-2)",
            color: "var(--self-text)",
          }}
        />

        {loading && <p className="muted">{t("common.loading")}</p>}
        {error && <p className="err">{error}</p>}

        {!loading && !error && query && totalResults === 0 && (
          <p className="muted">{t("globalSearch.noResults")}</p>
        )}

        {!loading && results.length > 0 && (
          <div className="stack" style={{ gap: "1rem", overflowY: "auto", flex: 1 }}>
            <p className="muted" style={{ fontSize: "0.85rem" }}>
              {t("globalSearch.found", { count: totalResults })}
            </p>
            {results.map((result) => (
              <div key={result.account_id} className="stack" style={{ gap: "0.5rem" }}>
                <div className="label">
                  {result.account_label} · {result.folder}
                </div>
                <div className="stack" style={{ gap: "0.3rem" }}>
                  {result.messages.slice(0, 5).map((msg) => (
                    <div
                      key={msg.uid}
                      className="row"
                      style={{
                        padding: "0.4rem 0.6rem",
                        background: "var(--self-bg-1)",
                        borderRadius: "4px",
                        fontSize: "0.9rem",
                      }}
                    >
                      <span style={{ fontWeight: msg.seen ? 400 : 600, flex: 1, overflow: "hidden", textOverflow: "ellipsis" }}>
                        {msg.subject || t("mail.noSubject")}
                      </span>
                      <span className="muted" style={{ fontSize: "0.8rem", whiteSpace: "nowrap" }}>
                        {msg.from.split("@")[0]}
                      </span>
                    </div>
                  ))}
                  {result.messages.length > 5 && (
                    <p className="muted" style={{ fontSize: "0.8rem", margin: 0 }}>
                      +{result.messages.length - 5} more…
                    </p>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}

        <p className="muted" style={{ fontSize: "0.8rem", margin: 0 }}>
          {t("globalSearch.hint")}
        </p>
      </div>
    </Modal>
  );
}