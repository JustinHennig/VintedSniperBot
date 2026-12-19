# VintedBot — Vinted Monitor für Kleidung

Überwacht Vinted automatisch und sendet Telegram-Benachrichtigungen, sobald neue Inserate zu deinen Suchen erscheinen, die zu Preis- und Keyword-Filtern passen. Gedacht für den Wiederverkauf von Kleidung, Schuhen und Accessoires.

Benachrichtigungen werden über die **Telegram Bot API** versendet — inklusive Fernsteuerung (stop/start/status per Nachricht) ganz ohne öffentlich erreichbaren Webhook, da per Long Polling abgefragt wird.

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
  "telegram": {
    "bot_token": "dein-telegram-bot-token",
    "chat_id": ["123456789"]
  }
}
```

- **Telegram Bot**: Bei [@BotFather](https://t.me/BotFather) in Telegram `/newbot` schicken, Namen vergeben — du bekommst den `bot_token`.
- **chat_id**: Schick deinem neuen Bot irgendeine Nachricht, dann `https://api.telegram.org/bot<TOKEN>/getUpdates` im Browser öffnen — die `chat.id` steht in der Antwort. Alternativ Nachricht an [@userinfobot](https://t.me/userinfobot) schicken, um die eigene ID zu erfahren.
- `chat_id` kann eine einzelne ID/String oder eine Liste von IDs sein — für mehrere Empfänger.
- **github** (optional, für Verbesserungsvorschläge als GitHub-Issues — siehe [Hinweise](#hinweise)):

  ```json
  "github": {
    "token": "github_pat_…",
    "repo": "JustinHennig/VintedSniperBot"
  }
  ```

  Token anlegen unter GitHub → Settings → Developer settings → **Fine-grained tokens** → *Generate new token*: Repository access nur dieses Repo, Permissions → **Issues: Read and write**. Ohne `github`-Block werden Vorschläge nur lokal gespeichert.
- **vinted** (optional, für die Knöpfe **💬 Preisvorschlag** und **📏 Maße fragen** unter jeder Meldung, nur auf dem Gerät, das Telegram abfragt — also dem Pi). Jeder Empfänger kann sein eigenes Vinted-Konto eintragen, unter seiner Telegram-ID (dieselbe wie seine `chat_id`; schreibt er dem Bot `id`, antwortet der sie ihm); wer tippt, kauft/bietet/fragt mit seinem eigenen Konto. Wer keins eingetragen hat, sieht die Knöpfe, bekommt aber nur einen Hinweis:

  ```json
  "vinted": {
    "123456789": {"cookie": "anon_id=…; access_token_web=…; refresh_token_web=…; …"},
    "987654321": {"cookie": "…"}
  }
  ```

  (Die alte Form mit einem Konto, `{"cookie": "…", "chat_id": "123456789"}`, geht weiter.) `cookie`: Auf vinted.de einloggen, Entwicklertools (F12) → Netzwerk → Seite neu laden → erste Anfrage an `www.vinted.de` → Anfrage-Header **Cookie** komplett kopieren. Danach in diesem Browser **nicht bei Vinted abmelden** — das macht den Cookie ungültig. Der Cookie ist praktisch das Vinted-Passwort: nur über einen sicheren Weg weitergeben. Die Datei wird bei jeder Änderung neu gelesen, ein Neustart ist nicht nötig.

  - **💬 Preisvorschlag** bietet `angebot_rabatt_prozent` weniger als den gemeldeten Preis (auf 50 Cent abgerundet).
  - **📏 Maße fragen** schickt `nachricht_verkaeufer` an den Verkäufer.

  Einen Sofortkauf vom Pi aus gibt es nicht: Vinteds Checkout verlangt ein Geräte-Token der Betrugsprüfung (Incognia), das nur ein echter Browser bzw. die App erzeugt — ohne lehnt Vinted mit HTTP 403 ab. Gekauft wird über den Inserat-Link in der Meldung (auf dem Handy öffnet er die Vinted-App).

  Benutzt Vinteds interne Schnittstelle so wie [Vintrack](https://github.com/JakobAIOdev/Vintrack-Vinted-Monitor) (seit Dezember 2026: `core.vinted.de`, `api.vinted.de/messaging`). Verstößt gegen die Nutzungsbedingungen, das Konto kann gesperrt werden. Läuft der Login ab, erneuert der Bot ihn selbst (gespeichert in `data/vinted_login_<id>.json`); klappt das nicht, Cookie neu kopieren. Meldet der Bot „Bot-Schutz“: prüfen, ob `curl_cffi` installiert ist (steht in `requirements.txt`) — damit gibt er sich als Chrome aus.

### 3. config.json anpassen

Beim ersten Start wird eine leere `config.json` (`{"settings": {}}`) angelegt (sie ist gitignored, weil der Bot sie selbst ändert).

**Gemeinsame Einstellungen:** `einstellungen.json` (im Repo) enthält die Suchen und Regeln, die für alle Bots gelten (PC und Pi). Eine Änderung daran erreicht nach dem Push auf `main` jeden Bot. `config.json` enthält nur, was auf diesem Gerät anders ist (z. B. `port`, `funde_in_app`, eine lokal abgeschaltete Suche) und hat bei jedem Wert Vorrang. Änderungen über Dashboard oder Telegram landen in `config.json`, nur die Abweichung wird gespeichert.

Aufbau beider Dateien (Suchen lassen sich auch direkt im Dashboard oder per Vinted-Link in Telegram anlegen):

```json
{
  "searches": [
    {
      "name": "Nike Tech Fleece",
      "query": "nike tech fleece",
      "min_price": 10,
      "max_price": 40,
      "status_ids": [6, 1, 2],
      "enabled": true
    }
  ],
  "settings": {
    "check_interval_minutes": 2,
    "max_workers": 3,
    "seen_listings_file": "data/seen_listings.json",
    "log_file": "logs/bot.log"
  },
  "telegram": {}
}
```

> Sensitive Felder (`bot_token`, `chat_id`) gehören in `credentials.json`, nicht in `config.json`.

### 4. Bot starten

```bash
python server.py
```

Öffne dann **http://localhost:5001** im Browser (Port über `settings.port` änderbar; von anderen Geräten nur mit `settings.host` = `"0.0.0.0"`). Über das Dashboard kannst du den Bot starten/stoppen, das Prüfintervall ändern und Suchen ein-/ausschalten und deren Preise ändern. Neue Suchen werden nur per Vinted-Link über Telegram angelegt (siehe unten).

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
| `keywords_blocked`  | Kommt eines dieser Keywords im Titel/der Marke vor, wird das Inserat nicht gemeldet (nur diese Suche) | `["short", "skinny"]` |
| `keywords_any`      | Mindestens eines dieser Keywords muss im Titel/der Marke stehen, z. B. eine Liste guter Modelle | `["501", "507", "copper"]` |
| `keywords_preferred`| Treffer mit einem dieser Keywords im Titel/der Marke werden mit ⭐ markiert und müssen bei Jeans die Mindest-Gesamtnote (`min_gesamt`) nicht erreichen | `["larkee", "501"]` |
| `catalog_ids`       | Vinted-Kategorien (z.B. `5` = Herren)                            | `[5]`                |
| `brand_ids`         | Vinted-Marken-IDs                                                | `[53]`               |
| `size_ids`          | Vinted-Größen-IDs                                                | `[207, 208]`         |
| `status_ids`        | Zustand: `6` Neu mit Etikett, `1` Neu ohne Etikett, `2` Sehr gut, `3` Gut, `4` Zufriedenstellend | `[6, 1, 2]` |
| `color_ids`         | Vinted-Farb-IDs                                                  | `[1]`                |
| `material_ids`      | Vinted-Material-IDs                                              | `[]`                 |
| `ki_typ`            | Welche KI-Regeln gelten: `jeans`, `jacke`, `hoodie` oder `keine`. Ohne Angabe wird der Typ aus Name/Suchbegriff erkannt | `"keine"` |
| `farben_gesperrt`    | Jeans-Farben, die diese Suche nicht will (KI erkennt die Farbe): `blau`, `schwarz`, `grau`, `weiss` | `["schwarz"]` |
| `enabled`           | Suche aktiviert/deaktiviert                                      | `true`               |

**Am einfachsten per Telegram:** Auf vinted.de eine Suche mit allen gewünschten Filtern einstellen und den Link an den Bot schicken — optional mit Namen davor (`Samba LT https://www.vinted.de/catalog?…`). Der Bot übernimmt Suchbegriff, Kategorie, Marken, Größen, Zustand, Farben, Material und Preis aus dem Link und speichert die Suche in `config.json`.

**IDs herausfinden:** Auf vinted.de die gewünschten Filter (Kategorie, Marke, Größe …) setzen und die Zahlen aus der Adresszeile übernehmen — z.B. `…/catalog?catalog[]=5&brand_ids[]=53&size_ids[]=207` → `"catalog_ids": [5], "brand_ids": [53], "size_ids": [207]`. Die Größen-IDs unterscheiden sich je nach Kategorie (Oberteile, Hosen, Schuhe …).

### Einstellungen (`settings`)

| Feld                      | Beschreibung                                                                                     | Standard                  |
| ------------------------- | ------------------------------------------------------------------------------------------------ | ------------------------- |
| `check_interval_minutes`  | Prüfintervall in Minuten (mindestens 1)                                                          | `2`                       |
| `max_listing_age_hours`   | Nur Inserate melden, die höchstens so viele Stunden alt sind (0 = kein Limit)                    | `5`                       |
| `ruhezeit`                | Keine Suchen in diesen Stunden, z. B. `[2, 7]` = 2:00 bis 6:59 (spart KI-Kontingent; `[]` = aus) | `[]`                      |
| `max_workers`             | Parallele Such-Threads                                                                           | `3`                       |
| `seen_listings_file`      | Pfad zur Datei mit bereits gesehenen IDs                                                         | `data/seen_listings.json` |
| `log_file`                | Pfad zur Logdatei (wird bei 5 MB rotiert, 3 alte Dateien bleiben)                                | `logs/bot.log`            |
| `port`                    | Port des Web-Dashboards (5001, damit er neben dem Kleinanzeigen-Bot auf 5000 laufen kann) | `5001` |
| `host`                    | Wer das Dashboard öffnen kann. Es hat kein Passwort: `127.0.0.1` = nur dieser Rechner. `0.0.0.0` = jedes Gerät im Netz (z. B. auf dem Pi, um es vom Handy aus zu öffnen; nur im eigenen WLAN) | `127.0.0.1` |
| `max_hashtags`            | Ab so vielen Hashtags in Titel + Beschreibung gilt ein Inserat als Reseller und wird nicht gemeldet (0 = aus). Gewerbliche Verkäufer werden immer aussortiert (pro Suche erlauben mit `"allow_business": true`); die KI sortiert Inserate mit Studio-/Shop-Fotos aus | `3` |
| `keywords_blocked_jeans` (auch `_jacke`, `_hoodie`) | Sperrwörter, die für alle Suchen dieses Typs gelten — zusätzlich zu den eigenen `keywords_blocked` der Suche | `[]` |
| `always_send_below_eur`   | Inserate unter diesem Preis werden immer gemeldet (💸) — ohne Sperrwörter, Reseller-Filter und KI; nur das Höchstalter gilt (0 = aus) | `5` |
| `hot_min_likes` / `hot_max_age_minutes` | Inserate mit so vielen Likes, die laut Inseratsseite höchstens so viele Minuten alt sind, werden sofort gemeldet (⚡) — ohne Filter und KI; auch wenn sie kurz vorher schon einmal abgelehnt wurden (0 = aus) | `2` / `1` |
| `hot_stufen` | Weitere Hot-Stufen als `[Likes, Minuten]`, z. B. `[[3, 2]]` = auch 3 Likes in den ersten 2 Minuten gilt als hot | `[]` |
| `min_gesamt`              | Jeans unter dieser Gesamtnote (0-10) werden nicht gemeldet. Gesamt = Waschung (KI, halb gewichtet, hochskaliert) + Schnitt (Straight/Baggy/Bootcut/Flared voll, Slim halb) + Preis im Verhältnis zu `max_price` | `7.5` |
| `min_waschung`            | Jeans mit KI-Waschungsnote darunter werden nie gemeldet, auch nicht bei ⭐-Modellen (keine sichtbare Waschung = höchstens 3). `0` = aus | `0` |
| `min_waschung_gute_form`  | Niedrigere Mindest-Waschung für gefragte Schnitte (Flared, Bootcut, Baggy, Straight mit mittlerer Waschung). `0` = wie `min_waschung` | `0` |
| `min_waschung` (pro Suche) | Eigene Mindest-Waschung nur für diese Suche, ersetzt beide Werte oben, z. B. `0` bei Levi's (schlichte 501 verkaufen sich trotzdem schnell) | – |
| `ki_nach_senden` | `true` = Treffer gehen direkt nach den schnellen Regeln (Preis, Keywords, Reseller) raus; die KI prüft danach und trägt ihr Ergebnis in dieselbe Telegram-Nachricht ein („🤖 KI prüft noch …“ → Note bzw. „❌ KI sagt nein: …“) | `false` |
| `ki_eine_anfrage` | Fotocheck und Reseller-Analyse (`ki_analyse`) in **einer** Gemini-Anfrage statt zwei (halber Verbrauch, weniger Treffer laufen ins Minutenlimit). Die KI bekommt Titelbild, zweites Foto und die letzten Fotos (dort ist meist das Etikett), liest das Modell („501“, „Larkee“) und sagt, wie sicher sie ist. Ein gutes Modell laut Etikett (`keywords_preferred`) oder echte Vintage-Levi's (Made in USA, Big E) überspringen die Waschungs- und Gesamtnote; ist die KI unsicher, wird nicht aussortiert, sondern mit „❓ KI unsicher“ geschickt | `true` |
| – | **Lernen:** Von der KI aussortierte Teile, die dann schnell verkauft waren, und deine 👍/👎 landen als Beispielbilder in `data/referenzen_auto/` (höchstens 6 pro Ordner) und werden wie die Bilder aus `referenzen/` mitgeschickt. Telegram-Befehl `lernen`: welche Regel in den letzten 7 Tagen wie viele Schnellverkäufe aussortiert hat | – |
| `min_beinoeffnung_cm`     | Hosen, deren Beinöffnung laut Beschreibung kleiner ist, werden ohne KI aussortiert (enger Schnitt). `0` = aus | `18` |
| `ohne_print_vorne` (pro Suche) | KI sortiert Hosen mit großem Print/Logo vorne aus (z. B. Levi's) | aus |
| `modelle_per_ki` (pro Suche) | Steht keins der `keywords_any`-Wörter im Titel, wird das Inserat nicht sofort aussortiert: die KI sucht Modell (Etikett) bzw. Form (Bootcut/Flared, `bevorzugt_ki_fit`) auf den Fotos. Gesendet wird nur, wenn sie es findet (diese Treffer warten auf die KI, auch mit `ki_nach_senden`) | aus |
| `bevorzugt_form` (pro Suche) | Bevorzugte Modellnummern (z. B. 512, 507) zählen nur, wenn eins dieser Wörter im Titel steht oder die KI die Form auf den Fotos erkennt (`bevorzugt_ki_fit`, Standard `["bootcut", "flared"]`). Die Form-Wörter selbst zählen immer. Beispiel Levi's: `["bootcut", "boot cut", "flare", "flared"]` | – |
| `max_preis_woerter` (pro Suche) | Niedrigere Preisgrenze für bestimmte Wörter in Titel/Beschreibung, z. B. `{"501": 8}` = 501 nur unter 8 € | – |
| `ziel_pro_stunde`         | Automatische Strenge: Wie viele Meldungen pro Stunde gewünscht sind. Alle 10 Minuten wird `min_gesamt` um 0,5 erhöht (zu viele) oder gesenkt (zu wenige). Der aktuelle Wert steht in `data/auto_strenge.json`. `0` = aus | `0` |
| `min_gesamt_untergrenze`  | Tiefster Wert, auf den die automatische Strenge `min_gesamt` senkt | `2` |
| `min_gesamt_obergrenze`   | Höchster Wert, auf den die automatische Strenge `min_gesamt` hebt | `9.5` |
| `verkaeufer_name_woerter` | Steht eines dieser Wörter im Verkäufernamen (z. B. „vintagestore“, „totorevint“, „retro_finds“, „friperie_lea“), gilt er als Reseller. Trennzeichen zählen nicht („pingu87_second_hand“ = „secondhand“), „vinted“ im Namen auch nicht | `["vint", "retro", "thrift", "frip", "archive", "resell", "secondhand", "2ndhand"]` |
| `max_emojis`              | Ab so vielen Emojis in Titel + Beschreibung gilt ein Inserat als Reseller (0 = aus). Die KI sortiert außerdem Inserate aus, deren Titelbild das Teil getragen zeigt | `5` |
| Immer aktiv | Rabatt für Follower in Titel/Beschreibung = Reseller; die KI sortiert Titelbilder auf reinweißem Hintergrund aus | |
| `verkaeufer_gesperrt` | Verkäufernamen, deren Inserate nie gemeldet werden (z. B. erkannte Reseller). Zusätzlich gilt die Liste in `data/gesperrte_verkaeufer.json`, die im laufenden Betrieb ergänzt werden kann (ohne Neustart) — in Telegram per Antwort „sperr verkäufer“ auf eine Angebots-Meldung | `["val35140"]` |
| `schnell_verkauft_minuten` | Jedes frische Inserat der Suchen (ohne weitere Regeln) wird nach so vielen Minuten nochmal geprüft; ist es dann verkauft, kommt eine kurze 💨-Meldung. Zum Lernen, was schnell weggeht. `0` = aus | `0` |
| `angebot_rabatt_prozent`  | Knopf 💬 Preisvorschlag: so viel Prozent unter dem gemeldeten Preis wird geboten (braucht `vinted` in `credentials.json`) | `20` |
| `nachricht_verkaeufer`    | Text, den der Knopf 📏 Maße fragen an den Verkäufer schickt | Frage nach Maßen |
| `price_tolerance_eur`     | So viele Euro darf der Gesamtpreis inkl. Käuferschutz und Versand über `max_price` liegen | `0` |
| `nur_artikelpreis`        | `true`: Nur der Preis des Verkäufers zählt für `max_price`, Versand und Käuferschutz werden ignoriert (dann gilt `price_tolerance_eur` nicht) | `false` |
| `ki_bildcheck`            | KI-Bildprüfung per Google Gemini (Schlüssel unter `gemini.api_key` in `credentials.json`): Jeans bekommen Waschung, Y2K-Punkte, Honeycombs, Distressing, Kontrastnähte und Fit, Skinny-Jeans werden nicht gemeldet; Jacken nur mit Fell innen oder Fellkragen; Hoodies nur mit Fell/Teddyfutter oder gutem Print. Referenzbilder liegen in `referenzen/`. Ist das Tageskontingent des Modells (`gemini.model`, Standard `gemini-flash-lite-latest`) aufgebraucht, nimmt der Bot `gemini-3.1-flash-lite` mit eigenem Kontingent (anderes per `gemini.fallback_model`, `""` = keins) | `true` |
| `autostart`               | Bot nach Neustart des Servers automatisch starten                                                | `true`                    |

---

## Desktop-App: Zentrale, Fotos, KI (nur am PC)

Auf dem PC wird der Bot zur App mit Listing-Zentrale, Bildbearbeitung und KI-Chat (kostenloses Gemini). Auf dem Raspberry Pi bleibt alles aus (Standard), dort ändert sich nichts.

**Einrichten (einmalig, im Bot-Ordner):**

```bash
.venv\Scripts\activate
pip install -r requirements-app.txt
powershell -ExecutionPolicy Bypass -File deploy\windows\verknuepfung_erstellen.ps1
```

Danach liegt „Vinted Zentrale“ auf dem Desktop: rechts anklicken > *An Taskleiste anheften*. Ein Klick startet den Bot unsichtbar im Hintergrund (falls er nicht schon läuft) und öffnet die Zentrale als eigenes Fenster. Log des Hintergrundprozesses: `logs/server_konsole.log`. Beim Start holt sich die App automatisch den neuesten Code von `main` (derselbe Stand wie auf dem Pi; eigene lokale Änderungen bleiben, bei Konflikten oder wenn `selftest.py` fehlschlägt startet der alte Stand), installiert bei Bedarf Pakete nach und startet den Bot neu. Log: `logs/app_update.log`.

**config.json → `settings`:**

| Feld | Bedeutung |
| --- | --- |
| `funde_in_app` | `true` = die App-Seite „Telegram“ zeigt den Bot-Chat 1:1 (Treffer mit Knopf „📥 In Zentrale“, Antworten, deine Nachrichten) |
| `telegram_meldungen` | `false` = Treffer nur noch in der App, nicht mehr in Telegram (nur zusammen mit `funde_in_app`) |
| `ki_analyse` | `true` = jeder Treffer bekommt die 6-Punkte-Analyse (Echtheit, Etikett, Mängel, Schnitt/Waschung, schlechte Fotos, Gewinn). Braucht den Gemini-Schlüssel |
| `min_gewinn_eur` | Treffer mit kleinerem geschätztem Gewinn werden nicht gemeldet (0 = aus) |
| `versand_schaetzung_eur` | Versand für die Gewinnrechnung, wenn das Inserat keinen zeigt (Standard 4,50) |
| `freistell_modell` | `birefnet-general` (beste Kanten, braucht kurz ~8 GB RAM) oder `isnet-general-use` (~1 GB, schwächer) |

**Bot läuft auf einem anderen Gerät (Pi), die App auf dem PC („Nur-App“):** Auf https://my.telegram.org unter „API development tools“ eine App anlegen und in die `credentials.json` des PCs eintragen:

```json
"telegram_konto": {"api_id": 1234567, "api_hash": "…", "bot": "@BenutzernameDesBots"}
```

Dann meldet sich die App einmal mit deiner Telefonnummer und dem Login-Code von Telegram an (Seite „Telegram“) und zeigt deinen Chat mit diesem Bot 1:1: Fotos, Knöpfe, Bearbeitungen, Löschungen. Nachrichten aus dem Eingabefeld gehen als du an den Bot. Der PC sucht dann selbst nicht mehr und fragt Telegram nicht mit dem eigenen `bot_token` ab (sonst Streit mit dem Pi, HTTP 409). Die Anmeldung liegt in `data/tgkonto/` und darf den PC nicht verlassen.

**credentials.json:** Chat, Listing-Texte und Analyse laufen über den vorhandenen `gemini`-Block (kostenloses Kontingent, keine Kosten). Optional `"chat_model"` im `gemini`-Block.

**Die App hat 3 Seiten:** *Listing-Zentrale* (Artikel, Texte zum Kopieren, Statistik), *Telegram* (der Bot-Chat 1:1, Treffer mit „📥 In Zentrale“; EK inkl. Käuferschutz + Versand wird übernommen) und *Fotos* (Fotos inkl. Zettel hochladen → Beton-Hintergrund mit Perspektive und Licht wie im Original, nichts wird abgeschnitten; Zettel und Etikett werden gelesen, Titel/Hashtags geschrieben, alles landet in der Zentrale, ZIP zum Laden). Telegram bleibt reiner Sniper-Bot. Unten rechts „KI fragen“: Chat über Artikel, Preise und Verkäufe.

Daten liegen in `data/zentrale/` (`zentrale.json`, `fotos/`, `thumbs/`, nicht in Git). Der Bot loggt sich nirgends ein, kauft nichts und postet nichts.

## Betrieb auf dem Raspberry Pi

Der Bot läuft auf dem Pi in `~/VintedSniperBot` als systemd-Dienst `vintedbot` (Port 5001). Die Dateien in `deploy/` sind die Vorlagen dafür.

- **Automatische Updates:** `vintedbot-update.timer` startet alle 5 Minuten `deploy/update.sh`. Gibt es neue Commits auf `main`, holt das Skript sie (`git reset --hard origin/main`), installiert bei geänderter `requirements.txt` die Pakete neu und startet den Bot neu. Der zuletzt vollständig ausgerollte Commit steht in `data/deployed_commit` — schlägt die Paketinstallation oder der Neustart fehl, wird das Update beim nächsten Lauf wiederholt. Also einfach pushen — spätestens 5 Minuten später läuft der neue Stand auf dem Pi.
- **Nicht im Repo, bleiben lokal:** `config.json` (wird beim ersten Start leer angelegt und danach vom Bot selbst geändert), `credentials.json`, `data/`, `logs/`. Direkte Änderungen an anderen Dateien auf dem Pi werden beim nächsten Update überschrieben.
- Zugriff auf das private Repo über einen Deploy-Key (nur Lesen) in `~/.ssh/vintedbot_deploy`.

```bash
sudo systemctl restart vintedbot             # Bot neu starten
tail -f ~/VintedSniperBot/logs/bot.log       # Bot-Log
journalctl -u vintedbot-update -n 20         # Update-Log
```

### Reseller-Website (Seite „Snipebot“)

Die Website (https://reseller-website-6ipw.netlify.app) zeigt Status, Suchen und Funde des Bots und schickt Befehle zurück (Start/Stop, Suche an/aus, Preis, neue Suche per Link, Fund ausblenden). Der Pi ist aus dem Internet nicht erreichbar, deshalb meldet sich der Bot selbst alle 15 Sekunden bei `/api/sniper` der Website (`bot/bruecke.py`) und führt die Befehle über sein eigenes Dashboard aus. Die Website bekommt nur Funde der letzten 2 Tage (`MAX_TAGE` in `bot/bruecke.py`).

1. Auf der Website unter *Snipebot* „Schlüssel erstellen“ tippen → `bruecke.json` wird heruntergeladen.
2. Deren `website` und `schluessel` in die `credentials.json` des Pi eintragen:
   ```json
   "bruecke": {"website": "https://reseller-website-6ipw.netlify.app", "schluessel": "<aus bruecke.json>"}
   ```
   Ein Neustart ist nicht nötig, der Bot liest den Block innerhalb einer Minute.
3. Damit Funde ankommen: in `config.json` unter `"settings"` `"funde_in_app": true` (dafür Bot neu starten).

---

## Funktionsweise

- Der Bot ruft für jede Suche die Vinted-Katalogseite **sortiert nach „Neueste zuerst“** ab (96 Inserate pro Seite, max. 2 Seiten pro Durchlauf) und liest die darin eingebetteten Inseratsdaten aus: Titel, Preis, Preis inkl. Käuferschutz, Marke, Größe, Zustand, Bild.
- Preis-, Kategorie-, Marken-, Größen- und Zustandsfilter werden direkt an Vinted übergeben.
- Vinted zeigt in den Suchergebnissen kein Einstelldatum. Deshalb gilt: **Der erste Durchlauf einer neuen Suche markiert alle aktuell vorhandenen Inserate als gesehen**, ohne Benachrichtigung. Ab dem zweiten Durchlauf werden nur Inserate gemeldet, die neu dazugekommen sind.
- Alle Suchen laufen **parallel** (Thread Pool mit `max_workers` Threads).
- Für Inserate, die die Filter bestehen, lädt der Bot zusätzlich die Inseratsseite: Hochladezeit, Versandpreis und Verkäuferbewertung. Zu alte Inserate (z.B. nach einer Preissenkung wieder aufgetaucht) und ein Gesamtpreis über `max_price` werden dort aussortiert.
- **Gemeinsame Abrufe:** Suchen, die sich nur in Marke und Preis unterscheiden (gleiche Kategorie, Größen, Farben, Zustände, Suchbegriff), teilen sich eine Vinted-Anfrage; die Treffer werden über den Markennamen und den eigenen Preisrahmen der Suche zugeordnet. Den Markennamen lernt der Bot im ersten Durchlauf jeder Suche aus ihrer eigenen Anfrage. So kann der Bot bei gleicher Last öfter nachsehen (bei Suchen mit mehreren Marken, sobald jede Marke einmal aufgetaucht ist).
- **Schutz vor Sperren durch Vinted:** Der Bot fragt mit dem Verbindungs-Fingerabdruck von Chrome an (`curl_cffi`), schickt die Anfragen einzeln mit zufälligen Abständen (0,4–1 s) statt gebündelt und variiert das Intervall um ±15 %. Bekommt eine Suche auch mit neuer Sitzung HTTP 403, sperrt Vinteds Bot-Schutz die IP: Dann fragt der Bot **30 Minuten lang gar nicht** bei Vinted an (jede Anfrage würde die Sperre verlängern), danach versucht er es wieder. 404 und ein zweites 403 werden nicht wiederholt.
- Benachrichtigungen werden als Telegram-Nachricht mit Bild versendet; schlägt das fehl, nur als Text. Sie sind bewusst kurz und ohne Emojis: Titel, Gesamtpreis (inkl. Käuferschutz und Versand) fett in eigener Zeile, Marke und Größe, Sterne des Verkäufers, KI-Bewertung, Link. HOT-Meldungen behalten ihr gelbes Banner.
- `data/seen_listings.json` speichert pro Suche, welche Inserate schon geprüft wurden, und welche schon gemeldet wurden (keine doppelten Meldungen). Einträge älter als 7 Tage werden beim Start bereinigt. Neue Treffer werden sofort nach dem Senden gespeichert, damit ein Neustart (z.B. durch das Auto-Update) keine doppelten Meldungen erzeugt; scheitert das Senden an alle Empfänger, wird es im nächsten Durchlauf erneut versucht (max. 3×).

---

## Projektstruktur

```
VintedResellingBot/
├── server.py               — Flask-Webserver & Bot-Steuerung (Einstiegspunkt)
├── einstellungen.json      — Gemeinsame Suchen & Regeln aller Bots
├── config.json             — Lokale Abweichungen (gitignored, vom Bot geändert)
├── deploy/                 — systemd-Units & Auto-Updater für den Raspberry Pi
├── credentials.json        — Sensitive Zugangsdaten (gitignored)
├── requirements.txt        — Python-Abhängigkeiten
├── bot/
│   ├── main.py             — Orchestrierung, Config-Laden, Seen-Listings
│   ├── scraper.py          — Vinted-Scraper & Angebotsfilter
│   ├── notifier.py         — Telegram Bot API Benachrichtigungen
│   └── feedback.py         — Verbesserungsvorschläge speichern & als GitHub-Issue anlegen
├── frontend/
│   ├── index.html          — Dashboard (Start/Stop, Suchen, Status)
│   ├── log.html / log.js   — Log-Viewer
│   ├── feedback.html / .js — Liste der Verbesserungsvorschläge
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
- Ändert Vinted das Seitenlayout, meldet das Log „No search result found on Vinted page“ — dann muss `bot/scraper.py` angepasst werden. Kann 15 Minuten lang keine einzige Suche geladen werden (Layout-Änderung, Sperre, Captcha), schickt der Bot eine Warnung per Telegram und meldet sich wieder, sobald Vinted erreichbar ist.
- Sperr- und ⭐-Wörter pro Suche per Telegram: `sperren <name>: short, skinny`, `entsperren <name>: skinny`, `bevorzugen <name>: larkee, 501`, `nicht bevorzugen <name>: 501`, `wörter <name>` zeigt beide Listen. Keywords bis 5 Zeichen zählen nur als eigenes Wort (`short` trifft „Shorts“, aber nicht „Shortcut“), längere auch als Wortteil. Geprüft werden nur Titel und Marke, nicht die Beschreibung.
- `löschen <name>` per Telegram entfernt eine Suche endgültig; die Antwort enthält einen Link, mit dem sie sich wiederherstellen lässt (Pflicht-, Sperr- und ⭐-Wörter ausgenommen; die Befehle zum Neusetzen der Sperr- und ⭐-Wörter stehen in der Antwort).
- Stop/Start/Status per Telegram-Nachricht funktioniert nur von Chat-IDs, die in `chat_id` eingetragen sind — Nachrichten von anderen Chats werden ignoriert.
- **Verbesserungsvorschläge**: Jeder Text an den Bot, der kein Befehl ist, wird als Vorschlag gespeichert — ebenso jede Antwort auf eine Bot-Nachricht (bei einer Angebots-Meldung inkl. Anzeige). Gespeichert wird in `data/feedback.json` (Dashboard-Seite `/feedback`) und, wenn `github` in `credentials.json` eingetragen ist, als GitHub-Issue mit Label `feedback`. Dort liest Claude Code sie aus und schließt sie nach dem Umsetzen. Ist GitHub nicht erreichbar, wird das Issue beim nächsten Vorschlag bzw. Neustart nachgeholt. `hilfe` zeigt alle Befehle.
- **FlipTrack**: Antwort `fliptrack [preis] [zustand]` auf eine Angebots-Meldung legt den Artikel in FlipTrack an (Kategorie Kleidung, Titel als Produkt, Marke, Größe, Einkaufspreis, heutiges Datum, Quelle Vinted, Anzeigen-Link, Notizen mit Verkäufer-Bewertung/KI/bevorzugten Wörtern, Status Lager, Anzeigenbild). Die erste Zahl ist der Preis, die zweite der Zustand 1–6 (`fliptrack 25 3`); ohne Angaben gilt der Gesamtpreis aus der Meldung (mit Käuferschutz und Versand). Die Meldung zeigt keinen Zustand mehr: ohne zweite Zahl gilt der Standard-Zustand (bei älteren Meldungen noch der Zustand laut Vinted). Eine schon eingetragene Anzeige wird nicht doppelt angelegt. Zugang in `credentials.json` unter `"fliptrack": {"supabase_url", "anon_key", "email", "password"}` — derselbe Block wie im Kleinanzeigen-Bot. Jeder Chat in `chat_id` kann so in dieses FlipTrack-Konto speichern.
- `stop` / `start` per Telegram pausiert bzw. setzt nur die Benachrichtigungen des eigenen Chats fort; die Suche läuft für die anderen Empfänger weiter (gespeichert in `data/paused_chats.json`). Die Suche komplett anhalten geht über das Dashboard.
