"""The model id a seat's turn sends is the one Hermes would send to that provider (#3636).

Hermes's agent repairs the configured id for the provider it runs on (``AIAgent`` calls
``normalize_model_for_provider`` when it starts). A turn's Hermes runs against the local bridge,
so it cannot; the host has to, because the proxy forces the id it is given.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import textwrap
import unittest

import test_seat_models as tsm
from diaktoros import inference_proxy, seat_model

# A miniature of the pinned Hermes's hermes_cli/model_normalize.py: the cases used below.
NORMALIZE = """
    _AGGREGATOR_PROVIDERS = frozenset({"openrouter", "nous"})
    def normalize_model_for_provider(model, provider):
        if provider in _AGGREGATOR_PROVIDERS:
            return model if "/" in model else "guessed-vendor/" + model
        if provider == "deepseek":
            bare = model.split("/", 1)[1] if model.startswith("deepseek/") else model
            return {"deepseek-chat": "deepseek-flash"}.get(bare, bare)
        return model.split("/", 1)[-1] if provider == "opencode-zen" else model
"""


class WireModel(tsm.Base):
    def setUp(self):
        super().setUp()
        self.module = pathlib.Path(self.settings["source"]) / "hermes_cli" / "model_normalize.py"
        self.module.write_text(textwrap.dedent(NORMALIZE))

    def sent(self, seat="adjudicator"):
        """The seat, and the model in the body its proxy would forward."""
        found = seat_model.resolve_seat(self.loop, seat, self.settings)
        body = inference_proxy.bounded_request(b'{"messages": [], "model": "x"}', found.proxy_model,
                                               inference_proxy.contract_for(found.api_mode))
        return found, json.loads(body)["model"]

    def deepseek(self, model):
        tsm.write_profile(self.home, "adj", {"default": model, "provider": "deepseek",
                                             "base_url": "https://api.deepseek.test/v1"},
                          {"DEEPSEEK_API_KEY": tsm.KEYS["adj"]})

    def test_a_retired_alias_is_sent_as_its_replacement(self):
        self.deepseek("deepseek-chat")
        found, model = self.sent()
        self.assertEqual(model, "deepseek-flash")
        self.assertEqual(found.model, "deepseek-chat")      # the operator's own name is recorded

    def test_a_vendor_prefix_copied_from_an_aggregator_is_dropped(self):
        self.deepseek("deepseek/deepseek-v4-pro")
        self.assertEqual(self.sent()[1], "deepseek-v4-pro")

    def test_only_an_id_that_needs_it_is_repaired_and_never_an_aggregators(self):
        tsm.write_profile(self.home, "rev", {"default": "deepseek-chat", "provider": "openrouter"},
                          {"OPENROUTER_API_KEY": tsm.KEYS["rev"]})
        sent = [self.sent("reviewer")[1]]                           # Hermes's agent leaves it
        for model in ("deepseek-chat", "deepseek-v4-pro"):
            self.deepseek(model)
            sent.append(self.sent()[1])
        self.assertEqual(sent, ["deepseek-chat", "deepseek-flash", "deepseek-v4-pro"])

    def test_a_repaired_id_picks_its_wire_on_opencode(self):
        """OpenCode serves each model on its own wire, which Hermes reads off the repaired id."""
        path = pathlib.Path(self.settings["source"]) / "hermes_cli" / "runtime_provider.py"
        path.write_text(path.read_text() + textwrap.dedent("""
            def resolve_runtime_provider(target_model=None, **_):
                model = target_model or _get_model_config()["default"]
                return {"provider": "opencode-zen", "base_url": "https://zen.test/v1", "api_key": "k-0000",
                        "api_mode": "codex_responses" if model.startswith("gpt-") else "chat_completions"}
        """))
        tsm.write_profile(self.home, "adj", {"default": "openai/gpt-x", "provider": "opencode-zen"})
        found, model = self.sent()
        self.assertEqual((model, found.api_mode), ("gpt-x", "codex_responses"))

    def test_doctor_reads_the_repaired_id_too(self):
        """It named no missing ``anthropic`` package for a seat whose turn needs it."""
        for model in ("claude-x", "anthropic/claude-x", "opencode-zen/claude-x"):
            self.assertEqual(seat_model.extras_for("opencode-zen", model=model), (["anthropic"], []))
        self.assertEqual(seat_model.extras_for("deepseek", model="anthropic/claude-x"), ([], []))

    def test_a_hermes_without_the_repair_sends_what_is_configured(self):
        self.deepseek("deepseek-chat")
        self.assertEqual(self.sent()[1], "deepseek-flash")          # this one has it
        self.module.write_text("_AGGREGATOR_PROVIDERS = ()\ndef normalize_model_for_provider(model, provider): raise KeyError")
        self.assertEqual(self.sent()[1], "deepseek-chat")
        self.module.unlink()
        self.assertEqual(self.sent()[1], "deepseek-chat")


if __name__ == "__main__":
    unittest.main()
