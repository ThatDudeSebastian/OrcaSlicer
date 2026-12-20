# /// script
# requires-python = ">=3.12"
#
# [tool.orcaslicer.plugin]
# name = "Preiskalkulation"
# description = "Berechnet nach jedem Slice Selbstkosten und Verkaufspreis je Produkt: Material, Strom, Maschine, Fehldrucke, Arbeit, Marge, Gebühren und MwSt. Sätze optional aus Bambuddy."
# author = "ThatDudeSebastian"
# version = "1.0.0"
# ///
"""Preiskalkulation: what the products on the current plate must sell for.

Run it from the Plugins dialog. It docks a panel beside the 3D view and recalculates after every
slice (or with its "Berechnen" button). The cost model is Bambuddy's -- filament per kg, electricity
per kWh, machine wear per hour -- extended to a selling price:

    production   = material + energy + machine
    failures     = production * (1 / (1 - failure_rate) - 1)   expected cost of the reprints
    cost         = production + failures + labour + extras per piece
    net price    = cost / (1 - margin - fees)                   margin and fees as shares of the net price
    gross price  = net price * (1 + VAT), rounded up to the configured step

Material is priced per filament slot from the slot's Orca preset (filament_cost), or from the default
price when the preset has none. The machine rate is the printer preset's "Time cost" when it is set,
else the plugin's own. Plate costs are split over the pieces by their weight; labour per plate is split
evenly, as handling a piece does not depend on its weight.

Threading: orca.host.tools may only be called from the Script worker, never from the UI thread that
runs on_message and on_lifecycle_event. execute() is therefore a coroutine that stays alive while
the panel is open and works through a queue; the UI-thread callbacks only post requests into it.
"""
import asyncio
import json
import math
import urllib.error
import urllib.request

import orca

TITLE = "Preiskalkulation"

DEFAULTS = {
    "currency": "€",
    "default_filament_cost_per_kg": 25.0,
    "prefer_orca_filament_cost": True,
    "energy_price_per_kwh": 0.30,
    "printer_power_w": 150.0,
    "use_orca_time_cost": True,
    "machine_cost_per_hour": 0.30,
    "failure_rate_percent": 5.0,
    "labor_rate_per_hour": 20.0,
    "labor_minutes_per_plate": 10.0,
    "extra_cost_per_piece": 0.0,
    "profit_margin_percent": 30.0,
    "fees_percent": 0.0,
    "vat_percent": 19.0,
    "round_up_to": 0.10,
    "auto_update": True,
    "bambuddy_url": "",
    "bambuddy_api_key": "",
    "bambuddy_printer": "",
}

# Allowed range of every numeric setting: (min, max).
_RANGES = {
    "default_filament_cost_per_kg": (0.0, 10000.0),
    "energy_price_per_kwh": (0.0, 100.0),
    "printer_power_w": (0.0, 10000.0),
    "machine_cost_per_hour": (0.0, 10000.0),
    "failure_rate_percent": (0.0, 50.0),
    "labor_rate_per_hour": (0.0, 10000.0),
    "labor_minutes_per_plate": (0.0, 10000.0),
    "extra_cost_per_piece": (0.0, 10000.0),
    "profit_margin_percent": (0.0, 90.0),
    "fees_percent": (0.0, 50.0),
    "vat_percent": (0.0, 50.0),
    "round_up_to": (0.0, 1000.0),
}
_BOOLS = ("prefer_orca_filament_cost", "use_orca_time_cost", "auto_update")
_STRINGS = ("currency", "bambuddy_url", "bambuddy_api_key", "bambuddy_printer")

_CURRENCY_SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£", "JPY": "¥", "CNY": "¥", "CHF": "CHF", "PLN": "zł",
                     "SEK": "kr", "NOK": "kr", "DKK": "kr", "CZK": "Kč", "AUD": "A$", "CAD": "C$"}


class PriceError(ValueError):
    """A setting or a slice result the calculation cannot work with; its text is shown to the user."""


# ---------------------------------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------------------------------

def normalize_config(raw):
    """The settings with every key present, numbers clamped to their range and types fixed."""
    cfg = dict(DEFAULTS)
    if isinstance(raw, dict):
        for key in DEFAULTS:
            if key in raw and raw[key] is not None:
                cfg[key] = raw[key]
    for key, (low, high) in _RANGES.items():
        try:
            value = float(str(cfg[key]).replace(",", "."))
        except (TypeError, ValueError):
            value = float(DEFAULTS[key])
        if not math.isfinite(value):
            value = float(DEFAULTS[key])
        cfg[key] = min(high, max(low, value))
    for key in _BOOLS:
        cfg[key] = cfg[key] if isinstance(cfg[key], bool) else str(cfg[key]).lower() in ("1", "true", "yes", "on")
    for key in _STRINGS:
        cfg[key] = str(cfg[key] or "").strip()
    cfg["currency"] = cfg["currency"][:8] or DEFAULTS["currency"]
    return cfg


def public_config(cfg):
    """The settings as the page sees them: the API key is never sent back, only whether one is stored."""
    out = {key: value for key, value in cfg.items() if key != "bambuddy_api_key"}
    out["has_bambuddy_api_key"] = bool(cfg.get("bambuddy_api_key"))
    return out


def merge_page_config(stored, submitted):
    """The stored settings updated with those the page submitted. An empty API key field keeps the stored
    key (the page never receives it); clear_bambuddy_api_key removes it."""
    merged = dict(stored)
    for key in DEFAULTS:
        if key in submitted:
            merged[key] = submitted[key]
    if not str(submitted.get("bambuddy_api_key") or "").strip():
        merged["bambuddy_api_key"] = stored.get("bambuddy_api_key", "")
    if submitted.get("clear_bambuddy_api_key"):
        merged["bambuddy_api_key"] = ""
    return normalize_config(merged)


def first_number(text):
    """The first entry of a setting value as OrcaSlicer writes it ("24.99", "25,30" for a vector)."""
    if text is None:
        return None
    try:
        return float(str(text).split(",")[0].strip())
    except ValueError:
        return None


def setting_value(reply, key):
    """The value of `key` in a settings_get reply, or None."""
    for item in (reply or {}).get("items", []):
        if item.get("key") == key:
            return item.get("value")
    return None


# ---------------------------------------------------------------------------------------------------
# Calculation
# ---------------------------------------------------------------------------------------------------

def round_up(value, step):
    """`value` rounded up to a multiple of `step`; unchanged for a step of 0."""
    if step <= 0:
        return value
    # The rounding of the quotient keeps 12.30 / 0.10 = 122.999... from becoming 12.40.
    return math.ceil(round(value / step, 6)) * step


def _pieces(stats):
    """The pieces on the plate as [(product name, grams)], one per object instance. A G-code file opened
    for viewing has no objects: the plate is then one piece."""
    pieces = [(str(o.get("name") or "Objekt"), max(0.0, float(o.get("g") or 0.0))) for o in stats.get("objects") or []]
    return pieces or [("Platte", float(stats["summary"].get("filament_g") or 0.0))]


def calculate(stats, slot_prices, orca_time_cost, raw_config):
    """The price calculation for a plate.

    stats: plate_slice_stats's reply with "objects". slot_prices: {slot: price per kg from the slot's
    preset, or None}. orca_time_cost: the printer preset's time_cost (money per hour) or None.
    """
    c = normalize_config(raw_config)
    margin = c["profit_margin_percent"] / 100.0
    fees = c["fees_percent"] / 100.0
    if margin + fees >= 0.95:
        raise PriceError("Gewinnmarge und Gebühren zusammen müssen unter 95 % liegen.")
    summary = stats.get("summary") or {}
    seconds = float(summary.get("time_s") or 0.0)
    if seconds <= 0:
        raise PriceError("Der Slice hat keine Druckzeit. Bitte die Platte neu slicen.")
    hours = seconds / 3600.0
    notes = []

    material = 0.0
    filaments = []
    for filament in summary.get("filaments") or []:
        grams = float(filament.get("g") or 0.0)
        if grams <= 0:
            continue
        slot = int(filament.get("slot") or 0)
        price = slot_prices.get(slot)
        source = "Orca"
        if not c["prefer_orca_filament_cost"] or price is None or price <= 0:
            if c["prefer_orca_filament_cost"]:
                notes.append(f"Filament-Slot {slot} hat in Orca keinen Preis, verwendet wird der Standardpreis.")
            price, source = c["default_filament_cost_per_kg"], "Standard"
        cost = grams / 1000.0 * price
        material += cost
        filaments.append({"slot": slot, "g": grams, "price_per_kg": price, "source": source, "cost": cost})
    if not filaments:
        raise PriceError("Der Slice verbraucht kein Filament.")

    energy_kwh = c["printer_power_w"] / 1000.0 * hours
    energy = energy_kwh * c["energy_price_per_kwh"]
    if c["use_orca_time_cost"] and orca_time_cost is not None and orca_time_cost > 0:
        machine_rate, machine_source = orca_time_cost, "Orca (Time cost)"
    else:
        machine_rate, machine_source = c["machine_cost_per_hour"], "Plugin"
    machine = hours * machine_rate

    production = material + energy + machine
    failure_rate = c["failure_rate_percent"] / 100.0
    failures = production * (1.0 / (1.0 - failure_rate) - 1.0)
    labor = c["labor_minutes_per_plate"] / 60.0 * c["labor_rate_per_hour"]

    pieces = _pieces(stats)
    count = len(pieces)
    extras = c["extra_cost_per_piece"] * count
    cost_total = production + failures + labor + extras

    divisor = 1.0 - margin - fees
    vat_rate = c["vat_percent"] / 100.0

    def price_of(cost):
        net = cost / divisor
        return {"cost": cost, "net": net, "profit": net * margin, "fees": net * fees, "vat": net * vat_rate,
                "gross": net * (1.0 + vat_rate)}

    # Split the plate over its pieces: machine-bound costs by weight, labour evenly.
    total_g = sum(g for _, g in pieces)
    products = {}
    for name, grams in pieces:
        share = grams / total_g if total_g > 0 else 1.0 / count
        piece_cost = (production + failures) * share + labor / count + c["extra_cost_per_piece"]
        product = products.setdefault(name, {"name": name, "count": 0, "g": 0.0, "cost": 0.0})
        product["count"] += 1
        product["g"] += grams
        product["cost"] += piece_cost

    rows = []
    plate_rounded = 0.0
    for product in products.values():
        unit = price_of(product["cost"] / product["count"])
        unit_rounded = round_up(unit["gross"], c["round_up_to"])
        plate_rounded += unit_rounded * product["count"]
        rows.append({"name": product["name"], "count": product["count"], "g_per_piece": product["g"] / product["count"],
                     "unit": unit, "unit_price": unit_rounded,
                     "unit_price_net": unit_rounded / (1.0 + vat_rate)})

    return {
        "currency": c["currency"],
        "time_s": seconds,
        "filament_g": float(summary.get("filament_g") or sum(f["g"] for f in filaments)),
        "pieces": count,
        "filaments": filaments,
        "breakdown": {
            "material": material,
            "energy": energy,
            "energy_kwh": energy_kwh,
            "machine": machine,
            "machine_rate": machine_rate,
            "machine_source": machine_source,
            "failures": failures,
            "labor": labor,
            "extras": extras,
        },
        "plate": price_of(cost_total),
        "plate_price": plate_rounded,
        "products": rows,
        "rates": {"margin_percent": c["profit_margin_percent"], "fees_percent": c["fees_percent"],
                  "vat_percent": c["vat_percent"], "failure_rate_percent": c["failure_rate_percent"]},
        "notes": notes,
    }


# ---------------------------------------------------------------------------------------------------
# Bambuddy
# ---------------------------------------------------------------------------------------------------

# OrcaSlicer asks before a plugin's first connection to a host; off the UI thread that first attempt is
# refused while the question is shown, and a Yes lets the next attempt through.
_NETWORK_PROMPT = ("OrcaSlicer fragt nach der Erlaubnis, Bambuddy zu erreichen. Bitte bestätigen und "
                   "„Sätze aus Bambuddy laden“ noch einmal klicken.")


def _get_json(url, headers, timeout, opener):
    request = urllib.request.Request(url, headers=headers)
    with opener(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_bambuddy(url, api_key, printer_name, timeout=8.0, opener=urllib.request.urlopen):
    """Bambuddy's cost settings as plugin settings, and a note on what was taken.

    Reads the settings (default filament price, electricity price, currency) and the printers' wear cost
    per hour. The printer is the one named `printer_name`, or the only one with a wear cost.
    """
    base = (url or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise PriceError("Bitte die Bambuddy-Adresse mit http:// oder https:// angeben.")
    headers = {"Accept": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    try:
        settings = _get_json(base + "/api/v1/settings/", headers, timeout, opener)
        printers = _get_json(base + "/api/v1/printers/", headers, timeout, opener)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise PriceError("Bambuddy verweigert den Zugriff. Der API-Key braucht die Rechte "
                             "Einstellungen lesen und Drucker lesen.") from error
        raise PriceError(f"Bambuddy antwortet mit HTTP {error.code}.") from error
    except urllib.error.URLError as error:
        if isinstance(error.reason, PermissionError):
            raise PriceError(_NETWORK_PROMPT) from error
        raise PriceError(f"Bambuddy ist nicht erreichbar: {error.reason}") from error
    except PermissionError as error:
        raise PriceError(_NETWORK_PROMPT) from error
    except (TimeoutError, OSError, ValueError) as error:
        raise PriceError(f"Bambuddy ist nicht erreichbar: {error}") from error

    updates = {}
    taken = []
    filament = settings.get("default_filament_cost")
    if isinstance(filament, (int, float)) and filament > 0:
        updates["default_filament_cost_per_kg"] = float(filament)
        taken.append("Filamentpreis")
    energy = settings.get("energy_cost_per_kwh")
    if isinstance(energy, (int, float)) and energy >= 0:
        updates["energy_price_per_kwh"] = float(energy)
        taken.append("Strompreis")
    currency = str(settings.get("currency") or "").upper()
    if currency:
        updates["currency"] = _CURRENCY_SYMBOLS.get(currency, currency)
        taken.append("Währung")

    printers = printers if isinstance(printers, list) else []
    wanted = (printer_name or "").strip().lower()
    priced = [p for p in printers if isinstance(p.get("wear_cost_per_hour"), (int, float)) and p["wear_cost_per_hour"] > 0]
    match = next((p for p in printers if wanted and str(p.get("name", "")).strip().lower() == wanted), None)
    if match is None and not wanted and len(priced) == 1:
        match = priced[0]
    if match is not None and match in priced:
        updates["machine_cost_per_hour"] = float(match["wear_cost_per_hour"])
        # Bambuddy's wear cost is the machine rate: Orca's Time cost would otherwise override it.
        updates["use_orca_time_cost"] = False
        taken.append(f"Verschleiß von „{match.get('name')}“")
    elif wanted and match is None:
        names = ", ".join(str(p.get("name")) for p in printers) or "keine"
        taken.append(f"Drucker „{printer_name}“ nicht gefunden (vorhanden: {names})")
    elif priced:
        taken.append("Verschleiß nicht übernommen: mehrere Drucker, bitte einen Druckernamen angeben")

    if not updates:
        raise PriceError("Bambuddy hat keine Kostensätze geliefert.")
    return updates, "Aus Bambuddy übernommen: " + ", ".join(taken) + "."


# ---------------------------------------------------------------------------------------------------
# Panel
# ---------------------------------------------------------------------------------------------------

PAGE = r"""
<style>
  body { margin: 0; padding: 12px; font-size: 13px; }
  h3 { margin: 0 0 2px; font-size: 15px; }
  h4 { margin: 14px 0 6px; font-size: 13px; }
  .note { margin: 0 0 10px; color: var(--orca-muted); font-size: 12px; }
  .actions { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
  .quiet { background: transparent; color: var(--orca-fg); border-color: var(--orca-border); }
  .hero { border: 1px solid var(--orca-border); border-radius: 6px; padding: 10px; margin-bottom: 8px; }
  .hero .label { color: var(--orca-muted); font-size: 12px; }
  .hero .price { font-size: 24px; font-weight: 600; margin: 2px 0; }
  .hero .sub { color: var(--orca-muted); font-size: 12px; }
  table { width: 100%; border-collapse: collapse; }
  td, th { padding: 2px 0; vertical-align: top; }
  th { text-align: left; font-weight: 600; color: var(--orca-muted); font-size: 12px; }
  .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; padding-left: 8px; }
  tr.total td { border-top: 1px solid var(--orca-border); font-weight: 600; }
  tr.sub td { color: var(--orca-muted); font-size: 12px; }
  .warn { color: #d08a00; font-size: 12px; margin: 4px 0; }
  .err { color: #d9534f; margin: 6px 0; }
  details { margin-top: 12px; border-top: 1px solid var(--orca-border); padding-top: 8px; }
  summary { cursor: pointer; font-weight: 600; }
  label { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin: 4px 0; }
  label span { flex: 1; }
  label input[type=number], label input[type=text], label input[type=password] { width: 110px; }
  label input[type=checkbox] { width: auto; }
  .group { color: var(--orca-muted); font-size: 12px; margin: 10px 0 2px; }
  #status { margin-top: 10px; color: var(--orca-muted); font-size: 12px; }
</style>

<h3>Preiskalkulation</h3>
<p class="note">Selbstkosten und Verkaufspreis der Produkte auf der aktuellen Platte.</p>

<div class="actions">
  <button type="button" id="calc">Berechnen</button>
  <button type="button" id="close" class="quiet">Schließen</button>
</div>

<div id="error" class="err" hidden></div>
<div id="result" hidden>
  <div class="hero">
    <div class="label">Empfohlener Verkaufspreis der Platte</div>
    <div class="price" id="plate_price"></div>
    <div class="sub" id="plate_sub"></div>
  </div>

  <h4>Preis je Produkt</h4>
  <table>
    <thead><tr><th>Produkt</th><th class="num">Stk.</th><th class="num">Kosten</th><th class="num">Preis</th></tr></thead>
    <tbody id="products"></tbody>
  </table>

  <h4>Aufschlüsselung (ganze Platte)</h4>
  <table><tbody id="breakdown"></tbody></table>
  <div id="notes"></div>
</div>

<details id="settings">
  <summary>Einstellungen</summary>
  <form id="form">
    <div class="group">Material</div>
    <label><span>Orca-Filamentpreis nutzen</span><input type="checkbox" name="prefer_orca_filament_cost"></label>
    <label><span>Standard-Filamentpreis (pro kg)</span><input type="number" step="0.01" name="default_filament_cost_per_kg"></label>
    <div class="group">Maschine &amp; Strom</div>
    <label><span>Strompreis (pro kWh)</span><input type="number" step="0.001" name="energy_price_per_kwh"></label>
    <label><span>Ø Leistungsaufnahme (W)</span><input type="number" step="1" name="printer_power_w"></label>
    <label><span>Orca „Time cost“ als Maschinensatz nutzen</span><input type="checkbox" name="use_orca_time_cost"></label>
    <label><span>Maschinensatz / Verschleiß (pro h)</span><input type="number" step="0.01" name="machine_cost_per_hour"></label>
    <label><span>Fehldruckquote (%)</span><input type="number" step="0.5" name="failure_rate_percent"></label>
    <div class="group">Arbeit &amp; Extras</div>
    <label><span>Stundenlohn</span><input type="number" step="0.5" name="labor_rate_per_hour"></label>
    <label><span>Arbeitszeit je Platte (min)</span><input type="number" step="1" name="labor_minutes_per_plate"></label>
    <label><span>Extras je Stück (Verpackung …)</span><input type="number" step="0.01" name="extra_cost_per_piece"></label>
    <div class="group">Preis</div>
    <label><span>Gewinnmarge (% vom Nettopreis)</span><input type="number" step="1" name="profit_margin_percent"></label>
    <label><span>Gebühren (% vom Nettopreis)</span><input type="number" step="0.1" name="fees_percent"></label>
    <label><span>MwSt. (%), 0 bei Kleinunternehmer</span><input type="number" step="1" name="vat_percent"></label>
    <label><span>Aufrunden auf</span><input type="number" step="0.01" name="round_up_to"></label>
    <label><span>Währung</span><input type="text" name="currency"></label>
    <label><span>Nach jedem Slice neu berechnen</span><input type="checkbox" name="auto_update"></label>
    <div class="group">Bambuddy</div>
    <label><span>Adresse</span><input type="text" name="bambuddy_url" placeholder="http://bambuddy:8000"></label>
    <label><span>API-Key <small id="key_state"></small></span><input type="password" name="bambuddy_api_key" autocomplete="off"></label>
    <label><span>Druckername in Bambuddy</span><input type="text" name="bambuddy_printer"></label>
    <div class="actions" style="margin-top:8px">
      <button type="submit">Speichern</button>
      <button type="button" id="bambuddy" class="quiet">Sätze aus Bambuddy laden</button>
    </div>
  </form>
</details>

<p id="status">Warte auf das Plugin …</p>

<script>
(function () {
  var currency = "€";
  var locale = (navigator.language || "de-DE");
  function money(v) {
    return new Intl.NumberFormat(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(v) + " " + currency;
  }
  function num(v, digits) {
    return new Intl.NumberFormat(locale, { maximumFractionDigits: digits }).format(v);
  }
  function esc(value) {
    var span = document.createElement("span");
    span.textContent = String(value);
    return span.innerHTML;
  }
  function duration(s) {
    var h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
    return h > 0 ? h + " h " + m + " min" : m + " min";
  }
  function row(label, value, cls) {
    return "<tr" + (cls ? " class=\"" + cls + "\"" : "") + "><td>" + label + "</td><td class=\"num\">" + value + "</td></tr>";
  }
  function setStatus(text) { document.getElementById("status").textContent = text; }
  function showError(text) {
    var e = document.getElementById("error");
    e.textContent = text;
    e.hidden = !text;
  }

  function renderResult(r) {
    currency = r.currency;
    showError("");
    var b = r.breakdown, p = r.plate;
    document.getElementById("plate_price").textContent = money(r.plate_price);
    document.getElementById("plate_sub").textContent =
      r.pieces + " Stück · " + duration(r.time_s) + " · " + num(r.filament_g, 1) + " g · Selbstkosten " + money(p.cost);

    document.getElementById("products").innerHTML = r.products.map(function (x) {
      return "<tr><td>" + esc(x.name) + "<br><small>" + num(x.g_per_piece, 1) + " g/Stk.</small></td>" +
             "<td class=\"num\">" + x.count + "</td>" +
             "<td class=\"num\">" + money(x.unit.cost) + "</td>" +
             "<td class=\"num\"><b>" + money(x.unit_price) + "</b></td></tr>";
    }).join("");

    var html = "";
    html += row("Material", money(b.material));
    r.filaments.forEach(function (f) {
      html += row("&nbsp;&nbsp;Slot " + f.slot + ": " + num(f.g, 1) + " g × " + money(f.price_per_kg) + "/kg (" + esc(f.source) + ")", money(f.cost), "sub");
    });
    html += row("Strom (" + num(b.energy_kwh, 2) + " kWh)", money(b.energy));
    html += row("Maschine (" + money(b.machine_rate) + "/h, " + esc(b.machine_source) + ")", money(b.machine));
    html += row("Fehldruck-Puffer (" + num(r.rates.failure_rate_percent, 1) + " %)", money(b.failures));
    html += row("Arbeit", money(b.labor));
    if (b.extras > 0) html += row("Extras", money(b.extras));
    html += row("Selbstkosten", money(p.cost), "total");
    html += row("Gewinn (" + num(r.rates.margin_percent, 1) + " %)", money(p.profit));
    if (p.fees > 0) html += row("Gebühren (" + num(r.rates.fees_percent, 1) + " %)", money(p.fees));
    html += row("Nettopreis", money(p.net), "total");
    if (p.vat > 0) html += row("MwSt. (" + num(r.rates.vat_percent, 1) + " %)", money(p.vat));
    html += row("Bruttopreis", money(p.gross), "total");
    html += row("Summe der gerundeten Stückpreise", money(r.plate_price), "sub");
    document.getElementById("breakdown").innerHTML = html;
    document.getElementById("notes").innerHTML = r.notes.map(function (n) { return "<div class=\"warn\">" + esc(n) + "</div>"; }).join("");
    document.getElementById("result").hidden = false;
    setStatus("Berechnet um " + new Date().toLocaleTimeString());
  }

  function fillForm(cfg) {
    currency = cfg.currency;
    var form = document.getElementById("form");
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el.name || !(el.name in cfg)) return;
      if (el.type === "checkbox") el.checked = !!cfg[el.name];
      else el.value = cfg[el.name];
    });
    form.elements.bambuddy_api_key.value = "";
    form.elements.bambuddy_api_key.placeholder = cfg.has_bambuddy_api_key ? "gespeichert" : "";
    document.getElementById("key_state").textContent = cfg.has_bambuddy_api_key ? "(gespeichert)" : "";
  }

  function readForm() {
    var out = {};
    Array.prototype.forEach.call(document.getElementById("form").elements, function (el) {
      if (!el.name) return;
      out[el.name] = el.type === "checkbox" ? el.checked : el.value;
    });
    return out;
  }

  orca.onMessage(function (m) {
    if (!m) return;
    if (m.command === "result") renderResult(m.result);
    else if (m.command === "config") fillForm(m.config);
    else if (m.command === "error") { showError(m.message); setStatus(""); }
    else if (m.command === "status") setStatus(m.message);
  });

  document.getElementById("calc").addEventListener("click", function () {
    setStatus("Berechne …");
    orca.postMessage({ command: "calculate" });
  });
  document.getElementById("close").addEventListener("click", function () { orca.close(); });
  document.getElementById("form").addEventListener("submit", function (e) {
    e.preventDefault();
    setStatus("Speichere …");
    orca.postMessage({ command: "save_config", config: readForm() });
  });
  document.getElementById("bambuddy").addEventListener("click", function () {
    setStatus("Frage Bambuddy …");
    orca.postMessage({ command: "load_bambuddy", config: readForm() });
  });

  orca.postMessage({ command: "ready" });
})();
</script>
"""


def _tool_error_text(error):
    details = getattr(error, "details", None)
    code = details.get("code") if isinstance(details, dict) else None
    if code == "tools_not_allowed":
        return ("Das Plugin darf die OrcaSlicer-Tools noch nicht nutzen. Bitte die Abfrage bestätigen "
                "(oder im Plugins-Dialog die Tools-Berechtigung erteilen) und erneut berechnen.")
    return str(error)


class PriceCalculator(orca.script.ScriptPluginCapabilityBase):
    panel = None
    _loop = None
    _queue = None

    def get_name(self):
        return TITLE

    def get_default_config(self):
        return dict(DEFAULTS)

    # --- settings ---------------------------------------------------------------------------------

    def _config(self):
        try:
            return normalize_config(json.loads(self.get_config()))
        except (TypeError, ValueError):
            return normalize_config({})

    def _save(self, cfg):
        if not self.save_config(json.dumps(cfg)):
            raise PriceError("Die Einstellungen konnten nicht gespeichert werden.")

    # --- UI-thread side: only hand requests to the worker ----------------------------------------

    def _request(self, message):
        loop, queue = self._loop, self._queue
        if loop is None or queue is None:
            return
        try:
            loop.call_soon_threadsafe(queue.put_nowait, message)
        except RuntimeError:
            pass  # the loop closed in between: the panel is gone

    def on_message(self, message):
        if isinstance(message, dict):
            self._request(message)

    def on_close(self):
        self._request({"command": "closed"})

    def on_lifecycle_event(self, event, ctx):
        if event == orca.LifecycleEvent.SlicingJobComplete and ctx.code == orca.LifecycleEvtCode.Ok:
            self._request({"command": "calculate", "auto": True})

    # --- Script worker side -----------------------------------------------------------------------

    async def execute(self):
        if self.panel is not None and self.panel.is_open():
            self.panel.show()
            self._request({"command": "calculate"})
            return orca.ExecutionResult.success(TITLE + " ist bereits geöffnet.")

        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self.panel = orca.host.ui.create_dock_panel(
            html=PAGE, title=TITLE, width=360, height=640,
            on_message=self.on_message, on_close=self.on_close, dock="right")
        try:
            while True:
                message = await self._queue.get()
                command = message.get("command")
                if command == "closed":
                    break
                await self._handle(command, message)
        finally:
            panel = self.panel
            self._loop = None
            self._queue = None
            self.panel = None
            if panel is not None and panel.is_open():
                panel.close()
        return orca.ExecutionResult.success(TITLE + " geschlossen.")

    async def _handle(self, command, message):
        try:
            if command == "ready":
                self._post({"command": "config", "config": public_config(self._config())})
                await self._calculate(retries=0, quiet=True)
            elif command == "calculate":
                auto = bool(message.get("auto"))
                if auto and not self._config()["auto_update"]:
                    return
                # After a slice the Preview may still be loading the toolpaths: give it a moment.
                await self._calculate(retries=4 if auto else 0, quiet=False)
            elif command == "save_config":
                cfg = merge_page_config(self._config(), message.get("config") or {})
                self._save(cfg)
                self._post({"command": "config", "config": public_config(cfg)})
                await self._calculate(retries=0, quiet=True)
            elif command == "load_bambuddy":
                cfg = merge_page_config(self._config(), message.get("config") or {})
                # On the worker itself: a thread of its own would need the threading permission, and the
                # wait (a few seconds at most) only holds up this panel's queue, not OrcaSlicer.
                updates, note = fetch_bambuddy(cfg["bambuddy_url"], cfg["bambuddy_api_key"], cfg["bambuddy_printer"])
                cfg = normalize_config({**cfg, **updates})
                self._save(cfg)
                self._post({"command": "config", "config": public_config(cfg)})
                await self._calculate(retries=0, quiet=True)
                self._post({"command": "status", "message": note})
        except PriceError as error:
            self._post({"command": "error", "message": str(error)})
        except PermissionError as error:
            self._post({"command": "error", "message": "Zugriff verweigert. Bitte die Berechtigungsabfrage "
                                                       "bestätigen und erneut versuchen. (" + str(error) + ")"})
        except Exception as error:  # noqa: BLE001 -- one bad request must not end the panel's loop
            self._post({"command": "error", "message": f"Unerwarteter Fehler: {type(error).__name__}: {error}"})

    def _post(self, payload):
        panel = self.panel
        if panel is not None and panel.is_open():
            panel.post(payload)

    async def _calculate(self, retries, quiet):
        """Calculate and show the price. `quiet` leaves a missing slice unreported (the panel just opened)."""
        for attempt in range(retries + 1):
            try:
                stats, slot_prices, time_cost = self._gather()
                break
            except orca.host.tools.ToolError as error:
                if attempt < retries:
                    await asyncio.sleep(1.0)
                    continue
                if quiet:
                    self._post({"command": "status", "message": "Platte slicen, dann wird der Preis berechnet."})
                else:
                    self._post({"command": "error", "message": _tool_error_text(error)})
                return
        self._post({"command": "result", "result": calculate(stats, slot_prices, time_cost, self._config())})

    def _gather(self):
        """The current plate's slice statistics, each used slot's filament price and the printer's time cost."""
        tools = orca.host.tools
        stats = tools.call("plate_slice_stats", {"include": ["objects"]})
        slot_prices = {}
        for filament in stats.get("summary", {}).get("filaments") or []:
            slot = int(filament.get("slot") or 0)
            if slot <= 0 or float(filament.get("g") or 0) <= 0:
                continue
            try:
                reply = tools.call("settings_get", {"type": "filament", "filament_slot": slot,
                                                    "keys": ["filament_cost"], "include_meta": False})
                slot_prices[slot] = first_number(setting_value(reply, "filament_cost"))
            except tools.ToolError:
                slot_prices[slot] = None
        try:
            reply = tools.call("settings_get", {"type": "printer", "keys": ["time_cost"], "include_meta": False})
            time_cost = first_number(setting_value(reply, "time_cost"))
        except tools.ToolError:
            time_cost = None
        return stats, slot_prices, time_cost


@orca.plugin
class PriceCalculatorPlugin(orca.base):
    def register_capabilities(self):
        orca.request_permissions(tools=True)
        orca.register_capability(PriceCalculator)
