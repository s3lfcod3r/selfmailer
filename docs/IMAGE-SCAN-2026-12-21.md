# Image-Scan 2026-12-21: Befund + akzeptierte Rest-Treffer

## Ausgangslage
Trivy-Scan von `ghcr.io/s3lfcod3r/selfmailer:latest` (Debian-13-Basis,
`python:3.13-slim`, non-root appuser 99:100).

- Vorher: **63** Treffer (nur CRITICAL/HIGH), 0 CRITICAL
- Nachher: **51** Treffer, 0 CRITICAL
- Behoben durch neuen Basis-Digest + `apt-get upgrade` im Runtime-Stage:
  - glibc CVE-2026-136270 (PrivEsc via OUTPUT_CHARSET, libc-bin/libc6)
  - openssl CVE-2026-107494 + CVE-2026-124709 (QUIC-DoS, libssl3t64)

## Akzeptierte Rest-Treffer (kein Debian-13-Fix verfügbar)
Alle folgenden CVEs haben aktuell `fix: -` (keine Patch-Version in Debian 13).
Ein `apt-get upgrade` kann nichts mehr holen; sie verschwinden erst, wenn
Debian Patches nachliefert oder der Basis-Digest auf ein neueres Release
wechselt. Relevanz im Container-Kontext ist jeweils gering, weil die App als
non-root-User ohne Mount-Helfer, systemd oder FTS5 läuft.

| CVE | Paket(e) | Thema | Warum akzeptiert |
|-----|----------|-------|------------------|
| CVE-2026-76642 | bsdutils, libblkid1, liblastlog2-2, libmount1, libsmartcols1, libuuid1, login | util-linux: externer Mount-Helfer läuft mit Root-Rechten | Kein Mount-Helfer im Container aktiv; App läuft non-root |
| CVE-2026-78408 | (wie oben) | util-linux: nsenter --join-cgroup | nsenter nicht im Einsatz |
| CVE-2026-78409 | (wie oben) | util-linux: X-mount.subdir Symlink-Escape | Keine X-Mount-Operationen |
| CVE-2026-78410 | (wie oben) | util-linux: bind mounts pinnen Source nicht | Keine restrictiven Bind-Mounts |
| CVE-2026-91094 | dpkg | quilt: Datei-Modifikation via Symlink-Traversal | Kein quilt/Build-Zeug zur Laufzeit |
| CVE-2026-54369 | libacl1 | acl: Symlink-PrivEsc | ACLs werden im Container nicht genutzt |
| CVE-2026-119373 | libsqlite3-0 | FTS5: DoS via Heap-Overflow | App nutzt kein FTS5 |
| CVE-2026-119374 | libsqlite3-0 | FTS5: Code-Exec via korruptem Index | Wie oben |
| CVE-2026-119379 | libsqlite3-0 | Session-Changesets: Code-Exec | Wie oben |
| CVE-2026-119586 | libsqlite3-0 | .recover: Command-Exec | Wie oben |
| CVE-2026-154739 | libsqlite3-0 | FTS5 NEAR: Heap-Overflow | Wie oben |
| CVE-2026-154740 | libsqlite3-0 | FTS5: Heap-Overflow | Wie oben |
| CVE-2026-16742 | libsystemd0, libudev1 | systemd-homed: PrivEsc via fehlender Signatur-Check | Kein systemd-homed im Container |
| CVE-2025-69720 | libncursesw6, libtinfo6 | ncurses: Buffer-Overflow | NCurses wird von der App nicht interaktiv genutzt |

## Regeln für künftige Scans
1. Diese Liste gilt als **bewusst akzeptiert** (Stand 2026-12-21, Sven).
2. Bei jedem neuen Image-Scan: nur **neue** CVEs oder CVEs **mit verfügbarem
   Fix** melden, die hier gelisteten als bekannt werten.
3. Sobald Debian Patches liefert oder ein neuer Slim-Digest die Pakete
   enthält: Paket aus der Liste streichen und den Digest/Upgrade nachziehen.

## Wie der Scan lief
`sicherheit_image` (Trivy, nur CRITICAL/HIGH) gegen
`ghcr.io/s3lfcod3r/selfmailer:latest`. Python-Dependencies werden separat über
OSV (`sicherheit_projekt`) geprüft - dort gab es 0 Treffer.