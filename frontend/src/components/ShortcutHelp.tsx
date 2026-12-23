import { useEffect, useState } from "react";
import { useLang } from "../lib/i18n";
import type { TKey } from "../lib/i18n/types";
import { Modal } from "./Modal";

type Shortcut = { keys: string; text: TKey };
type Group = { title: TKey; items: Shortcut[] };

const GROUPS: Group[] = [
  { title: "shortcuts.navigation", items: [
    { keys: "/", text: "shortcuts.search" },
    { keys: "Ctrl+K", text: "shortcuts.globalSearch" },
    { keys: "?", text: "shortcuts.help" },
  ] },
  { title: "shortcuts.actions", items: [
    { keys: "c", text: "shortcuts.compose" },
  ] },
  { title: "shortcuts.selection", items: [
    { keys: "x", text: "shortcuts.mark" },
    { keys: "Shift+🖱", text: "shortcuts.range" },
    { keys: "Esc", text: "shortcuts.clear" },
  ] },
  { title: "shortcuts.openMail", items: [
    { keys: "r", text: "shortcuts.reply" },
    { keys: "f", text: "shortcuts.forward" },
    { keys: "u", text: "shortcuts.toggleRead" },
    { keys: "e / Del", text: "shortcuts.delete" },
  ] },
];

/** Overlay mit allen Tastaturkürzeln — öffnet sich mit ? (außerhalb von Eingabefeldern). */
export function ShortcutHelp() {
  const { t } = useLang();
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

  return (
    <Modal label={t("shortcuts.title")} onClose={() => setOpen(false)}>
      <div className="modal card stack" style={{ gap: "1rem", width: "min(460px, 90vw)" }}>
        <div className="row" style={{ justifyContent: "space-between", alignItems: "center" }}>
          <h2 style={{ margin: 0, fontSize: "1.1rem" }}>⌨️ {t("shortcuts.title")}</h2>
          <button type="button" className="ghost" data-modal-focus onClick={() => setOpen(false)} aria-label={t("common.close")}>✕</button>
        </div>
        {GROUPS.map((group) => (
          <div key={group.title}>
            <div className="label" style={{ marginBottom: "0.4rem" }}>{t(group.title)}</div>
            <div className="stack" style={{ gap: "0.35rem" }}>
              {group.items.map((s) => (
                <div key={s.keys} className="row" style={{ justifyContent: "space-between", gap: "1rem" }}>
                  <code style={{ border: "1px solid var(--self-line)", padding: "0.15rem 0.5rem", borderRadius: "4px", fontSize: "0.85rem", whiteSpace: "nowrap" }}>
                    {s.keys}
                  </code>
                  <span style={{ fontSize: "0.9rem", textAlign: "right" }}>{t(s.text)}</span>
                </div>
              ))}
            </div>
          </div>
        ))}
      </div>
    </Modal>
  );
}
