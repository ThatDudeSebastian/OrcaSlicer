"""Tests of the Preiskalkulation plugin, without OrcaSlicer: a stub stands in for the `orca` module.

Run: python3 -m unittest plugins/print_price/test_print_price.py
"""
import asyncio
import importlib.util
import io
import json
import math
import pathlib
import sys
import types
import unittest
import urllib.error


def _install_orca_stub():
    orca = types.ModuleType("orca")

    class ToolError(Exception):
        def __init__(self, message, details=None):
            super().__init__(message)
            self.details = details

    class ExecutionResult:
        @staticmethod
        def success(message=""):
            return ("success", message)

    class Base:
        pass

    class ScriptBase:
        def __init__(self):
            self._stub_config = "{}"

        def get_config(self):
            return self._stub_config

        def save_config(self, text):
            self._stub_config = text
            return True

    orca.ExecutionResult = ExecutionResult
    orca.base = Base
    orca.plugin = lambda cls: cls
    orca.register_capability = lambda cls: None
    orca.request_permissions = lambda **kw: None
    orca.script = types.SimpleNamespace(ScriptPluginCapabilityBase=ScriptBase)
    orca.LifecycleEvent = types.SimpleNamespace(SlicingJobComplete="SlicingJobComplete", NewProject="NewProject")
    orca.LifecycleEvtCode = types.SimpleNamespace(Ok="Ok", Error="Error", Warn="Warn")
    orca.host = types.SimpleNamespace(tools=types.SimpleNamespace(ToolError=ToolError, call=None),
                                      ui=types.SimpleNamespace(create_dock_panel=None))
    sys.modules["orca"] = orca
    return orca


ORCA = _install_orca_stub()
_spec = importlib.util.spec_from_file_location("print_price", pathlib.Path(__file__).with_name("print_price.py"))
pp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pp)


def stats(time_s=3600, filaments=((1, 100.0),), objects=None):
    total = sum(g for _, g in filaments)
    return {"summary": {"time_s": time_s, "filament_g": total,
                        "filaments": [{"slot": s, "g": g} for s, g in filaments]},
            "objects": objects if objects is not None else []}


# Every rate set to a round number, so each expected value follows from these.
CONFIG = {"default_filament_cost_per_kg": 20.0, "energy_price_per_kwh": 0.30, "printer_power_w": 200.0,
          "use_orca_time_cost": True, "machine_cost_per_hour": 0.50, "failure_rate_percent": 0.0,
          "labor_rate_per_hour": 30.0, "labor_minutes_per_plate": 0.0, "extra_cost_per_piece": 0.0,
          "profit_margin_percent": 0.0, "fees_percent": 0.0, "vat_percent": 0.0, "round_up_to": 0.0}


class CalculationTest(unittest.TestCase):
    def test_costs_are_material_energy_and_machine_for_the_print_time(self):
        # 100 g at 20/kg = 2.00; 1 h at 200 W and 0.30/kWh = 0.06; 1 h at 0.50/h = 0.50.
        r = pp.calculate(stats(), {1: None}, None, CONFIG)
        self.assertAlmostEqual(r["breakdown"]["material"], 2.00)
        self.assertAlmostEqual(r["breakdown"]["energy"], 0.06)
        self.assertAlmostEqual(r["breakdown"]["machine"], 0.50)
        self.assertAlmostEqual(r["plate"]["cost"], 2.56)

    def test_slot_price_from_orca_wins_over_the_default(self):
        r = pp.calculate(stats(), {1: 30.0}, None, CONFIG)
        self.assertAlmostEqual(r["breakdown"]["material"], 3.00)
        self.assertEqual(r["filaments"][0]["source"], "Orca")
        self.assertEqual(r["notes"], [])

    def test_slot_without_orca_price_uses_the_default_and_says_so(self):
        r = pp.calculate(stats(filaments=((1, 100.0), (2, 50.0))), {1: 30.0, 2: 0.0}, None, CONFIG)
        self.assertAlmostEqual(r["breakdown"]["material"], 3.00 + 1.00)
        self.assertEqual(len(r["notes"]), 1)
        self.assertIn("Slot 2", r["notes"][0])

    def test_orca_time_cost_is_the_machine_rate_when_set(self):
        r = pp.calculate(stats(time_s=7200), {1: None}, 1.25, CONFIG)
        self.assertAlmostEqual(r["breakdown"]["machine"], 2.50)
        self.assertEqual(r["breakdown"]["machine_source"], "Orca (Time cost)")
        r = pp.calculate(stats(time_s=7200), {1: None}, 1.25, {**CONFIG, "use_orca_time_cost": False})
        self.assertAlmostEqual(r["breakdown"]["machine"], 1.00)

    def test_failure_rate_adds_the_expected_cost_of_reprints(self):
        # At 20 % failures a good piece takes 1 / 0.8 = 1.25 attempts.
        r = pp.calculate(stats(), {1: None}, None, {**CONFIG, "failure_rate_percent": 20.0})
        self.assertAlmostEqual(r["breakdown"]["failures"], 2.56 * 0.25)

    def test_margin_and_fees_are_shares_of_the_net_price(self):
        cfg = {**CONFIG, "profit_margin_percent": 30.0, "fees_percent": 10.0, "vat_percent": 19.0}
        r = pp.calculate(stats(), {1: None}, None, cfg)
        net = 2.56 / 0.6
        self.assertAlmostEqual(r["plate"]["net"], net)
        self.assertAlmostEqual(r["plate"]["profit"], 0.3 * net)
        self.assertAlmostEqual(r["plate"]["fees"], 0.1 * net)
        self.assertAlmostEqual(r["plate"]["net"] - r["plate"]["profit"] - r["plate"]["fees"], r["plate"]["cost"])
        self.assertAlmostEqual(r["plate"]["gross"], net * 1.19)

    def test_margin_and_fees_of_95_percent_or_more_are_refused(self):
        with self.assertRaises(pp.PriceError):
            pp.calculate(stats(), {1: None}, None, {**CONFIG, "profit_margin_percent": 80.0, "fees_percent": 15.0})

    def test_a_slice_without_time_or_filament_is_refused(self):
        with self.assertRaises(pp.PriceError):
            pp.calculate(stats(time_s=0), {1: None}, None, CONFIG)
        with self.assertRaises(pp.PriceError):
            pp.calculate(stats(filaments=((1, 0.0),)), {1: None}, None, CONFIG)

    def test_plate_costs_split_by_weight_and_labour_evenly(self):
        # Two copies of A at 30 g and one B at 40 g; labour 10 min at 30/h = 5.00 over three pieces.
        objects = [{"name": "A", "g": 30.0}, {"name": "A", "g": 30.0}, {"name": "B", "g": 40.0}]
        cfg = {**CONFIG, "labor_minutes_per_plate": 10.0, "extra_cost_per_piece": 0.40}
        r = pp.calculate(stats(objects=objects), {1: None}, None, cfg)
        production = 2.56
        products = {p["name"]: p for p in r["products"]}
        self.assertEqual(products["A"]["count"], 2)
        self.assertAlmostEqual(products["A"]["unit"]["cost"], production * 0.3 + 5.0 / 3 + 0.40)
        self.assertAlmostEqual(products["B"]["unit"]["cost"], production * 0.4 + 5.0 / 3 + 0.40)
        units = sum(p["unit"]["cost"] * p["count"] for p in r["products"])
        self.assertAlmostEqual(units, r["plate"]["cost"])

    def test_a_plate_without_objects_is_one_piece(self):
        r = pp.calculate(stats(), {1: None}, None, CONFIG)
        self.assertEqual(r["pieces"], 1)
        self.assertEqual(r["products"][0]["name"], "Platte")

    def test_selling_price_rounds_up_to_the_step(self):
        self.assertAlmostEqual(pp.round_up(12.31, 0.10), 12.40)
        self.assertAlmostEqual(pp.round_up(12.30, 0.10), 12.30)
        self.assertAlmostEqual(pp.round_up(12.01, 0.50), 12.50)
        self.assertAlmostEqual(pp.round_up(12.34, 0.0), 12.34)
        r = pp.calculate(stats(), {1: None}, None, {**CONFIG, "round_up_to": 1.0})
        self.assertAlmostEqual(r["plate_price"], 3.0)
        self.assertAlmostEqual(r["products"][0]["unit_price"], 3.0)


class ConfigTest(unittest.TestCase):
    def test_numbers_are_clamped_and_parsed_with_a_decimal_comma(self):
        cfg = pp.normalize_config({"failure_rate_percent": 80, "energy_price_per_kwh": "0,35", "printer_power_w": "x"})
        self.assertEqual(cfg["failure_rate_percent"], 50.0)
        self.assertAlmostEqual(cfg["energy_price_per_kwh"], 0.35)
        self.assertEqual(cfg["printer_power_w"], pp.DEFAULTS["printer_power_w"])

    def test_page_never_receives_the_api_key_and_an_empty_field_keeps_it(self):
        stored = pp.normalize_config({"bambuddy_api_key": "bb_secret"})
        public = pp.public_config(stored)
        self.assertNotIn("bambuddy_api_key", public)
        self.assertTrue(public["has_bambuddy_api_key"])
        self.assertEqual(pp.merge_page_config(stored, {"bambuddy_api_key": ""})["bambuddy_api_key"], "bb_secret")
        self.assertEqual(pp.merge_page_config(stored, {"bambuddy_api_key": "bb_new"})["bambuddy_api_key"], "bb_new")
        self.assertEqual(pp.merge_page_config(stored, {"clear_bambuddy_api_key": True})["bambuddy_api_key"], "")

    def test_setting_values_are_read_as_orca_writes_them(self):
        reply = {"items": [{"key": "filament_cost", "value": "24.99,30"}]}
        self.assertAlmostEqual(pp.first_number(pp.setting_value(reply, "filament_cost")), 24.99)
        self.assertIsNone(pp.setting_value(reply, "time_cost"))
        self.assertIsNone(pp.first_number(""))


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def opener_for(routes, seen=None):
    def opener(request, timeout):
        if seen is not None:
            seen.append(request)
        for suffix, body in routes.items():
            if request.full_url.endswith(suffix):
                if isinstance(body, Exception):
                    raise body
                return FakeResponse(json.dumps(body).encode())
        raise AssertionError("unexpected URL " + request.full_url)
    return opener


SETTINGS = {"default_filament_cost": 22.5, "energy_cost_per_kwh": 0.34, "currency": "EUR"}


class BambuddyTest(unittest.TestCase):
    def test_rates_are_taken_from_settings_and_the_named_printer(self):
        seen = []
        printers = [{"name": "X1C", "wear_cost_per_hour": 0.8}, {"name": "P1S", "wear_cost_per_hour": 0.4}]
        updates, note = pp.fetch_bambuddy("http://bb:8000/", "bb_key", "p1s",
                                          opener=opener_for({"/settings/": SETTINGS, "/printers/": printers}, seen))
        self.assertEqual(updates["default_filament_cost_per_kg"], 22.5)
        self.assertEqual(updates["energy_price_per_kwh"], 0.34)
        self.assertEqual(updates["currency"], "€")
        self.assertEqual(updates["machine_cost_per_hour"], 0.4)
        self.assertFalse(updates["use_orca_time_cost"])
        self.assertIn("P1S", note)
        self.assertEqual(seen[0].full_url, "http://bb:8000/api/v1/settings/")
        self.assertEqual(seen[0].get_header("X-api-key"), "bb_key")

    def test_the_only_priced_printer_is_used_without_a_name(self):
        printers = [{"name": "A1", "wear_cost_per_hour": None}, {"name": "P1S", "wear_cost_per_hour": 0.4}]
        updates, _ = pp.fetch_bambuddy("http://bb", "", "", opener=opener_for({"/settings/": SETTINGS, "/printers/": printers}))
        self.assertEqual(updates["machine_cost_per_hour"], 0.4)

    def test_several_priced_printers_without_a_name_leave_the_machine_rate(self):
        printers = [{"name": "X1C", "wear_cost_per_hour": 0.8}, {"name": "P1S", "wear_cost_per_hour": 0.4}]
        updates, note = pp.fetch_bambuddy("http://bb", "", "", opener=opener_for({"/settings/": SETTINGS, "/printers/": printers}))
        self.assertNotIn("machine_cost_per_hour", updates)
        self.assertIn("Druckernamen", note)

    def test_a_refused_key_says_which_rights_it_needs(self):
        denied = urllib.error.HTTPError("http://bb/api/v1/settings/", 401, "Unauthorized", {}, None)
        with self.assertRaisesRegex(pp.PriceError, "Rechte"):
            pp.fetch_bambuddy("http://bb", "bad", "", opener=opener_for({"/settings/": denied}))

    def test_a_refused_connection_asks_to_confirm_orcas_prompt(self):
        refused = urllib.error.URLError(PermissionError("network access denied"))
        with self.assertRaisesRegex(pp.PriceError, "Erlaubnis"):
            pp.fetch_bambuddy("http://bb", "", "", opener=opener_for({"/settings/": refused}))

    def test_an_address_without_scheme_is_refused(self):
        with self.assertRaises(pp.PriceError):
            pp.fetch_bambuddy("bb:8000", "", "", opener=opener_for({}))


class FakePanel:
    def __init__(self, capability, on_message, on_close):
        self.capability, self.on_message, self.on_close = capability, on_message, on_close
        self.posts, self.open = [], True

    def post(self, payload):
        self.posts.append(payload)

    def is_open(self):
        return self.open

    def show(self):
        pass

    def close(self):
        self.open = False


class WorkerTest(unittest.TestCase):
    """The panel's requests reach the worker through its queue, and the worker calls the tools."""

    def run_panel(self, script, tool_replies):
        cap = pp.PriceCalculator()
        cap.save_config(json.dumps(CONFIG))
        calls = []

        def call(name, args=None):
            calls.append((name, args))
            reply = tool_replies[name]
            if isinstance(reply, Exception):
                raise reply
            return reply(args) if callable(reply) else reply

        ORCA.host.tools.call = call
        holder = {}

        def create_dock_panel(html, title, width, height, on_message, on_close, dock):
            holder["panel"] = FakePanel(cap, on_message, on_close)
            return holder["panel"]

        ORCA.host.ui.create_dock_panel = create_dock_panel

        async def main():
            task = asyncio.ensure_future(cap.execute())
            await asyncio.sleep(0)
            await script(cap, holder["panel"])
            return await asyncio.wait_for(task, 5)

        result = asyncio.run(main())
        return result, holder["panel"], calls

    def test_a_slice_triggers_a_calculation_and_closing_ends_the_run(self):
        replies = {
            "plate_slice_stats": stats(objects=[{"name": "Haken", "g": 100.0}]),
            "settings_get": lambda a: {"items": [{"key": a["keys"][0], "value": "30" if a["type"] == "filament" else "0"}]},
        }

        async def script(cap, panel):
            panel.on_message({"command": "ready"})
            cap.on_lifecycle_event(ORCA.LifecycleEvent.SlicingJobComplete, types.SimpleNamespace(code=ORCA.LifecycleEvtCode.Ok))
            await asyncio.sleep(0.05)
            panel.on_close()

        result, panel, calls = self.run_panel(script, replies)
        self.assertEqual(result[0], "success")
        results = [p["result"] for p in panel.posts if p["command"] == "result"]
        self.assertEqual(len(results), 2)  # on opening, and after the slice
        self.assertAlmostEqual(results[-1]["breakdown"]["material"], 3.00)
        self.assertEqual(results[-1]["products"][0]["name"], "Haken")
        self.assertIn(("plate_slice_stats", {"include": ["objects"]}), calls)
        self.assertIsNone(panel.capability._loop)

    def test_a_missing_slice_is_reported_and_the_panel_keeps_working(self):
        replies = {"plate_slice_stats": ORCA.host.tools.ToolError("Plate 0 has no up-to-date slice")}

        async def script(cap, panel):
            panel.on_message({"command": "calculate"})
            await asyncio.sleep(0.05)
            panel.on_close()

        _, panel, _ = self.run_panel(script, replies)
        errors = [p["message"] for p in panel.posts if p["command"] == "error"]
        self.assertEqual(errors, ["Plate 0 has no up-to-date slice"])

    def test_saving_settings_keeps_them_and_recalculates(self):
        replies = {"plate_slice_stats": stats(), "settings_get": {"items": []}}

        async def script(cap, panel):
            panel.on_message({"command": "save_config", "config": {**CONFIG, "vat_percent": "7"}})
            await asyncio.sleep(0.05)
            panel.on_close()

        _, panel, _ = self.run_panel(script, replies)
        configs = [p["config"] for p in panel.posts if p["command"] == "config"]
        self.assertEqual(configs[-1]["vat_percent"], 7.0)
        results = [p["result"] for p in panel.posts if p["command"] == "result"]
        self.assertTrue(math.isclose(results[-1]["plate"]["gross"], results[-1]["plate"]["net"] * 1.07))


if __name__ == "__main__":
    unittest.main()
