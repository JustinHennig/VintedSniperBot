# VintedBot — Vinted Monitor für Kleidung

Überwacht Vinted automatisch und sendet Telegram-Benachrichtigungen, sobald neue Inserate zu deinen Suchen erscheinen, die zu Preis- und Keyword-Filtern passen. Gedacht für den Wiederverkauf von Kleidung, Schuhen und Accessoires.

Benachrichtigungen werden über die **Telegram Bot API** versendet — inklusive Fernsteuerung (stop/start/status per Nachricht) ganz ohne öffentlich erreichbaren Webhook, da per Long Polling abgefragt wird. Optional bewertet eine **Groq AI** jedes Inserat mit einem Wiederverkaufscore (1–10) und warnt vor möglichen Fälschungen.

Die Oberfläche ist ein lokales Web-Dashboard — kein separates Tool notwendig.

---

## Einrichtung

### 1. Python & Abhängigkeiten installieren

```bash
pip install -r requirements.txt
```

### 2. credentials.json anlegen

Erstelle eine Datei `credentials.json` im Projektordner (wird von Git ignoriert):

```json
{
  "groq_api_key": "dein-groq-api-key",
  "telegram": {
    "bot_token": "dein-telegram-bot-token",
    "chat_id": ["123456789"]
  }
}
```

- **Telegram Bot**: Bei [@BotFather](https://t.me/BotFather) in Telegram `/newbot` schicken, Namen vergeben — du bekommst den `bot_token`.
- **chat_id**: Schick deinem neuen Bot irgendeine Nachricht, dann `https://api.telegram.org/bot<TOKEN>/getUpdates` im Browser öffnen — die `chat.id` steht in der Antwort. Alternativ Nachricht an [@userinfobot](https://t.me/userinfobot) schicken, um die eigene ID zu erfahren.
- **Groq API Key**: Kostenlos auf [console.groq.com](https://console.groq.com) erstellen. Wenn kein Key angegeben wird, läuft der Bot ohne KI-Scoring.
- `chat_id` kann eine einzelne ID/String oder eine Liste von IDs sein — für mehrere Empfänger.

### 3. config.json anpassen

Beim ersten Start wird `config.json` aus `config.example.json` erstellt (sie ist gitignored, weil der Bot sie selbst ändert).

`config.json` enthält alle Suchen und allgemeinen Einstellungen. Enthalten ist nur eine deaktivierte Beispielsuche — Suchen lassen sich auch direkt im Dashboard anlegen.

```json
{
  "searches": [
    {
      "name": "Nike Tech Fleece",
      "query": "nike tech fleece",
      "min_price": 10,
      "max_price": 40,
      "keywords_blocked": ["kinder", "kids"],
      "status_ids": [6, 1, 2],
      "enabled": true
    }
  ],
  "settings": {
    "check_interval_minutes": 2,
    "max_workers": 3,
    "seen_listings_file": "data/seen_listings.json",
    "log_file": "logs/bot.log",
    "keywords_blocked": ["fake", "replika", "loch", "flecken"]
  },
  "telegram": {}
}
```

> Sensitive Felder (`bot_token`, `chat_id`, `groq_api_key`) gehören in `credentials.json`, nicht in `config.json`.

### 4. Bot starten

```bash
python server.py
```

Öffne dann **http://localhost:5001** im Browser (Port über `settings.port` änderbar). Über das Dashboard kannst du den Bot starten/stoppen, das Prüfintervall ändern und Suchen anlegen, ein-/ausschalten und deren Preise ändern.

---

## Konfigurationsoptionen

### Suche (`searches[]`)

| Feld                | Beschreibung                                                     | Beispiel             |
| ------------------- | ---------------------------------------------------------------- | -------------------- |
| `name`              | Anzeigename in Benachrichtigungen (muss eindeutig sein)          | `"Nike Tech Fleece"` |
| `query`             | Suchbegriff für Vinted (optional, wenn Filter gesetzt sind)      | `"nike tech fleece"` |
| `min_price`         | Minimaler Preis in € (0 = kein Limit)                            | `10`                 |
| `max_price`         | Maximaler **Gesamtpreis** in € inkl. Käuferschutz und Versand (0 = kein Limit) | `40`   |
| `keywords_required` | Alle Keywords müssen im Titel/der Marke vorkommen                | `["hoodie"]`         |
| `keywords_blocked`  | Keines dieser Keywords darf im Titel/der Marke vorkommen         | `["kids"]`           |
| `catalog_ids`       | Vinted-Kategorien (z.B. `5` = Herren)                            | `[5]`                |
| `brand_ids`         | Vinted-Marken-IDs                                                | `[53]`               |
| `size_ids`          | Vinted-Größen-IDs                                                | `[207, 208]`         |
| `status_ids`        | Zustand: `6` Neu mit Etikett, `1` Neu ohne Etikett, `2` Sehr gut, `3` Gut, `4` Zufriedenstellend | `[6, 1, 2]` |
| `color_ids`         | Vinted-Farb-IDs                                                  | `[1]`                |
| `material_ids`      | Vinted-Material-IDs                                              | `[]`                 |
| `colors_blocked`    | Farben (laut „Farbe“ im Inserat), die nicht gemeldet werden      | `["Schwarz"]`        |
| `enabled`           | Suche aktiviert/deaktiviert                                      | `true`               |

**Am einfachsten per Telegram:** Auf vinted.de eine Suche mit allen gewünschten Filtern einstellen und den Link an den Bot schicken — optional mit Namen davor (`Samba LT https://www.vinted.de/catalog?…`). Der Bot übernimmt Suchbegriff, Kategorie, Marken, Größen, Zustand, Farben, Material und Preis aus dem Link und speichert die Suche in `config.json`.

**IDs herausfinden:** Auf vinted.de die gewünschten Filter (Kategorie, Marke, Größe …) setzen und die Zahlen aus der Adresszeile übernehmen — z.B. `…/catalog?catalog[]=5&brand_ids[]=53&size_ids[]=207` → `"catalog_ids": [5], "brand_ids": [53], "size_ids": [207]`. Die Größen-IDs unterscheiden sich je nach Kategorie (Oberteile, Hosen, Schuhe …).

### Einstellungen (`settings`)

| Feld                      | Beschreibung                                                                                     | Standard                  |
| ------------------------- | ------------------------------------------------------------------------------------------------ | ------------------------- |
| `check_interval_minutes`  | Prüfintervall in Minuten                                                                         | `2`                       |
| `max_listing_age_hours`   | Nur Inserate melden, die höchstens so viele Stunden alt sind (0 = kein Limit)                    | `5`                       |
| `max_workers`             | Parallele Such-Threads                                                                           | `3`                       |
| `seen_listings_file`      | Pfad zur Datei mit bereits gesehenen IDs                                                         | `data/seen_listings.json` |
| `log_file`                | Pfad zur Logdatei                                                                                | `logs/bot.log`            |
| `keywords_blocked`        | Globale Blacklist (Fälschungen, Löcher, Flecken …) — gilt für alle Suchen. Verneinungen wie „kein Fake“ oder „fleckenfrei“ werden erkannt | `["fake", "loch", …]` |
| `port`                    | Port des Web-Dashboards (5001, damit er neben dem Kleinanzeigen-Bot auf 5000 laufen kann) | `5001` |
| `autostart`               | Bot nach Neustart des Servers automatisch starten                                                | `true`                    |
| `groq_api_key`            | Groq API Key (alternativ in `credentials.json` eintragen)                                        | `""`                      |
| `ai_score_skip_threshold` | KI-Score (1–10), bei dem/darunter ein Fund automatisch übersprungen statt gemeldet wird          | `2`                       |

---

## Betrieb auf dem Raspberry Pi

Der Bot läuft auf dem Pi in `~/VintedSniperBot` als systemd-Dienst `vintedbot` (Port 5001). Die Dateien in `deploy/` sind die Vorlagen dafür.

- **Automatische Updates:** `vintedbot-update.timer` startet alle 5 Minuten `deploy/update.sh`. Gibt es neue Commits auf `main`, holt das Skript sie (`git reset --hard origin/main`), installiert bei geänderter `requirements.txt` die Pakete neu und startet den Bot neu. Also einfach pushen — spätestens 5 Minuten später läuft der neue Stand auf dem Pi.
- **Nicht im Repo, bleiben lokal:** `config.json` (wird beim ersten Start aus `config.example.json` erstellt und danach vom Bot selbst geändert), `credentials.json`, `data/`, `logs/`. Direkte Änderungen an anderen Dateien auf dem Pi werden beim nächsten Update überschrieben.
- Zugriff auf das private Repo über einen Deploy-Key (nur Lesen) in `~/.ssh/vintedbot_deploy`.

```bash
sudo systemctl restart vintedbot             # Bot neu starten
tail -f ~/VintedSniperBot/logs/bot.log       # Bot-Log
journalctl -u vintedbot-update -n 20         # Update-Log
```

---

## Funktionsweise

- Der Bot ruft für jede Suche die Vinted-Katalogseite **sortiert nach „Neueste zuerst“** ab (96 Inserate pro Seite, max. 2 Seiten pro Durchlauf) und liest die darin eingebetteten Inseratsdaten aus: Titel, Preis, Preis inkl. Käuferschutz, Marke, Größe, Zustand, Bild.
- Preis-, Kategorie-, Marken-, Größen- und Zustandsfilter werden direkt an Vinted übergeben.
- Vinted zeigt in den Suchergebnissen kein Einstelldatum. Deshalb gilt: **Der erste Durchlauf einer neuen Suche markiert alle aktuell vorhandenen Inserate als gesehen**, ohne Benachrichtigung. Ab dem zweiten Durchlauf werden nur Inserate gemeldet, die neu dazugekommen sind.
- Alle Suchen laufen **parallel** (Thread Pool mit `max_workers` Threads).
- Optional bewertet die **Groq AI** das Inserat (Marke, Größe, Zustand, Preis) mit einem Score von 1–10 und warnt bei Fälschungshinweisen oder Mängeln. Ein Score ≤ `ai_score_skip_threshold` führt zum automatischen Überspringen.
- Für Inserate, die die Filter bestehen, lädt der Bot zusätzlich die Inseratsseite: Hochladezeit, Farbe, Versandpreis und Verkäuferbewertung. Zu alte Inserate (z.B. nach einer Preissenkung wieder aufgetaucht), gesperrte Farben und ein Gesamtpreis über `max_price` werden dort aussortiert.
- Benachrichtigungen werden als Telegram-Nachricht mit Bild versendet; schlägt das fehl, nur als Text.
- `data/seen_listings.json` speichert pro Suche, welche Inserate schon geprüft wurden, und welche schon gemeldet wurden (keine doppelten Meldungen). Einträge älter als 7 Tage werden beim Start bereinigt.

---

## Projektstruktur

```
VintedResellingBot/
├── server.py               — Flask-Webserver & Bot-Steuerung (Einstiegspunkt)
├── config.json             — Suchen, Einstellungen, Telegram-Platzhalter
├── credentials.json        — Sensitive Zugangsdaten (gitignored)
├── requirements.txt        — Python-Abhängigkeiten
├── bot/
│   ├── main.py             — Orchestrierung, Config-Laden, Seen-Listings
│   ├── scraper.py          — Vinted-Scraper & Angebotsfilter
│   ├── notifier.py         — Telegram Bot API Benachrichtigungen
│   └── ai_scorer.py        — Groq AI Scoring (1–10)
├── frontend/
│   ├── index.html          — Dashboard (Start/Stop, Suchen, Status)
│   ├── log.html / log.js   — Log-Viewer
│   ├── main.js             — Dashboard-Logik
│   └── style.css           — Styles
├── data/                   — Automatisch erstellt; gesehene IDs
└── logs/
    └── bot.log             — Automatisch erstellt; Logdatei
```

---

## Hinweise

- „Clear seen listings“ im Dashboard setzt alle Suchen zurück — beim nächsten Durchlauf werden die aktuellen Inserate erneut nur als gesehen markiert.
- Respektiere die Nutzungsbedingungen von Vinted. Zu kurze Prüfintervalle oder zu viele Suchen können zu temporären Sperren führen (empfohlen: ≥ 2 Minuten).
- Ändert Vinted das Seitenlayout, meldet das Log „No search result found on Vinted page“ — dann muss `bot/scraper.py` angepasst werden.
- `löschen <name>` per Telegram entfernt eine Suche endgültig; die Antwort enthält einen Link, mit dem sie sich wiederherstellen lässt (Keyword- und Farbsperren ausgenommen).
- Stop/Start/Status per Telegram-Nachricht funktioniert nur von Chat-IDs, die in `chat_id` eingetragen sind — Nachrichten von anderen Chats werden ignoriert.
- `stop` / `start` per Telegram pausiert bzw. setzt nur die Benachrichtigungen des eigenen Chats fort; die Suche läuft für die anderen Empfänger weiter (gespeichert in `data/paused_chats.json`). Die Suche komplett anhalten geht über das Dashboard.
