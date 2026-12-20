# Preiskalkulation (OrcaSlicer-Plugin)

Ein Python-Plugin, das nach jedem Slice berechnet, was die Produkte auf der aktuellen Platte kosten und
wofür sie verkauft werden müssen. Es nutzt dasselbe Kostenmodell wie Bambuddy (Filament pro kg, Strom pro
kWh, Maschinenverschleiß pro Stunde) und rechnet daraus einen Verkaufspreis mit Marge, Gebühren und MwSt.

## Installation

1. OrcaSlicer → Plugins-Dialog → *Aus Datei installieren* → `print_price.py` wählen.
2. Die Abfrage nach der **Tools-Berechtigung** bestätigen. Das Plugin liest damit die Slice-Statistik
   und die Preise aus den Presets.
3. Im Plugins-Dialog *Preiskalkulation* ausführen. Rechts neben der 3D-Ansicht öffnet sich ein Panel.

## Rechnung

| Posten | Herkunft |
| --- | --- |
| Material | Gramm je Filament-Slot × `filament_cost` des Slot-Presets. Ist dort kein Preis gesetzt, gilt der Standardpreis. |
| Strom | Druckzeit × Ø Leistungsaufnahme × Strompreis |
| Maschine | Druckzeit × Orca „Time cost“ (Druckereinstellungen). Ist dort nichts gesetzt, gilt der Maschinensatz des Plugins. |
| Fehldruck-Puffer | Produktionskosten × (1 / (1 − Fehldruckquote) − 1), also die erwarteten Kosten der Nachdrucke |
| Arbeit | Arbeitszeit je Platte × Stundenlohn |
| Extras | je Stück, z. B. Verpackung |

Daraus ergibt sich: Nettopreis = Selbstkosten / (1 − Marge − Gebühren). Marge und Gebühren sind also
Anteile am Nettopreis, sodass nach Abzug der Gebühren genau die eingestellte Marge als Gewinn übrig bleibt.
Bruttopreis = Netto × (1 + MwSt.), aufgerundet auf den eingestellten Schritt. Kleinunternehmer (§ 19
UStG) tragen bei der MwSt. 0 ein.

Die Kosten der Platte werden nach Gewicht auf die einzelnen Stücke verteilt. Die Arbeitszeit wird
gleichmäßig auf alle Stücke verteilt. Die Druckzeit eines Objekts kennt der Slicer nicht einzeln, daher
ist die Verteilung über das Gewicht eine Näherung.

## Bambuddy

Unter *Einstellungen → Bambuddy* trägst du die Adresse, einen API-Key (Rechte: Einstellungen lesen,
Drucker lesen) und optional den Druckernamen ein. Danach klickst du *Sätze aus Bambuddy laden*. Das
Plugin übernimmt den Standard-Filamentpreis, den Strompreis, die Währung und den Verschleiß pro Stunde
des Druckers. Beim ersten Abruf fragt OrcaSlicer nach der Netzwerk-Erlaubnis. Nach der Bestätigung
musst du noch einmal klicken.

Der API-Key liegt im Klartext in der Plugin-Konfiguration. Nimm deshalb einen Key, der nur lesen darf.

## Tests

```bash
python3 -m unittest plugins/print_price/test_print_price.py
```
