# PrusaLink (FilaMan-Treiber)

[Deutsch](#deutsch) | [English](#english)

---

## Deutsch

### Was macht dieser Treiber?

Der Treiber verbindet Prusa-Drucker mit **PrusaLink** (lokale REST-API der Buddy-Firmware: MK4/MK4S, MK3.9, XL, Core One) mit FilaMan, **inklusive MMU3**:

- Pro Werkzeug gibt es einen **Slot** („Slot 1“ bis „Slot 5“ beim MMU3, „Tool 1“ ohne MMU). Intern zählt das Werkzeug ab 0 (`slot_index` `0-<Werkzeug>`), sichtbar ist die Zählung ab 1.
- Du weist in FilaMan einem Slot eine Spule zu. PrusaLink kann sich das nicht merken, deshalb speichert FilaMan die Zuordnung selbst: Die Spule wandert in einen **treiberverwalteten Lagerort** (`prusalink_<Drucker-ID>_0-<Werkzeug>`), solange sie geladen ist, und kommt beim Entfernen an ihren **ursprünglichen Lagerort** zurück. Die Zuordnung übersteht Neustarts von FilaMan.
- Nach dem Druck bucht der Treiber den **Filamentverbrauch** aus den Slicer-Daten auf die Spulen in den Slots (pro Werkzeug).
- Die Anzeige (Fortschritt, Dateiname, Status, Düsen-/Bett-Temperatur) kommt aus dem zuletzt gelesenen Status.

Plugin-Key / Treiber: `prusalink`, Name „PrusaLink“, Version 0.2.1, Lizenz AGPL-3.0-or-later. Es werden keine zusätzlichen Python-Pakete benötigt (`httpx` bringt FilaMan mit).

### Installation, Schritt für Schritt

1. **PrusaLink-Zugangsdaten am Drucker ablesen:** *Einstellungen* → *Netzwerk* → *PrusaLink*. Dort stehen Benutzername (meist `maker`) und Passwort. Die IP-Adresse steht im selben Menü.
2. **Treiber installieren:** In FilaMan *Admin* → *Plugins* → ZIP hochladen (Release auf GitHub) bzw. aus dem Katalog installieren.
3. **Drucker anlegen** mit dem Treiber „PrusaLink“ und eintragen:
   - **PrusaLink-URL**, z. B. `http://192.168.1.50`
   - **Benutzername** (Standard `maker`) und **Passwort**
   - Alternativ ein **API-Schlüssel** (wird nur verwendet, wenn kein Passwort gesetzt ist)
   - **Anzahl Slots**: `0` = automatisch (5 mit MMU3, sonst 1), höchstens 8. Bei Werkzeugwechslern wie INDX die Anzahl der Köpfe von Hand eintragen
   - **Verbrauch buchen**: an (Standard) oder aus
   - Optional: TLS-Prüfung, Abfrageintervall (Standard 5 s), Timeout (Standard 10 s)
4. **Spulen zuweisen:** an der Spule „Slot zuweisen“ und das Werkzeug wählen (oder in der Slot-Ansicht des Druckers).

### Wie wird der Verbrauch gebucht?

Der Treiber folgt dem laufenden Druckjob (`/api/v1/status`, `/api/v1/job`) und bucht, sobald er endet:

| Ende des Jobs | Gebuchte Menge |
|---|---|
| Status `FINISHED` | volles geplantes Gewicht je Werkzeug |
| Status `STOPPED` oder `ERROR` | geplantes Gewicht × Fortschritt in % |
| Job verschwindet (Drucker wieder `IDLE`/`READY`, oder neue Job-ID) | geplantes Gewicht × letzter Fortschritt (ab 99 % gilt der Job als fertig) |

Das **geplante Gewicht** (`filament used [g]`, ein Wert je Werkzeug) kommt, in dieser Reihenfolge, aus

1. `file.meta` des Jobs (`filament used [g]` oder `filament used [g] per tool`; Zahl, Liste oder Text wie `"1.2, 3.4"`),
2. den Metadaten der Datei über `GET /api/v1/files/...`,
3. deinem offenen Druckjob aus dem Slicer-Link in FilaMan (genau ein Job mit diesem Drucker und Dateinamen, vor Druckbeginn angelegt), damit große Dateien nicht geladen werden müssen,
4. der Druckdatei selbst (Download über `refs.download`, sonst `/usb/<Pfad>`; maximal 200 MB): bei `.gcode` die Zeile `; filament used [g] = ...`, bei `.bgcode` die Metadaten-Blöcke (Kompression keine, Deflate und Heatshrink werden gelesen; es werden nur die ersten Blöcke geladen, nicht die ganze Datei). Der Download passiert erst nach dem Druck, nicht währenddessen.

Gebucht wird je Werkzeug **einmal** (`source_event_key` = `prusalink:<Drucker>:<Job>:<Datei>:<Werkzeug>`), ein erneuter Poll oder Neustart bucht nichts doppelt. Werkzeuge mit 0 g oder ohne zugewiesene Spule werden übersprungen (Hinweis im Log). Ein Job, der schon vor dem Start des Treibers `FINISHED` war, wird nicht gebucht; startet der Treiber mitten im Druck, wird am Ende trotzdem gebucht.

**Zusammenspiel mit FilaMan-Druckjobs (`consumption_mode`):** FilaMan kennt je Drucker die Einstellung „Verbrauch bucht der Drucker / FilaMan / automatisch“.

- *Drucker* oder *automatisch*: der Treiber bucht. Im Modus „automatisch“ erkennt FilaMan die Treiber-Buchung (andere Quelle als `ui`/Druckjob) als gemessenen Verbrauch und bucht das geplante Gewicht des Druckjobs nicht zusätzlich.
- *FilaMan*: der Treiber bucht **nicht**, weil FilaMan das geplante Gewicht des Druckjobs selbst bucht und der Verbrauch sonst doppelt abgezogen würde. Die Entscheidung wird bei jedem Job neu gelesen.
- Ist „Verbrauch buchen“ ausgeschaltet, bucht der Treiber nie.

**Druckjobs automatisch abschließen (ab Version 0.2.0):** Endet ein Druck, schließt FilaMan den passenden offenen Druckjob aus dem Slicer-Link selbst ab: „Abgeschlossen“ bei `FINISHED`, „Fehlgeschlagen“ bei `STOPPED` oder `ERROR`. Dafür braucht es eine FilaMan-Version mit dieser Funktion; ältere Versionen buchen wie bisher.

- Zugeordnet wird über **Drucker und Dateiname**. Benenne die Datei beim Hochladen auf den Drucker also nicht um.
- Gibt es **mehrere passende offene Jobs** (dieselbe Datei mehrfach exportiert), bleiben alle offen, weil FilaMan nicht raten soll.
- Der Job muss vor Beginn des Drucks angelegt worden sein.
- Er bleibt außerdem offen, wenn der Druck unter 99 % verschwindet (Ergebnis unbekannt), die Buchung scheitert oder der Treiber nichts gebucht hat (Modus *Drucker*/*automatisch*, außer bei Abbruch mit 0 % Fortschritt).
- Schließt du den Job schon während des Drucks von Hand ab und FilaMan bucht dabei, bucht der Treiber diese Spulen nicht noch einmal.

### Grenzen

- PrusaLink liefert **keine Information, welcher MMU-Slot tatsächlich geladen wurde**. Der Treiber nimmt die Werkzeugnummer aus dem G-Code (T0 bis T4) und bucht auf die Spule im Slot mit dieser Nummer. Eine Neuzuordnung am Drucker (z. B. nach einem Filamentwechsel-Fehler) sieht er nicht. Ein Druck mit nur einem Filament wird auf Slot 1 gebucht.
- Die Zuordnung wird zum **Buchungszeitpunkt** (Ende des Drucks) gelesen. Wer mitten im Druck die Spule im Slot tauscht, bucht auf die neue Spule.
- Der Verbrauch ist das vom Slicer **geplante** Gewicht, keine Messung.

### Fehlerbehebung

| Meldung / Symptom | Ursache | Lösung |
|---|---|---|
| `PrusaLink is not reachable at ...` / Timeout | Drucker aus, falsche IP, anderes Netz, Firewall | IP im Browser öffnen; Erreichbarkeit vom FilaMan-Server prüfen |
| `PrusaLink rejected the credentials (HTTP 401/403)` | Passwort/Benutzer falsch (oder PrusaLink-Passwort am Drucker geändert) | Daten am Drucker unter *Netzwerk → PrusaLink* nachsehen |
| `TLS error ...` | Selbstsigniertes Zertifikat | „TLS-Zertifikat prüfen“ ausschalten |
| `answered with a redirect` | URL zeigt auf eine Weiterleitung (http ↔ https) | Endgültige URL eintragen; Weiterleitungen werden nicht verfolgt |
| Nach dem Druck wurde nichts gebucht | Keine Spule im Slot, „Verbrauch buchen“ aus, Drucker steht auf „FilaMan bucht“, Datei nicht lesbar | Logmeldungen `PrusaLink printer <id>: ...` lesen |
| `... is larger than 200 MB, not reading it` | Datei zu groß zum Nachladen | Slicer-Metadaten im Job nötig (neuere Firmware liefert `file.meta`) |

Passwort und API-Schlüssel werden weder geloggt noch in Health-Ausgaben, Debug-Konsole oder Fehlermeldungen angezeigt.

### Entwicklung

Tests (ohne Netzwerk, gegen einen gemockten PrusaLink-Server mit `httpx.MockTransport` und eine In-Memory-Datenbank):

```
cd <FilaMan>/backend
PYTHONPATH=.:<dieses Repo> .venv/bin/python -m pytest <dieses Repo>/tests -q
```

Aufbau: `prusalink/driver.py` (Polling, Slots, Buchung), `client.py` (HTTP, Digest/API-Key), `gcode_meta.py` (G-Code/bgcode lesen), `slot_locations.py` (Zuordnung als Lagerorte).

---

## English

### What does this driver do?

The driver connects Prusa printers with **PrusaLink** (local REST API of the Buddy firmware: MK4/MK4S, MK3.9, XL, Core One) to FilaMan, **including the MMU3**:

- One **slot** per tool ("Slot 1" to "Slot 5" with an MMU3, "Tool 1" without). Internally tools count from 0 (`slot_index` `0-<tool>`), users see numbering from 1.
- You assign a spool to a slot in FilaMan. PrusaLink cannot remember that, so FilaMan stores the assignment itself: while loaded, the spool lives in a **driver-managed location** (`prusalink_<printer id>_0-<tool>`) and goes back to its **original location** when removed. The assignment survives FilaMan restarts.
- After a print the driver books the **filament consumption** from the slicer data to the spools in the slots (per tool).
- The display state (progress, file name, state, nozzle/bed temperature) comes from the last status read.

Plugin key / driver: `prusalink`, name "PrusaLink", version 0.2.1, license AGPL-3.0-or-later. No extra Python packages are needed (`httpx` ships with FilaMan).

### Installation, step by step

1. **Read the PrusaLink credentials on the printer:** *Settings* → *Network* → *PrusaLink*. User name (usually `maker`) and password are shown there, next to the IP address.
2. **Install the driver:** in FilaMan *Admin* → *Plugins* → upload the ZIP (GitHub release) or install it from the catalog.
3. **Add a printer** with the driver "PrusaLink" and enter:
   - **PrusaLink URL**, e.g. `http://192.168.1.50`
   - **Username** (default `maker`) and **password**
   - Alternatively an **API key** (only used when no password is set)
   - **Number of slots**: `0` = automatic (5 with an MMU3, otherwise 1), at most 8. For toolchangers such as INDX, enter the number of toolheads by hand
   - **Book consumption**: on (default) or off
   - Optional: TLS verification, poll interval (default 5 s), timeout (default 10 s)
4. **Assign spools:** on the spool choose "assign to slot" and pick the tool (or use the printer's slot view).

### How is consumption booked?

The driver follows the running print job (`/api/v1/status`, `/api/v1/job`) and books when it ends:

| How the job ends | Booked amount |
|---|---|
| state `FINISHED` | full planned weight per tool |
| state `STOPPED` or `ERROR` | planned weight x progress % |
| job vanishes (printer back to `IDLE`/`READY`, or a new job id) | planned weight x last progress (from 99 % on the job counts as complete) |

The **planned weight** (`filament used [g]`, one value per tool) comes, in this order, from

1. the job's `file.meta` (`filament used [g]` or `filament used [g] per tool`; number, list or text like `"1.2, 3.4"`),
2. the file's metadata via `GET /api/v1/files/...`,
3. your pending Slicer-Link print job in FilaMan (exactly one job with this printer and file name, created before the print started), so large files need not be downloaded,
4. the print file itself (downloaded from `refs.download`, else `/usb/<path>`; at most 200 MB): for `.gcode` the line `; filament used [g] = ...`, for `.bgcode` the metadata blocks (compression none, deflate and heatshrink are decoded; only the first blocks are downloaded, not the whole file). The download happens after the print, never during it.

Each tool is booked **once** (`source_event_key` = `prusalink:<printer>:<job>:<file>:<tool>`), so repeated polls or restarts never double-book. Tools with 0 g or without an assigned spool are skipped (noted in the log). A job that was already `FINISHED` before the driver started is not booked; if the driver starts in the middle of a print it still books at the end.

**Interaction with FilaMan print jobs (`consumption_mode`):** each FilaMan printer has the setting "consumption booked by printer / FilaMan / automatic".

- *Printer* or *automatic*: the driver books. In "automatic" FilaMan recognizes the driver booking (a source other than `ui`/print job) as measured consumption and does not book the print job's planned weight on top.
- *FilaMan*: the driver does **not** book, because FilaMan books the print job's planned weight itself and the spool would be charged twice. The setting is read again for every job.
- With "Book consumption" switched off the driver never books.

**Closing print jobs automatically (from version 0.2.0):** when a print ends, FilaMan closes the matching pending Slicer-Link print job by itself: "completed" for `FINISHED`, "failed" for `STOPPED` or `ERROR`. This needs a FilaMan version with that feature; older versions book as before.

- The job is matched by **printer and file name**, so do not rename the file when uploading it to the printer.
- With **several matching pending jobs** (the same file exported more than once) all of them stay open, because FilaMan must not guess.
- The job must have been created before the print started.
- It also stays open when the print vanishes below 99 % (outcome unknown), the booking fails, or the driver booked nothing (*printer*/*automatic* mode, except for a print stopped at 0 %).
- If you confirm the job by hand during the print and FilaMan books it, the driver does not book those spools again.

### Limitations

- PrusaLink does **not report which MMU slot was actually used**. The driver takes the tool number from the G-code (T0 to T4) and books to the spool in the slot with that number. A remapping done on the printer (e.g. after a filament change error) is invisible to it. A single-filament print is booked to Slot 1.
- The assignment is read at **booking time** (end of the print). If you swap the spool in a slot during a print, the new spool is charged.
- Consumption is the weight **planned** by the slicer, not a measurement.

### Troubleshooting

| Message / symptom | Cause | Fix |
|---|---|---|
| `PrusaLink is not reachable at ...` / timeout | Printer off, wrong IP, other network, firewall | Open the IP in a browser; test reachability from the FilaMan server |
| `PrusaLink rejected the credentials (HTTP 401/403)` | Wrong user/password (or the PrusaLink password was changed on the printer) | Look up the data on the printer under *Network → PrusaLink* |
| `TLS error ...` | Self-signed certificate | Switch off "Verify TLS certificate" |
| `answered with a redirect` | The URL points to a redirect (http vs https) | Enter the final URL; redirects are not followed |
| Nothing was booked after a print | No spool in the slot, "Book consumption" off, printer set to "FilaMan books", file unreadable | Read the log lines `PrusaLink printer <id>: ...` |
| `... is larger than 200 MB, not reading it` | File too large to fetch | The job needs slicer metadata (newer firmware provides `file.meta`) |

Password and API key are never logged and never shown in health output, the debug console or error messages.

### Development

Tests (no network; mocked PrusaLink via `httpx.MockTransport` and an in-memory database):

```
cd <FilaMan>/backend
PYTHONPATH=.:<this repo> .venv/bin/python -m pytest <this repo>/tests -q
```

Layout: `prusalink/driver.py` (polling, slots, booking), `client.py` (HTTP, Digest/API key), `gcode_meta.py` (reading G-code/bgcode), `slot_locations.py` (assignment as locations).

### Release

DE: Version in `prusalink/plugin.json` auf `devel` erhöhen, nach `main` mergen. Der Workflow `.github/workflows/release.yml` testet und veröffentlicht dann `prusalink-<version>.zip` als GitHub-Release.

EN: Bump the version in `prusalink/plugin.json` on `devel`, merge to `main`. The workflow `.github/workflows/release.yml` then runs the tests and publishes `prusalink-<version>.zip` as a GitHub release.
