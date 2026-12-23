import { useEffect, useState } from "react";
import { Modal } from "./Modal";

type Shortcut = { keys: string; description: string; category: string };

const SHORTCUTS: Shortcut[] = [
  { keys: "/", description: "Search focus", category: "Navigation" },
  { keys: "c", description: "Compose new mail", category: "Actions" },
  { keys: "x", description: "Mark current mail", category: "Selection" },
  { keys: "Esc", description: "Clear selection / close dialog", category: "Selection" },
  { keys: "Shift+Click", description: "Range select (last → current row)", category: "Selection" },
  { keys: "r", description: "Reply", category: "Mail" },
  { keys: "f", description: "Forward", category: "Mail" },
  { keys: "u", description: "Toggle read/unread", category: "Mail" },
  { keys: "e / Del", description: "Delete mail", category: "Mail" },
];

/** Overlay mit allen Tastaturkürzeln — öffnet sich mit ? (außerhalb von Eingabefeldern). */
export function ShortcutHelp() {
  const [open, setOpen] = useState(false);

  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key !== "?" || e.ctrlKey || e.metaKey || e.altKey) return;
      const el = e.target as HTMLElement | null;
      if (el?.isContentEditable || el?.tagName === "INPUT" || el?.tagName === "TEXTAREA" || el?.tagName === "SELECT") return;
      e.preventDefault();
      setOpen((v) => !v);
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, []);

  if (!open) return null;

  const categories = Array.from(new Set(SHORTCUTS.map((s) => s.category)));

  return (
    <Modal label="Keyboard shortcuts" onClose={() => setOpen(false)}>
      <div className="stack" style={{ gap: "1rem", width: "min(460px, 90vw)" }}>
        <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
          <h2 style={{ margin: 0, fontSize: "1.1rem" }}>⌨️ Keyboard Shortcuts</h2>
          <button type="button" className="ghost" data-modal-focus onClick={() => setOpen(false)} aria-label="Close">✕</button>
        </div>
        {categories.map((cat) => (
          <div key={cat}>
            <div className="label" style={{ marginBottom: "0.4rem" }}>{cat}</div>
            <div className="stack" style={{ gap: "0.35rem" }}>
              {SHORTCUTS.filter((s) => s.category === cat).map((s) => (
                <div key={s.keys} className="row" style={{ justifyContent: "space-between", gap: "1rem" }}>
                  <code style={{ background: "var(--self-bg-2)", padding: "0.15rem 0.5rem", borderRadius: "4px", fontSize: "0.85rem", whiteSpace: "nowrap" }}>
                    {s.keys}
                  </code>
                  <span style={{ fontSize: "0.9rem" }}>{s.description}</span>
                </div>
              ))}
            </div>
          </div>
        ))}
        <p className="muted" style={{ fontSize: "0.8rem", margin: 0 }}>
          Press <code>?</code> anytime to open this overview.
        </p>
      </div>
    </Modal>
  );
}