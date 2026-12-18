# CLAUDE.md

Vinted-Monitor: sucht regelmäßig neue Inserate auf vinted.de und meldet passende Treffer per Telegram. Einrichtung, Konfigurationsfelder und Funktionsweise stehen ausführlich in der [README.md](README.md) — hier nur das, was man beim Arbeiten am Code wissen muss.

## ⚠️ Push auf `main` geht live

Ein Raspberry Pi zieht alle 5 Minuten `origin/main` (`deploy/update.sh`, `git reset --hard`) und startet den Bot neu. **Jeder Push auf `main` läuft spätestens 5 Minuten später produktiv.**

- Änderungen auf einem eigenen Branch entwickeln und per Pull Request mergen.
- Nur getesteten Code nach `main` bringen; ein Syntaxfehler legt den Bot auf dem Pi lahm.
- Neue Pakete in `requirements.txt` eintragen — der Updater installiert sie nur, wenn sich diese Datei ändert.

## Verbesserungsvorschläge aus Telegram (GitHub-Issues)

Wer den Bot benutzt, schreibt Ideen und Kritik direkt in den Telegram-Chat. Der Bot legt daraus GitHub-Issues mit dem Label `feedback` und dem Titel `Feedback: …` an (`bot/feedback.py`). Ist der Vorschlag eine Antwort auf eine Angebots-Meldung, steht die Meldung samt Anzeigen-Link im Issue — das ist oft das Beispiel, an dem man sieht, was falsch läuft (z. B. ein Treffer, der hätte gefiltert werden sollen).

Wenn nach offenem Feedback gefragt wird oder du nach Arbeit suchst:

1. Offene Vorschläge lesen: `gh issue list --label feedback --state open`, dann `gh issue view <nr>`. (Ohne `gh`: `https://api.github.com/repos/JustinHennig/VintedSniperBot/issues?labels=feedback`, Repo ist privat → Token nötig.) Falls das Label fehlt, nach Titeln suchen, die mit `Feedback:` beginnen.
2. Vorschlag einordnen und mit dem Nutzer abstimmen, bevor du größere Änderungen machst — Vorschläge sind oft kurz und mehrdeutig.
3. Nach dem Umsetzen und Mergen nach `main` das Issue mit kurzem Kommentar schließen: `gh issue close <nr> --comment "Umgesetzt in <commit>: …"`. Nicht umsetzbare Vorschläge mit Begründung schließen.

## Struktur

| Datei | Aufgabe |
| --- | --- |
| `server.py` | Einstiegspunkt. Flask-Dashboard (`/api/...`), Bot-Schleife im Thread, Telegram-Long-Polling und alle Telegram-Befehle (`_handle_update`) |
| `bot/main.py` | Config laden/mergen, `seen_listings` verwalten, `check_search` / `run_all_searches` (ThreadPool) |
| `bot/scraper.py` | Vinted abrufen und parsen, Suche aus Vinted-Link bauen (`search_from_url`), Filter (`is_good_deal`, `check_item_details`) |
| `bot/files.py` | `write_json` (absturzsicher speichern) und `credentials(block)` (Blöcke aus `credentials.json`) — für jede neue Datei bzw. jeden neuen Zugang benutzen |
| `bot/notifier.py` | Telegram Bot API: Nachrichten/Fotos senden, pausierte Chats |
| `bot/fliptrack.py` | Antwort „fliptrack“ auf eine Meldung: Artikel aus dem Meldungstext lesen (`listing_from_message`, der einzige Parser für Meldungstexte, auch für HOT-Banner) und in FlipTrack (Supabase, Kategorie Kleidung) anlegen |
| `bot/feedback.py` | Vorschläge in `data/feedback.json` speichern und als GitHub-Issue anlegen (mit Nachholen bei Fehlern) |
| `bot/analyse.py` | 6-Punkte-KI-Analyse eines Treffers (Gemini, `settings.ki_analyse`, `min_gewinn_eur`) |
| `bot/funde.py`, `bot/chatlog.py` | Treffer merken und Telegram-Chat mitschreiben für die App-Seite „Telegram“, „In Zentrale“ übernehmen (`settings.funde_in_app`, `telegram_meldungen`) |
| `bot/bruecke.py` | Reseller-Website (Seite „Snipebot“): schickt Status, Suchen, Funde an `/api/sniper` und führt Befehle von dort über das eigene Dashboard aus (`credentials.json` → `bruecke`) |
| `bot/tgkonto.py` | „Nur-App“-Modus für den PC: Bot läuft auf dem Pi, die App liest per Telegram-Konto (Telethon, `credentials.json` → `telegram_konto`) den Chat mit dem Pi-Bot 1:1 mit; dann kein eigenes Polling/Suchen auf dem PC |
| `fotos/pipeline.py` | Bildbearbeitung: Freistellen (rembg), Beton-Boden mit Perspektive/Licht, läuft im Kindprozess |
| `zentrale/` | Listing-Zentrale: `store.py` (data/zentrale/zentrale.json), `web.py` (Flask), `ki.py` (Listing-Daten aus Fotos), `fotojob.py` (Tab „Fotos“: Upload → Bildbearbeitung), `preischeck.py` (Knopf „Lohnt sich das?“ an Funden, nur auf Knopfdruck, nicht bei HOT), `chat.py` (KI-Chat über kostenloses Gemini), `vintedstats.py` (Aufrufe/Favoriten der eigenen Anzeigen von der öffentlichen Seite), `suchtipps.py` (KI-Vorschläge für Sniper-Suchen), `backup.py` (tägliches Backup nach OneDrive bzw. data/backup) |
| `app_start.pyw`, `deploy/windows/` | Desktop-Start mit Taskleisten-Verknüpfung (nur Windows-PC) |
| `frontend/` | Statisches Dashboard (Vanilla JS, kein Build-Schritt); `zentrale.html` = Listing-Zentrale |
| `deploy/` | systemd-Units und Auto-Updater für den Pi (Pfade/User sind fest auf den Pi eingestellt) |

## Konfiguration und Secrets

- `einstellungen.json` (im Repo) = gemeinsame Suchen und Regeln aller Bots. `load_config()` legt `config.json` darüber (lokal gewinnt, Suchen per Name); `config_without_credentials()` speichert nur die lokale Abweichung zurück. Dauerhafte Regeländerungen gehören in `einstellungen.json`.
- `config.json` ist **gitignored**, wird beim ersten Start leer (`{"settings": {}}`) angelegt und vom Bot selbst geändert (Dashboard, Telegram-Befehle). Neue Einstellungen deshalb immer mit Default per `.get(...)` lesen und im README dokumentieren (gemeinsamer Wert in `einstellungen.json`).
- Secrets (`bot_token`, `chat_id`, GitHub-Token unter `github`, FlipTrack-Login unter `fliptrack`) gehören **nur** in `credentials.json` (gitignored). Den `github`-Block liest `bot/feedback.py`, den `fliptrack`-Block `bot/fliptrack.py` direkt aus der Datei, sie werden nie in die Config gemerged. `load_config()` merged sie in die Config; beim Zurückschreiben entfernt `config_without_credentials()` sie wieder. Wer neuen Code schreibt, der die Config speichert, muss diesen Weg benutzen (`_update_config` in `server.py`), sonst landen Tokens in `config.json`.
- Niemals echte Tokens, Chat-IDs oder API-Keys committen.

## Nebenläufigkeit

Mehrere Threads greifen auf denselben Zustand zu:

- `server.py`: `_lock` schützt `_config` und `_state`; `_save_config` nur unter `_lock` aufrufen (schreibt atomar). `_cycle_lock` verhindert, dass „Seen leeren“ mitten in einen Suchdurchlauf fällt.
- `bot/main.py`: `_seen_lock` schützt das `seen`-Set und `_attempt_failures`; Suchen laufen parallel im ThreadPool.

## Was leicht kaputtgeht

- **Vinted-Parsing** (`bot/scraper.py`): Die Inseratsdaten werden aus dem in die Katalogseite eingebetteten Next.js/RSC-Payload gelesen, nicht über eine offizielle API. Ändert Vinted das Layout, liefert `extract_catalog_items` nichts mehr („No search result found on Vinted page“ im Log).
- **Erster Durchlauf einer Suche** meldet absichtlich nichts, sondern markiert alles als gesehen (Vinted liefert kein Einstelldatum in der Liste). Nicht „reparieren“.
- **Telegram-Token doppelt benutzt**: Laufen zwei Instanzen (z. B. lokal und auf dem Pi) mit demselben `bot_token`, streiten sie sich um `getUpdates` (HTTP 409). Lokal zum Testen einen eigenen Test-Bot von @BotFather verwenden.
- **Zeilenenden**: `*.sh`, `*.service`, `*.timer` müssen LF bleiben (`.gitattributes`), sonst laufen sie auf dem Pi nicht.

## Lokal starten und testen

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows  (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
python server.py                # Dashboard: http://localhost:5001
```

Vorher `credentials.json` mit einem eigenen Test-Bot anlegen (siehe README). `python selftest.py` prüft ohne Netzwerk, ob alles importierbar ist und die Parser stimmen; `deploy/update.sh` führt es vor jedem Neustart auf dem Pi aus und startet bei einem Fehler nicht neu. Neue Parser-/Filterlogik dort mit einem `assert` absichern. Alles andere durch einen echten Lauf prüfen und `logs/bot.log` ansehen. Für Parser-Änderungen hilft es, eine Katalogseite einmal als HTML zu speichern und `parse_catalog_html` direkt darauf aufzurufen.

## Konventionen

- Code-Kommentare und Log-Meldungen auf Englisch; alles, was Nutzer sehen (Telegram-Antworten, Dashboard), auf Deutsch.
- Commit-Messages auf Deutsch, kurz und beschreibend.
- Abhängigkeiten minimal halten (aktuell nur `requests`, `flask`, `Pillow`, `curl_cffi`) — der Bot läuft auf einem Raspberry Pi.
- Schwere Pakete für die Bildbearbeitung (opencv, rembg) nur in `requirements-app.txt` und nur lazy importieren — der Pi installiert sie nicht.
