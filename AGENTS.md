# AGENTS.md — selfmailer

Kurze Orientierung für KI-Assistenten. **Diese Datei zuerst lesen, nicht die große README.**
Zum Finden: `rg -n "BEGRIFF"`. Große Dateien nur zeilenweise lesen (`sed -n`).

## Was ist das?
E-Mail-Programm zum Selbsthosten: Web-App und native Android-App, mit Kalender, Kontakten, Spam- und Virenschutz.

## Aufbau
- `backend/app/`: FastAPI + SQLite, Start in `main.py` (enthält `APP_VERSION`).
- `frontend/src/`: React + Vite, Start in `App.tsx`, Mail-Ansicht in `pages/Mail.tsx`.
- `_android-src/`: Android-App in Kotlin/Compose, keine eingebettete Webseite (nur lokal).

## Ablauf bei jeder Änderung
1. Stand holen (`git fetch`, `git status -sb`). „behind“ heißt: erst nachholen, dann ändern.
2. Kleinste nötige Änderung, danach die Tests unten.
3. Neue Versionsnummer, überall gleich: `APP_VERSION` in `backend/app/main.py`, `frontend/package.json`, Badge in `README.md`, bei App-Änderung `build.gradle.kts`. Oben in `CHANGELOG.md` eine Zeile 🇬🇧 und eine 🇩🇪.
4. Hochladen nur, wenn der Besitzer es ausdrücklich sagt. Das Container-Image baut GitHub nach dem Push auf `main`, nie lokal für den Betrieb.

## Testen
- Server: `cd backend && python -m pytest -q`.
- Web: `cd frontend && npm ci && npx tsc --noEmit && npm test && npm run build`.
- Dasselbe läuft nach dem Push in `ci.yml` und `security-audit.yml`; beides muss grün sein.

## Regeln und Fallen
- **Web und App gehören zusammen.** Bei jeder neuen oder geänderten Funktion prüfen, ob die andere Seite sie auch braucht, und beides zusammen herausgeben.
- **Virenschutz nicht lockern:** Was nicht geprüft werden kann, bleibt gesperrt. Kein „Ungeprüft laden“ anbieten. Die Meldung nennt den Grund.
- Es gibt zwei Feed-Schlüssel: einen nur zum Lesen (steckt in Abo-Adressen) und einen zum Schreiben. Nie vermischen.
- Automatisches Nachladen darf eine laufende Suche nicht überschreiben.
- Betreff und Absender immer richtig dekodieren: mit Umlauten, leerem Betreff und sehr langen Namen testen.
- `SELFMAILER_SECRET` nie ändern: gespeicherte Postfach-Zugänge wären danach unlesbar.
- Das Repo ist öffentlich: **nie** echte Mails, Namen oder Adressen in Tests, Commits oder Berichte. Alles erfinden.

## Android-App
- Quellcode nur lokal in `_android-src/`. Nie auf GitHub, auch nicht mit `git add -f`. Dorthin kommt nur die fertige APK als Release.
- Bauen, prüfen, bedienen und testen mit den APK-Werkzeugen (`apk_bauen`, `apk_pruefen`, `apk_ansehen`, `apk_testen`), nie mit einem eigenen Gradle-Container.
- `enableV1Signing = true` in `app/build.gradle.kts` muss bleiben, sonst lässt sich die App auf alten Geräten nicht installieren.
- Neue App-Version: `versionCode` +1 und `versionName` neu. Signatur-Schlüssel nie ändern.
- Testdaten für den Emulator: `_android-src/testdaten/ansehen.json`, nur Erfundenes.
- `_android-src/` hat einen eigenen, rein lokalen git-Verlauf ohne Gegenstelle. Nie eine anlegen.

## Nie hochladen
- Nie ins Repo: Passwörter, Schlüssel, Tokens, `.env`, Datenbanken, echte Nutzerdaten, private Adressen.
