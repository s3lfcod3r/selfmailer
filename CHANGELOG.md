# 📰 Changelog

Newest version first. Full release notes are linked per version (mostly in German).
Neueste Version zuerst. Die ausführlichen Release-Notes sind je Version verlinkt.

> **⚠️ Update tip / Update-Hinweis:** Update backend/web **and** the Android APK together. ·
> Backend/Web **und** Android-APK gemeinsam aktualisieren.

---

## 1.103.1 · Build 145
- 🇬🇧 **“Load unchecked” removed from browser and app** – files that cannot be scanned and virus findings stay blocked. The error message now states the concrete reason: virus scanner unreachable, file too large to scan, or virus found. The folder export (mbox) names the affected mail in the error message (subject, UID, folder, sender). Old clients still sending the removed `ungeprueft` parameter are cleanly rejected while protection is active. Error responses also carry machine-readable `scan_reason`/`scan_status` fields.
- 🇩🇪 **„Ungeprüft laden“ aus Browser und App entfernt** – nicht prüfbare Dateien und Virusfunde bleiben gesperrt. Die Fehlermeldung nennt jetzt den konkreten Grund: Virenscanner nicht erreichbar, Datei zu groß zum Prüfen oder Virus gefunden. Der Ordner-Export (mbox) nennt die betroffene Mail in der Fehlermeldung (Betreff, UID, Ordner, Absender). Alte Clients, die weiterhin den entfernten Parameter `ungeprueft` senden, werden bei aktivem Schutz sauber abgelehnt. Fehlerantworten enthalten zusätzlich die maschinenlesbaren Felder `scan_reason`/`scan_status`.
- 🇬🇧 **Umlaut fix in mbox error messages** – subject and sender containing umlauts are now correctly decoded in the error message that identifies the affected mail during the folder export (mbox).
- 🇩🇪 **Umlaut-Fix in mbox-Fehlermeldungen** – Betreff und Absender mit Umlauten werden jetzt korrekt dekodiert, wenn die Fehlermeldung die betroffene Mail beim Ordner-Export (mbox) identifiziert.

## 1.102.0 · Server only (APK stays 1.101.0 · Build 143)
- 🇬🇧 **Security fix: both feed tokens are revoked after a password change** – after your own password change or an admin password reset, old read and write tokens are invalid and must be rotated again.
- 🇩🇪 **Sicherheitsfix: beide Feed-Token nach Passwortwechsel widerrufen** – nach eigenem Passwortwechsel oder Admin-Passwort-Reset sind alte Lese- und Schreib-Token ungültig und müssen neu rotiert werden.

## 1.101.0 · Build 143
- 🇬🇧 **Instant push without Firebase (issue #64)** – your server now sends notifications straight to the phone via Google Web Push. No Firebase project, no key file, works with the ready-made APK. Account, sender and subject are end-to-end encrypted. The app picks this by itself; under *Method* you can choose Web Push, Firebase, ntfy or “App checks every minute” by hand. An existing, working Firebase setup is left alone. Until the registration is confirmed the app keeps checking by itself.
- 🇩🇪 **Sofort-Push ohne Firebase (Issue #64)** – dein Server schickt Meldungen jetzt per Google Web-Push direkt ans Handy. Kein Firebase-Projekt, keine Schlüsseldatei, geht mit der fertigen APK. Konto, Absender und Betreff sind Ende-zu-Ende verschlüsselt. Die App wählt das selbst; unter *Verfahren* kannst du Web-Push, Firebase, ntfy oder „App prüft jede Minute“ von Hand festlegen. Eine funktionierende Firebase-Einrichtung bleibt unverändert. Bis die Anmeldung bestätigt ist, prüft die App selbst weiter.
- 🇬🇧 **Fixed: push arrived one mail late** – on some mail servers (seen with Dovecot) the background check did not see the newest mail on an open connection, so a notification was missing or showed the previous mail. This affected every push method.
- 🇩🇪 **Behoben: Push kam eine Mail zu spät** – bei manchen Mailservern (nachgewiesen mit Dovecot) sah die Hintergrund-Prüfung die neueste Mail über eine offene Verbindung noch nicht; die Meldung fehlte oder zeigte die vorherige Mail. Das betraf alle Push-Wege.
- 🇬🇧 **Test push tells the real reason** – e.g. “SenderId mismatch” or “Firebase is not set up on this server” instead of silence. The README now explains which method needs what.
- 🇩🇪 **Der Test-Push nennt den echten Grund** – z. B. „SenderId mismatch“ oder „Firebase ist auf diesem Server nicht eingerichtet“ statt Stille. Die README erklärt jetzt, welches Verfahren was braucht.

## 1.100.2 · Server only (APK stays 1.98.2 · Build 136)
- 🇬🇧 Dependencies: Dependabot PRs #63 + #56 applied – frontend minor/patch updates (dompurify 3.5.2 security release, vite 8.4.4, typescript 7.1.2, jsdom 31.3.0, @types/react 19.3.4, @vitejs/plugin-react 6.3.1) and new pinned node:24-alpine digest.
- 🇩🇪 Abhängigkeiten: Dependabot-PRs #63 + #56 übernommen – Frontend-Minor-/Patch-Updates (dompurify 3.5.2 Sicherheits-Release, vite 8.4.4, typescript 7.1.2, jsdom 31.3.0, @types/react 19.3.4, @vitejs/plugin-react 6.3.1) und neuer node:24-alpine-Digest.

## 1.100.1 · Server only (APK stays 1.98.2 · Build 136)
- 🇬🇧 Fix: search across all accounts (Ctrl+K) could open a message from the wrong account. It now always opens the one you clicked and shows its account.
- 🇩🇪 Fix: Die Suche über alle Konten (Strg+K) konnte eine Mail aus dem falschen Konto öffnen. Jetzt öffnet sich immer die angeklickte, und das Konto steht dabei.
- 🇬🇧 Fix: if the mail server refuses a label for many messages at once, the notice now states the correct number.
- 🇩🇪 Fix: Lehnt der Mailserver ein Label für viele Mails auf einmal ab, nennt die Meldung jetzt die richtige Zahl.

## 1.100.0 · Server only (APK stays 1.98.2 · Build 136)
- 🇬🇧 **Search all accounts at once** with Ctrl+K, across all folders.
- 🇩🇪 **Alle Konten auf einmal durchsuchen** mit Strg+K, über alle Ordner.
- 🇬🇧 **Label many messages at once**: select messages and pick a label in the selection bar. If the mail server refuses the label, SelfMailer says so.
- 🇩🇪 **Viele Mails auf einmal mit einem Label versehen**: Mails auswählen und in der Auswahlleiste ein Label wählen. Lehnt der Mailserver das Label ab, sagt SelfMailer das.
- 🇬🇧 **More keyboard shortcuts**: `?` shows an overview, `x` selects the open message, Shift+click selects a range, Esc clears the selection.
- 🇩🇪 **Mehr Tastenkürzel**: `?` zeigt eine Übersicht, `x` wählt die geöffnete Mail aus, Umschalt+Klick wählt einen Bereich, Esc hebt die Auswahl auf.
- 🇬🇧 Keyboard focus is visible again, confirmation prompts use SelfMailer's own dialogs, and accounts, users, notifications, contacts and calendar show when they are loading.
- 🇩🇪 Der Tastatur-Fokus ist wieder sichtbar, Rückfragen kommen in SelfMailers eigenen Fenstern, und Konten, Nutzer, Benachrichtigungen, Kontakte und Kalender zeigen an, wenn sie noch laden.
- 🇬🇧 Error messages from bulk actions (delete, mark read/unread, move) stay visible instead of disappearing immediately.
- 🇩🇪 Fehlermeldungen bei Sammelaktionen (Löschen, Als gelesen/ungelesen markieren, Verschieben) bleiben sichtbar, statt sofort zu verschwinden.
- 🇬🇧 **Limits per account** on the mail server: searches 30 per minute per account, plus limits for syncing (60/min), transferring (10/min) and migrating (10/5 min).
- 🇩🇪 **Obergrenzen je Konto** auf dem Mailserver: Suche 30 pro Minute je Konto, dazu Obergrenzen für Abgleich (60/Min.), Übertragen (10/Min.) und Umzug (10/5 Min.).
- 🇬🇧 Updated base image with current security fixes for system libraries.
- 🇩🇪 Aktualisiertes Basis-Image mit den aktuellen Sicherheitskorrekturen für Systembibliotheken.

## 1.99.3 · Server only (APK stays 1.98.2 · Build 136)
- 🇬🇧 Fix: changing a Google Calendar event from timed to all-day (or back) no longer fails with “Invalid start time”.
- 🇩🇪 Fix: Einen Google-Termin von „mit Uhrzeit“ auf ganztägig (oder zurück) zu ändern, scheitert nicht mehr mit „Invalid start time“.

## 1.99.2 · Server only (APK stays 1.98.2 · Build 136)
- 🇬🇧 **Security review of 5 Dec 2026**: no critical or high findings. The remaining points are hardened without changing anything for normal use in the LAN or over VPN.
- 🇩🇪 **Sicherheitsprüfung vom 05.12.2026**: keine kritischen oder hohen Funde. Die übrigen Punkte sind gehärtet, ohne dass sich im LAN oder über VPN etwas ändert.
- 🇬🇧 **Home-network targets only for the admin**: by default only the admin's accounts may use mail, calendar or ntfy servers with a private address (192.168.x, 10.x, VPN). Other users can no longer make the server connect to devices in your LAN. If your users need a mail server in the LAN, set `SELFMAILER_LAN_TARGETS=all`.
- 🇩🇪 **Ziele im Heimnetz nur für den Admin**: Standardmäßig dürfen nur die Konten des Admins Mail-, Kalender- oder ntfy-Server mit privater Adresse (192.168.x, 10.x, VPN) nutzen. Andere Nutzer können den Server nicht mehr Verbindungen zu Geräten in deinem LAN aufbauen lassen. Brauchen deine Nutzer einen Mailserver im LAN: `SELFMAILER_LAN_TARGETS=all` setzen.
- 🇬🇧 **Waiting time after wrong passwords**: after 5 failed logins from one address (50 in total for one name) there is a growing pause (30 s up to 15 min) instead of a hard lock, so nobody can lock you out.
- 🇩🇪 **Wartezeit nach falschen Passwörtern**: Nach 5 Fehlversuchen von einer Adresse (50 insgesamt je Name) folgt eine wachsende Pause (30 s bis 15 Min.) statt einer harten Sperre, damit dich niemand aussperren kann.
- 🇬🇧 **Warning on unencrypted access from outside**: the sign-in page warns when it is opened over HTTP from outside your own network. In the LAN/VPN nothing changes.
- 🇩🇪 **Warnung bei unverschlüsseltem Zugriff von außen**: Die Anmeldeseite warnt, wenn sie per HTTP von außerhalb deines Netzes geöffnet wird. Im LAN/VPN ändert sich nichts.
- 🇬🇧 **First setup only from your own network** unless `SELFMAILER_ADMIN_TOKEN` is set; the example secret is rejected; no developer CORS addresses by default.
- 🇩🇪 **Ersteinrichtung nur aus dem eigenen Netz**, außer `SELFMAILER_ADMIN_TOKEN` ist gesetzt; das Beispiel-Secret wird abgelehnt; keine Entwickler-CORS-Adressen mehr als Standard.
- 🇬🇧 **ntfy: sender and subject only if you want**: new switch under Notifications. Existing setups keep showing them, new ones only send “New email”.
- 🇩🇪 **ntfy: Absender und Betreff nur auf Wunsch**: neuer Schalter unter Benachrichtigungen. Bestehende Einrichtungen zeigen sie weiter, neue schicken nur „Neue E-Mail“.
- 🇬🇧 **DOMPurify 3.5.1**: update for two advisories published today (affects only an option SelfMailer does not use).
- 🇩🇪 **DOMPurify 3.5.1**: Update wegen zweier heute veröffentlichter Warnungen (betrifft nur eine Option, die SelfMailer nicht nutzt).
- 📄 [RELEASE-1.99.2.txt](docs/RELEASE-1.99.2.txt)

## 1.99.1 · Server only (APK stays 1.98.2 · Build 136)
- 🇬🇧 **Marking a mail no longer deletes anything**: setting read/star/labels used to send an EXPUNGE afterwards, which permanently removed every mail in that folder that another program (Outlook, Thunderbird, Apple Mail) had only marked for deletion. Now only the flag is set.
- 🇩🇪 **Markieren löscht nichts mehr**: Gelesen/Stern/Label setzen schickte hinterher ein EXPUNGE, das alle Mails des Ordners endgültig entfernte, die ein anderes Programm (Outlook, Thunderbird, Apple Mail) nur zum Löschen markiert hatte. Jetzt wird nur noch das Flag gesetzt.
- 🇬🇧 **Search with umlauts works**: server search for “Müller”, “Größe” and similar found nothing, and replies with umlauts in the subject were missing from conversations. Now searched as UTF-8.
- 🇩🇪 **Suche mit Umlauten funktioniert**: Die Server-Suche nach „Müller“, „Größe“ usw. fand nichts, und Antworten mit Umlaut im Betreff fehlten in Unterhaltungen. Jetzt wird in UTF-8 gesucht.
- 🇬🇧 **No more false “N new mails” pushes**: when the mail server briefly failed to answer a count, SelfMailer stored 0 and on the next good run reported old mails as new. Failed counts now keep the last known value; a failed folder list no longer empties the sidebar.
- 🇩🇪 **Keine falschen „N neue Mails“-Pushes mehr**: Hakte der Mailserver kurz beim Zählen, speicherte SelfMailer 0 und meldete beim nächsten guten Lauf alte Mails als neu. Gescheiterte Zählungen behalten jetzt den letzten bekannten Wert, eine gescheiterte Ordnerliste leert die Seitenleiste nicht mehr.
- 📄 [RELEASE-1.99.1.txt](docs/RELEASE-1.99.1.txt)

## 1.99.0 · Server only (APK stays 1.98.2 · Build 136)
- 🇬🇧 **Better spam filter, sender server is now known**: SelfMailer tells the spam filter (rspamd) which server a mail really came from. Before, SPF/DMARC checks misfired and many genuine mails (Google, shops) got penalty points. Test with 310 real mails: wrongly flagged as spam 15 → 5, grey zone 39 → 6.
- 🇩🇪 **Besserer Spamfilter, Absender-Server ist jetzt bekannt**: SelfMailer sagt dem Spamfilter (rspamd), von welchem Server eine Mail wirklich kam. Vorher schlugen SPF/DMARC falsch aus und viele echte Mails (Google, Shops) bekamen Minuspunkte. Test mit 310 echten Mails: fälschlich Spam 15 → 5, Grenzbereich 39 → 6.
- 🇬🇧 **Strict mode per account** (Accounts → Unknown senders, off by default): mail from senders you don't know yet goes to the folder “Unbekannt” instead of the inbox, without push. Either only suspicious mail (grey zone) or all of it. Known = contacts, people you wrote to, or who wrote to you before. Nothing is deleted.
- 🇩🇪 **Strenger Modus je Konto** (Konten → Unbekannte Absender, standardmäßig aus): Mails von Absendern, die du noch nicht kennst, landen im Ordner „Unbekannt“ statt im Posteingang, ohne Push. Wahlweise nur verdächtige (Grenzbereich) oder alle. Bekannt = Kontakte, Leute, denen du geschrieben hast oder die dir schon geschrieben haben. Gelöscht wird nichts.
- 🇬🇧 Fix: the spam button's learning step crashed in the background and did not report what it learned.
- 🇩🇪 Fix: Das Lernen am Spam-Knopf brach im Hintergrund mit einem Fehler ab und meldete nicht, was gelernt wurde.
- 📄 [RELEASE-1.99.0.txt](docs/RELEASE-1.99.0.txt)

## 1.98.8 · Build 142
- 🇬🇧 **APK: back to the well-tested 1.98.2 reading view** – conversations unfold like before (only the newest mail open), quotes hidden via CSS as before; the experimental quote detection from 1.98.4–1.98.7 is fully rolled back. The three small fixes from 1.98.3 (recipient fields, date validation, PDF memory limit) stay. ONE new rule for mails where the reply itself sits inside the quote area (Outlook/Thunderbird div.moz-cite-prefix) and there is no own text before it: nothing is hidden or cut – the mail is shown whole. 4 strict regression tests.
- 🇩🇪 **APK: zurueck zur bewaehrten Lese-Ansicht aus 1.98.2** – Unterhaltungen klappen wie vorher auf (nur die neueste Mail offen), Zitate werden wie vorher per CSS ausgeblendet; die experimentelle Zitat-Erkennung aus 1.98.4–1.98.7 ist vollstaendig zurueckgebaut. Die drei kleinen Fixes aus 1.98.3 (Empfaengerfelder, Datumspruefung, PDF-Speicherlimit) bleiben. EINE neue Regel fuer Mails, bei denen die Antwort im Zitat-Bereich steht (Outlook/Thunderbird div.moz-cite-prefix) und davor kein eigener Text steht: wird nichts ausgeblendet und nichts abgeschnitten – die Mail erscheint ganz. 4 strenge Regressionstests.

## 1.98.7 · Build 141
- 🇬🇧 **APK: quote trimming is more lenient for now** – the complex regex from 1.98.6 still cuts some normal sentences (like "am Montag um 10:30 Uhr schrieb ich dir schon"). For now we only ensure the mail is never shown empty; a proper fix with a different approach (HTML parser instead of regex) is planned for the next version.
- 🇩🇪 **APK: Zitat-Kuerzung ist vorerst nachsichtiger** – die komplexe Regex aus 1.98.6 schneidet weiterhin manche normalen Saetze falsch ab (z. B. "am Montag um 10:30 Uhr schrieb ich dir schon"). Vorerst stellen wir nur sicher, dass die Mail nie LEER angezeigt wird; ein echter Fix mit anderem Ansatz (HTML-Parser statt Regex) ist fuer die naechste Version geplant.

## 1.98.6 · Build 140
- 🇬🇧 **APK + Web: the quote header is recognised in more spellings** – two-digit years (“22.12.26”) and “hat … geschrieben” were not detected, so the old conversation stayed in the mail. When the reply itself sits inside a quote container (Outlook/Thunderbird div.moz-cite-prefix), the mail is now cut at that header instead of showing the whole thread again. Plain text like “Am Montag treffen wir uns” is still never cut (a year is required).
- 🇩🇪 **APK + Web: die Zitat-Kopfzeile wird in mehr Schreibweisen erkannt** – zweistellige Jahreszahlen („22.12.26“) und „hat … geschrieben“ wurden nicht erkannt, dadurch blieb der alte Verlauf in der Mail stehen. Steht die Antwort selbst in einem Zitat-Container (Outlook/Thunderbird div.moz-cite-prefix), wird jetzt an dieser Kopfzeile geschnitten statt die ganze Unterhaltung erneut zu zeigen. Normaler Text wie „Am Montag treffen wir uns“ wird weiterhin nie abgeschnitten (ein Jahr ist Pflicht).

## 1.98.5 · Build 139
- 🇬🇧 **APK: quoted text is now trimmed in the code, like the browser** – mails whose own answer sits inside a quote container (e.g. div.moz-cite-prefix, Outlook/Thunderbird) were fully hidden by CSS, leaving only the old quote visible. Now everything from the first quote container to the end is cut; if no real text remains, the whole mail is shown. Also: mails loaded afterwards (e.g. from Sent) now load their body too – before, only the spinner turned there.
- 🇩🇪 **APK: Zitate werden jetzt wie im Browser im CODE gekürzt** – Mails, deren eigene Antwort in einem Zitat-Container steht (z. B. div.moz-cite-prefix, Outlook/Thunderbird), wurden per CSS komplett ausgeblendet, es blieb nur das alte Zitat sichtbar. Jetzt wird ab dem ersten Zitat-Container bis zum Ende geschnitten; bleibt kein echter Text übrig, erscheint die ganze Mail. Außerdem: nachgeladene Mails (z. B. aus „Gesendet“) laden jetzt ebenfalls ihren Inhalt – vorher drehte sich dort nur der Ladekreis.

## 1.98.4 · Build 138
- 🇬🇧 **APK: every message in a conversation is now open** – the thread view no longer unfolds just the newest mail (which made your own reply look empty and misplaced); all bodies load automatically, as in the browser. Tapping a sender line still folds that single mail away.
- 🇩🇪 **APK: alle Nachrichten in einer Unterhaltung sind jetzt offen** – die Unterhaltungsansicht klappte nur die neueste Mail auf, wodurch die eigene Antwort leer und an der falschen Stelle wirkte; jetzt laden alle Inhalte automatisch, wie im Browser. Ein Tippen auf die Absenderzeile klappt weiterhin nur diese eine Mail zusammen.

## 1.98.3 · Build 137
- 🇬🇧 **APK: three small hardening fixes** – recipient fields now strip display names/brackets (“Anna <anna@x.de>” → pure address); calendar dialog validates date and time input before sending (previously “25:99” reached the API); the in-app PDF viewer caps memory (~120 MB) in addition to the page limit. Full code review of the app source: no critical issues found.
- 🇩🇪 **APK: drei kleine Härtungsfixes** – Empfängerfelder entfernen Anzeigenamen/Klammern („Anna <anna@x.de>“ → reine Adresse); der Termin-Dialog prüft Datum/Uhrzeit vor dem Senden (“25:99” kam bisher bis ans Server-API); der In-App-PDF-Viewer begrenzt zusätzlich zum Seitenlimit den Speicher (~120 MB). Komplette Code-Durchsicht der App-Quelle: keine kritischen Befunde.

## 1.98.2 · Build 136
- 🇬🇧 **Notifications show sender and subject on mobile data too**: the server now puts the preview into the Google push, encrypted for each phone with its own key (Google only sees unreadable text). The app decrypts it locally and no longer has to reach the server first, so “New e-mail” without details should be gone. Older apps keep the previous behaviour.
- 🇩🇪 **Benachrichtigungen zeigen Absender und Betreff auch unterwegs**: Der Server legt die Vorschau jetzt in den Google-Push, verschlüsselt für jedes Handy mit dessen eigenem Schlüssel (Google sieht nur unlesbaren Text). Die App entschlüsselt sie selbst und muss den Server nicht mehr erst erreichen, „Neue E-Mail“ ohne Angaben sollte damit verschwinden. Ältere Apps verhalten sich wie bisher.
- 📄 [RELEASE-1.98.2.txt](docs/RELEASE-1.98.2.txt)

## 1.98.1 · Server only (APK stays 1.97.8 · Build 134)
- 🇬🇧 **Security updates**: two known vulnerabilities in server libraries fixed (`dnspython` 2.9.2, `opentelemetry-api` 1.45.2), current Python base image; build tools updated (Vite 8.3.8, plugin-react 6.3.0, jsdom 31). No visible changes.
- 🇩🇪 **Sicherheitsupdates**: zwei bekannte Lücken in Server-Bibliotheken behoben (`dnspython` 2.9.2, `opentelemetry-api` 1.45.2), aktuelles Python-Basis-Image; Bauwerkzeuge aktualisiert (Vite 8.3.8, plugin-react 6.3.0, jsdom 31). Keine sichtbaren Änderungen.
- 📄 [RELEASE-1.98.1.txt](docs/RELEASE-1.98.1.txt)

## 1.98.0 · Server only (APK stays 1.97.8 · Build 134)
- 🇬🇧 **Embedded images are shown again**: logos, icons and QR codes that a mail carries inside itself (`cid:`, e.g. DHL order confirmations) appear in the reading view instead of broken image icons, and no longer show up as a row of “inline” attachments. Real attachments (PDF etc.) stay in the list. Mails opened before are fetched once more automatically.
- 🇩🇪 **Eingebettete Bilder werden wieder angezeigt**: Logos, Symbole und QR-Codes, die eine Mail selbst mitbringt (`cid:`, z. B. DHL-Auftragsbestätigungen), erscheinen in der Lese-Ansicht statt kaputter Bildsymbole und stehen nicht mehr als Reihe von „inline“-Anhängen da. Echte Anhänge (PDF usw.) bleiben in der Liste. Schon einmal geöffnete Mails werden dafür einmal automatisch neu geholt.
- 🇬🇧 Ko-fi link in the top bar and in Settings (tag v1.97.9).
- 🇩🇪 Ko-fi-Link oben und in den Einstellungen (Tag v1.97.9).
- 📄 [RELEASE-1.98.0.txt](docs/RELEASE-1.98.0.txt)

## 1.97.8 · Build 134
- 🇬🇧 **Dark reading mode, easier to read** (web and app): colored buttons (“View order”) keep a colored area instead of turning into plain link text, tracking pixels (1×1) are hidden, the light plate behind images only appears once images are loaded and is softer. In the app, blocked images show a dark placeholder instead of white boxes. Basis: 103 mails from 8 inboxes (75 had white boxes, 46 lost their buttons).
- 🇬🇧 APK: the “Message” title in the reading view's top bar is gone (only “N…” was left).
- 🇩🇪 **Dunkler Lesemodus besser lesbar** (Web und App): farbige Knöpfe („Bestellung ansehen“) behalten eine Fläche statt zu blassem Linktext zu werden, Zählpixel (1×1) werden ausgeblendet, die helle Platte hinter Bildern gibt es nur noch bei geladenen Bildern und dezenter. In der App zeigen blockierte Bilder einen dunklen Platzhalter statt weißer Kästen. Grundlage: 103 Mails aus 8 Posteingängen (75 mit weißen Kästen, 46 mit verlorenen Knöpfen).
- 🇩🇪 APK: der Titel „Nachricht“ in der oberen Leiste der Lese-Ansicht entfällt (es blieb nur „N…“).
- 📄 [RELEASE-1.97.8.txt](docs/RELEASE-1.97.8.txt)

## 1.97.7 · Build 133
- 🇬🇧 **APK: tidier reading view.** “Similar mails / Clean up”, Print and Block sender moved into a **⋮ menu** in the top bar (also per mail in the conversation view); the newsletter bar is a single slim line with an “Unsubscribe” text button; more compact header (smaller subject and avatar, sender address only when it differs from the name).
- 🇩🇪 **APK: aufgeräumte Lese-Ansicht.** „Ähnliche Mails / Aufräumen“, Drucken und Absender blockieren stehen im **⋮-Menü** der oberen Leiste (in der Unterhaltungsansicht je Mail); die Newsletter-Leiste ist eine schmale Zeile mit Textknopf „Abbestellen“; kompakterer Kopf (kleinerer Betreff und Avatar, Absenderadresse nur, wenn sie sich vom Namen unterscheidet).
- 🇩🇪 Server unverändert gegenüber 1.97.6 (nur Versionsnummer).
- 📄 [RELEASE-1.97.7.txt](docs/RELEASE-1.97.7.txt)

## 1.97.6 · Build 132
- 🇬🇧 **APK:** the unsubscribe bar is now a compact row — mail icon, “Newsletter” with a short info line, small “Unsubscribe” button on the right (before: a long sentence wrapped over three lines).
- 🇩🇪 **APK:** die Abmelde-Leiste ist jetzt eine kompakte Zeile – Brief-Symbol, „Newsletter“ mit kurzer Info-Zeile, kleiner Knopf „Abbestellen“ rechts (vorher ein langer Satz über drei Zeilen).
- 🇩🇪 Server unverändert gegenüber 1.97.5 (nur Versionsnummer).
- 📄 [RELEASE-1.97.6.txt](docs/RELEASE-1.97.6.txt)

## 1.97.5 · Build 131
- 🇬🇧 **APK: screenshots allowed by default again.** Build 128–130 blocked screenshots automatically while the app lock was on. Now there is a separate switch **Settings → Security → Block screenshots** (always visible, off by default); it also hides mail content in the app overview. The app lock itself is unchanged.
- 🇩🇪 **APK: Screenshots wieder standardmäßig erlaubt.** Build 128–130 sperrten Screenshots automatisch bei aktiver App-Sperre. Jetzt gibt es einen eigenen Schalter **Einstellungen → Sicherheit → Screenshots sperren** (immer sichtbar, Standard aus); er verbirgt auch den Mailinhalt in der App-Übersicht. Die App-Sperre selbst bleibt unverändert.
- 🇩🇪 Server unverändert gegenüber 1.97.4 (nur Versionsnummer).
- 📄 [RELEASE-1.97.5.txt](docs/RELEASE-1.97.5.txt)

## 1.97.4 · Build 130
- 🇬🇧 **APK:** new switch **Settings → Security → Allow screenshots** (only with the app lock on, off by default). The authenticity badge now only appears when something is wrong (“Possibly forged”), as in the web version — “Not verifiable” looked like a warning on genuine mail.
- 🇩🇪 **APK:** neuer Schalter **Einstellungen → Sicherheit → Screenshots erlauben** (nur bei aktiver App-Sperre, Standard aus). Das Echtheits-Kästchen erscheint nur noch, wenn etwas nicht stimmt („Evtl. gefälscht“), wie in der Web-Version – „Nicht prüfbar“ wirkte bei echten Mails wie eine Warnung.
- 🇩🇪 Server unverändert gegenüber 1.97.3 (nur Versionsnummer).
- 📄 [RELEASE-1.97.4.txt](docs/RELEASE-1.97.4.txt)

## 1.97.3 · Build 129
- 🇬🇧 🔒 **Spam & virus protection** — new tab **Settings → Security**, every switch **off** until you turn it on, and you can turn it off again at any time:
  - **Blocks for all accounts**: a sender blocked in one account is removed from all your accounts.
  - **One-click unsubscribe** for newsletters (RFC 8058): only https, only public addresses, with a warning for unverified senders; not offered in the spam folder.
  - **Virus scan of attachments** with your own **ClamAV** (`SELFMAILER_CLAMAV`): new mail is checked before it appears or pushes, infected mail goes to spam, infected downloads are blocked; never reports “clean” without a real scan.
  - **Spam filter** with **rspamd** (`SELFMAILER_RSPAMD_URL`): rates new mail, moves spam away and learns from the “Spam” button (`SELFMAILER_RSPAMD_CONTROLLER_URL` / `_PASSWORD`).
- 🇬🇧 Rules: new criteria **reply-to address** and **newsletter ID (List-Id)**, plus a **hit counter** per rule. README updated (features, blocking, security).
- 🇬🇧 Fix: the unsubscribe button was missing for senders that encode the header (RFC 2047, e.g. OpenAI via SendGrid) or send very long links (over 2000 characters). Mails opened before are fetched from the server once more.
- 🇬🇧 **APK:** the protection is now in the app too — unsubscribe bar with confirmation, red virus warning, “Load unchecked?” when ClamAV is not reachable, clear message for a blocked attachment. Fix: attachments in the conversation view did not open.
- 🇩🇪 🔒 **Spam- & Virenschutz** — neuer Reiter **Einstellungen → Sicherheit**, jeder Schalter **aus**, bis du ihn einschaltest, und jederzeit wieder abschaltbar:
  - **Sperren für alle Konten**: ein in einem Konto gesperrter Absender verschwindet aus allen deinen Konten.
  - **Abmelden mit einem Klick** für Newsletter (RFC 8058): nur https, nur öffentliche Adressen, Warnung bei ungeprüftem Absender; nicht im Spam-Ordner.
  - **Virenscan der Anhänge** mit deinem eigenen **ClamAV** (`SELFMAILER_CLAMAV`): neue Mails werden geprüft, bevor sie erscheinen oder pushen, infizierte Mails wandern in den Spam-Ordner, infizierte Downloads werden gesperrt; meldet nie „sauber" ohne echten Scan.
  - **Spamfilter** mit **rspamd** (`SELFMAILER_RSPAMD_URL`): bewertet neue Mails, verschiebt Spam und lernt mit dem „Spam"-Knopf (`SELFMAILER_RSPAMD_CONTROLLER_URL` / `_PASSWORD`).
- 🇩🇪 Regeln: neue Merkmale **Antwort-Adresse** und **Newsletter-Kennung (List-Id)** sowie ein **Trefferzähler** je Regel. README nachgezogen (Funktionen, Absender blockieren, Sicherheit).
- 🇩🇪 Fix: Der Abmelde-Knopf fehlte bei Absendern, die den Header kodieren (RFC 2047, z. B. OpenAI über SendGrid) oder sehr lange Links schicken (über 2000 Zeichen). Schon einmal geöffnete Mails werden dafür einmal neu vom Server geholt.
- 🇩🇪 **APK:** der Schutz ist jetzt auch in der App — Abmelde-Leiste mit Rückfrage, roter Virus-Hinweis, „Ungeprüft laden?", wenn ClamAV nicht erreichbar ist, klare Meldung bei gesperrtem Anhang. Fix: Anhänge in der Unterhaltungsansicht ließen sich nicht öffnen.
- 🇩🇪 Unraid: neue Felder für ClamAV/rspamd in der Vorlage — bei einem bestehenden Container die Variable `SELFMAILER_CLAMAV` von Hand ergänzen.
- 📄 [RELEASE-1.97.3.txt](docs/RELEASE-1.97.3.txt)

## 1.97.2 · Build 128
- 🇬🇧 **New mail right away: IMAP IDLE on the inbox.** The server reports new mail itself instead of SelfMailer polling every 2 minutes; the text of new mails is prefetched (not marked as read). Measured on a Gmail account: new mail in the list after 17–50 s instead of 136 s (the rest is Gmail's own IMAP delay), first open 15 ms instead of 3.9 s. Switch off with `SELFMAILER_IDLE=0` / `SELFMAILER_PREFETCH_NEW=0`.
- 🇬🇧 **Mail cache encrypted at rest** (subject, sender, preview, full text). Hardening: API responses `no-store`, container without Linux privileges (`no-new-privileges`, `cap-drop=ALL`), base images pinned by digest, Trivy image scan, translation with IP pinning.
- 🇬🇧 **APK:** forms in mails can no longer be submitted (phishing), attachments are deleted on logout, `FLAG_SECURE` while the app lock is on, release builds require the release key.
- 🇩🇪 **Neue Mails sofort: IMAP IDLE für den Posteingang.** Der Server meldet neue Mails selbst, statt dass SelfMailer alle 2 Minuten fragt; der Text neuer Mails wird vorgeladen (ohne Gelesen-Markierung). Gemessen an einem Gmail-Konto: neue Mail nach 17–50 s statt 136 s in der Liste (der Rest ist Gmails eigene IMAP-Verzögerung), erstes Öffnen 15 ms statt 3,9 s. Abschaltbar mit `SELFMAILER_IDLE=0` / `SELFMAILER_PREFETCH_NEW=0`.
- 🇩🇪 **Mail-Cache verschlüsselt** (Betreff, Absender, Vorschau, Volltext). Härtung: API-Antworten `no-store`, Container ohne Linux-Sonderrechte (`no-new-privileges`, `cap-drop=ALL`), Basis-Images per Digest, Trivy-Image-Scan, Übersetzung mit IP-Pinning.
- 🇩🇪 **APK:** Formulare in Mails lassen sich nicht mehr abschicken (Phishing), Anhänge werden beim Abmelden gelöscht, `FLAG_SECURE` bei aktiver App-Sperre, Release-Builds nur noch mit Release-Schlüssel.
- 🇩🇪 Unraid: für die neuen Rechte-Optionen `--security-opt=no-new-privileges --cap-drop=ALL` unter "Extra Parameters" ergänzen.
- 📄 [RELEASE-1.97.2.txt](docs/RELEASE-1.97.2.txt)

## 1.97.1 · Build 127
- 🇬🇧 **APK: new encrypted storage.** Login token, drafts and personal data now live in an own Android-Keystore store (AES-256-GCM, names hidden via HMAC) instead of the no-longer-maintained `EncryptedSharedPreferences`. Existing data is migrated automatically on first start; the old store is deleted only after a successful write.
- 🇬🇧 Web foundations updated: React 19, Vite 8, TypeScript 7 (no visible changes). Android source patches removed from the public repository.
- 🇩🇪 **APK: neuer verschlüsselter Speicher.** Login-Token, Entwürfe und persönliche Daten liegen jetzt in einem eigenen Android-Keystore-Speicher (AES-256-GCM, Namen per HMAC verschleiert) statt im nicht mehr gepflegten `EncryptedSharedPreferences`. Bestehende Daten werden beim ersten Start automatisch übernommen; der alte Speicher wird erst nach erfolgreichem Schreiben gelöscht.
- 🇩🇪 Web-Grundlagen aktualisiert: React 19, Vite 8, TypeScript 7 (keine sichtbaren Änderungen). Android-Quellpatches aus dem öffentlichen Repository entfernt.
- 📄 [RELEASE-1.97.1.txt](docs/RELEASE-1.97.1.txt)

## 1.97.0 · Build 125
- 🇬🇧 **APK:** HTTPS with an own CA (user-installed certificates are trusted), mail view no longer loads external CSS/fonts without permission, printing no longer loads blocked remote images (tracking).
- 🇩🇪 **APK:** HTTPS mit eigener CA (vom Nutzer installierte Zertifikate), Mail-Ansicht lädt ohne Freigabe kein externes CSS/keine Schriften mehr, Drucken lädt keine blockierten externen Bilder mehr (Tracking).
- 🇬🇧 **Security release.** IMAP certificates are now verified (before: any certificate was accepted), with an optional per-account fingerprint for self-signed LAN servers · CSRF protection for cookie sessions · scheduled mails encrypted at rest, backups/DB readable by the container user only · certifi without the compromised emSign CA.
- 🇬🇧 **HTTP stays the default, HTTPS is your choice:** cookie mode `auto` (HTTP in the LAN and HTTPS side by side), reverse-proxy support (`SELFMAILER_TRUSTED_PROXIES`), optional HSTS, optional HTTPS directly in the container (port 8443).
- 🇬🇧 Operations: configurable backup folder, app code read-only in the container, blocking dependency audits + weekly audit + Dependabot.
- 🇩🇪 **Sicherheitsrelease.** IMAP-Zertifikate werden geprüft (vorher wurde jedes akzeptiert), optional mit Fingerprint pro Konto für selbstsignierte LAN-Server · CSRF-Schutz für Cookie-Sitzungen · geplante Mails verschlüsselt, Backups/DB nur für den Container-Nutzer lesbar · certifi ohne die kompromittierte emSign-CA.
- 🇩🇪 **HTTP bleibt Standard, HTTPS ist wählbar:** Cookie-Modus `auto` (HTTP im LAN und HTTPS gleichzeitig), Reverse-Proxy-Unterstützung (`SELFMAILER_TRUSTED_PROXIES`), optional HSTS, optional HTTPS direkt im Container (Port 8443).
- 🇩🇪 Betrieb: Backup-Ordner wählbar, App-Code im Container schreibgeschützt, blockierende Abhängigkeitsprüfung + wöchentlicher Audit + Dependabot.
- 📄 [RELEASE-1.97.0.txt](docs/RELEASE-1.97.0.txt)

## 1.96.9 · Build 123
- 🇬🇧 Cleanup dialog reworked (web + APK): search and results scroll separately from the fixed action bar; preview appears right after searching; web checkboxes sit next to their labels again.
- 🇩🇪 Aufräumdialog überarbeitet (Web + APK): Suche und Trefferliste scrollen getrennt vom festen Aktionsbereich; Vorschau direkt nach der Suche; Checkboxen im Web stehen wieder neben ihrem Text.
- 📄 [RELEASE-1.96.9.txt](docs/RELEASE-1.96.9.txt)

## 1.96.8 · Build 121
- 🇬🇧 Optional automatic **two-way contact sync** for explicitly selected, linked contacts — with duplicate check and conflict detection.
- 🇩🇪 Optionaler automatischer **Kontakt-Sync in beide Richtungen** für ausgewählte, verknüpfte Kontakte — mit Duplikatprüfung und Konflikterkennung.
- 📄 [RELEASE-1.96.8.txt](docs/RELEASE-1.96.8.txt)

## 1.96.7 · Build 119
- 🇬🇧 **Export SelfMailer contacts to the phone** with selection, search filter, duplicate preview and explicit confirmation. Existing phone contacts are never overwritten.
- 🇩🇪 **SelfMailer-Kontakte aufs Handy exportieren** mit Auswahl, Suchfilter, Duplikatvorschau und ausdrücklicher Bestätigung. Vorhandene Handykontakte werden nie überschrieben.
- 📄 [RELEASE-1.96.7.txt](docs/RELEASE-1.96.7.txt)

## 1.96.6 · Build 117
- 🇬🇧 Fixed phone-contact import in the APK: the import button now lives in a fixed bottom bar (was cut off on small screens).
- 🇩🇪 Handykontaktimport in der APK korrigiert: der Import-Button liegt jetzt in der festen unteren Leiste (war auf kleinen Bildschirmen abgeschnitten).
- 📄 [RELEASE-1.96.6.txt](docs/RELEASE-1.96.6.txt)

## 1.96.5 · Build 115
- 🇬🇧 Dedicated **contacts area** in the APK; selective phone-contact import with duplicate detection; calendar agenda (today + 7 days) with reminders.
- 🇩🇪 Eigener **Kontaktbereich** in der APK; gezielter Handykontakt-Import mit Duplikaterkennung; Kalender-Agenda (heute + 7 Tage) mit Erinnerungen.
- 📄 [RELEASE-1.96.5.txt](docs/RELEASE-1.96.5.txt)

## 1.96.4 · Build 113
- 🇬🇧 **Mailbox cleanup**: find similar mail by sender, domain, subject, keyword or label; preview before moving; saved search views; rules for future mail.
- 🇩🇪 **Postfach aufräumen**: ähnliche Mails nach Absender, Domain, Betreff, Stichwort oder Label finden; Vorschau vor dem Verschieben; gespeicherte Suchansichten; Regeln für künftige Mails.
- 📄 [RELEASE-1.96.4.txt](docs/RELEASE-1.96.4.txt)

## 1.96.3 · Build 111
- 🇬🇧 Unsent Android **drafts are kept** (encrypted locally); list position remembered; quick filters and conversation view.
- 🇩🇪 Ungesendete Android-**Entwürfe bleiben erhalten** (lokal verschlüsselt); Listenposition wird gemerkt; Schnellfilter und Unterhaltungsansicht.
- 📄 [RELEASE-1.96.3.txt](docs/RELEASE-1.96.3.txt)

## 1.96.2 · Build 109
- 🇬🇧 🔒 Logout permanently revokes the session; transactional data cleanup; DAV credentials stay bound to their origin; updated APK.
- 🇩🇪 🔒 Logout widerruft die Sitzung dauerhaft; transaktionale Datenbereinigung; DAV-Zugangsdaten bleiben am Origin; aktualisierte APK.
- 📄 [RELEASE-1.96.2.txt](docs/RELEASE-1.96.2.txt)

## 1.96.0 · September 2026 🔒
- 🇬🇧 Security update after the third code review: revocable logins, feed tokens stored as hashes, CSP/DOMPurify on the read path, IMAP/SMTP IP pinning. **Requires re-login and new subscription URLs.**
- 🇩🇪 Sicherheitsupdate nach der dritten Code-Durchsicht: widerrufbare Anmeldungen, Feed-Tokens als Hash, CSP/DOMPurify beim Lesen, IMAP/SMTP-IP-Pinning. **Neu anmelden und Abo-URLs neu einrichten.**
- 📄 [SICHERHEIT-1.96.0.md](docs/SICHERHEIT-1.96.0.md)

## 1.95.5 · Build 105
- 🇬🇧 Gmail/IMAP: backoff after "busy" responses, bounded live counts, fewer IMAP round trips when opening a message.
- 🇩🇪 Gmail/IMAP: Wartezeit nach „busy“-Antworten, begrenzte Live-Zählungen, weniger IMAP-Befehle beim Öffnen einer Nachricht.
- 📄 [GMAIL-SYNC-1.95.5.md](docs/GMAIL-SYNC-1.95.5.md)

## 1.95.4
- 🇬🇧 Post-login IMAP capabilities are detected, so native MOVE and CONDSTORE are used.
- 🇩🇪 IMAP-Funktionen nach dem Login werden erkannt, dadurch werden natives MOVE und CONDSTORE genutzt.
- 📄 [IMAP-CAPABILITIES.md](docs/IMAP-CAPABILITIES.md)

## 1.95.3
- 🇬🇧 Privacy-preserving mail timing diagnostics (server only, no new APK).
- 🇩🇪 Datensparsame Diagnose der Mail-Laufzeiten (nur Server, keine neue APK).
- 📄 [MAIL-TIMING.md](docs/MAIL-TIMING.md)

## 1.95.2
- 🇬🇧 IMAP connection-pool fixes for Gmail and other providers (server only, APK 1.95.1 stays compatible).
- 🇩🇪 Korrekturen am IMAP-Verbindungspool für Gmail und andere Anbieter (nur Server, APK 1.95.1 bleibt kompatibel).
- 📄 [GMAIL-POOL-1.95.2.md](docs/GMAIL-POOL-1.95.2.md)

## 1.95.1 · Build 104
- 🇬🇧 Bugfix and security update for web and backend: safer note drafts, lighter note overview.
- 🇩🇪 Bugfix- und Sicherheitsupdate für Web und Backend: sicherere Notizentwürfe, schlankere Notizübersicht.
- 📄 [BROWSER-FIXES-1.95.1.md](docs/BROWSER-FIXES-1.95.1.md)

## 1.95.0 · Build 103
- 🇬🇧 Performance for Gmail and slow IMAP accounts (sync time budget, connection pool usage).
- 🇩🇪 Performance für Gmail und langsame IMAP-Konten (Zeitbudget beim Sync, Nutzung des Verbindungspools).
- 📄 [GMAIL-PERFORMANCE-1.95.0.md](docs/GMAIL-PERFORMANCE-1.95.0.md)

## 1.94.0 · September 2026 🔒
- 🇬🇧 Coordinated security and performance fixes for backend, web and Android (mail identity via UIDVALIDITY + UID).
- 🇩🇪 Koordinierte Sicherheits- und Performance-Korrekturen für Backend, Web und Android (Mail-Identität über UIDVALIDITY + UID).
- 📄 [SECURITY-UPDATE-2026-09.md](docs/SECURITY-UPDATE-2026-09.md)
