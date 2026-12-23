import { useEffect, useRef, useState } from "react";
import { api, type Account, type MsgHeader, type SearchResult } from "../lib/api";
import { useLang } from "../lib/i18n";
import { listDate } from "../lib/mailview";
import { Modal } from "./Modal";

/** Ein Treffer ueber alle Konten hinweg: Konto + Ordner + die gefundenen Mails.
 *  (Der Server-Antworttyp heißt ebenfalls SearchResult — aus lib/api — und
 *  beschreibt die PRO-KONTO-Antwort mit ``items``; deshalb hier ein eigener Name.) */
type AccountHits = {
  account_id: number;
  account_label: string;
  /** Labels der Konten, die nicht geantwortet haben (Fehler oder Timeout). */
  failed: string[];
  incomplete: boolean;
  done: boolean;
  messages: MsgHeader[];
};

export function GlobalSearch({ accounts, onClose, onOpen }: {
  accounts: Account[];
  onClose: () => void;
  onOpen: (accountId: number, message: MsgHeader) => void;
}) {
  const { t } = useLang();
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<AccountHits[]>([]);
  const [loading, setLoading] = useState(false);
  const inputRef = useRef<HTMLInputElement>(null);
  const searchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Veraltete Antworten verwerfen (Vorbild ftSeqRef in Mail.tsx): jede Suche
  // bekommt eine Nummer; Antworten mit alter Nummer werden ignoriert — auch
  // noch laufende, wenn das Fenster schon geschlossen ist.
  const seqRef = useRef(0);
  const aliveRef = useRef(true);

  // Fokus auf das Eingabefeld beim Öffnen.
  useEffect(() => {
    inputRef.current?.focus();
    return () => { aliveRef.current = false; };
  }, []);

  // Debounce 600 ms; erst ab 2 Zeichen suchen (der Server lehnt kuerzer ab).
  useEffect(() => {
    if (searchTimer.current) clearTimeout(searchTimer.current);
    const q = query.trim();
    if (q.length < 2) {
      seqRef.current++;             // laufende Suche entwerten
      setHits([]);
      setLoading(false);
      return;
    }
    setLoading(true);
    searchTimer.current = setTimeout(async () => {
      const seq = ++seqRef.current;
      // Grundzustand: alle Konten laufen; Treffer werden SOFORT gezeigt, sobald
      // ein Konto fertig ist (ein Konto kann bis zu 25 s brauchen).
      const current: AccountHits[] = accounts.map((acc) => ({
        account_id: acc.id,
        account_label: acc.label || acc.email,
        failed: [], incomplete: false, done: false, messages: [],
      }));
      setHits([...current]);
      await Promise.allSettled(accounts.map(async (acc, i) => {
        try {
          const res = await api.get<SearchResult>(
            `/mail/${acc.id}/search?q=${encodeURIComponent(q)}&all_folders=true&limit=50`
          );
          if (seq !== seqRef.current || !aliveRef.current) return;
          current[i] = {
            ...current[i],
            messages: res.items || [],
            incomplete: res.timed_out,
            done: true,
          };
        } catch {
          if (seq !== seqRef.current || !aliveRef.current) return;
          current[i] = { ...current[i], failed: [current[i].account_label], done: true };
        }
        setHits([...current]);
      }));
      if (seq === seqRef.current && aliveRef.current) setLoading(false);
    }, 600);

    return () => {
      if (searchTimer.current) clearTimeout(searchTimer.current);
    };
  }, [query, accounts]);

  // Konto am Treffer mitführen: Mail-Nummern sind nur INNERHALB eines Kontos und Ordners eindeutig.
  const all = hits.flatMap((h) => h.messages.map((m) => ({ accountId: h.account_id, accountLabel: h.account_label, m })));
  const failedLabels = hits.flatMap((h) => h.failed);
  const incompleteLabels = hits.flatMap((h) => (h.incomplete ? [h.account_label] : []));
  const allDone = hits.length > 0 && hits.every((h) => h.done);

  return (
    <Modal label={t("globalSearch.title")} onClose={onClose}>
      <div className="modal card stack" style={{ gap: "1rem", width: "min(600px, 90vw)", maxHeight: "80vh" }}>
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

        {failedLabels.length > 0 && (
          <p className="err" style={{ margin: 0, fontSize: "0.85rem" }}>
            {t("globalSearch.failed", { accounts: failedLabels.join(", ") })}
          </p>
        )}
        {incompleteLabels.length > 0 && (
          <p className="muted" style={{ margin: 0, fontSize: "0.85rem" }}>
            {t("globalSearch.incomplete", { accounts: incompleteLabels.join(", ") })}
          </p>
        )}

        {/* Trefferliste scrollt; das Suchfeld bleibt sichtbar. */}
        <div className="stack" style={{ gap: "0.3rem", overflowY: "auto", minHeight: 0, flex: 1 }}>
          {all.map(({ accountId, accountLabel, m }) => (
            <button
              key={`${accountId}:${m.folder ?? ""}:${m.uid}`}
              type="button"
              className="mail-row"
              style={{ textAlign: "left", background: "var(--self-bg-1)", border: "none", borderRadius: "4px", padding: "0.4rem 0.6rem" }}
              onClick={() => onOpen(accountId, m)}
            >
              <span style={{ fontWeight: m.seen ? 400 : 600, flex: 1, overflow: "hidden", textOverflow: "ellipsis" }}>
                {m.subject || t("mail.noSubject")}
              </span>
              <span className="muted" style={{ fontSize: "0.8rem" }}>{m.from}</span>
              <span className="muted" style={{ fontSize: "0.8rem", whiteSpace: "nowrap" }}>{listDate(m.date)}</span>
              {accounts.length > 1 && <span className="muted" style={{ fontSize: "0.8rem", whiteSpace: "nowrap" }}>{accountLabel}</span>}
              {m.folder && (
                <span className="mail-folder-tag" title={m.folder}>{m.folder.split(/[/.]/).pop()}</span>
              )}
            </button>
          ))}
          {!loading && query.trim().length >= 2 && all.length === 0 && allDone && failedLabels.length === 0 && (
            <p className="muted">{t("globalSearch.noResults")}</p>
          )}
        </div>

        <p className="muted" style={{ fontSize: "0.8rem", margin: 0 }}>
          {t("globalSearch.hint")}
        </p>
      </div>
    </Modal>
  );
}