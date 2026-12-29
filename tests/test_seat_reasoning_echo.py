"""The sandbox's Hermes knows when a seat's endpoint wants reasoning on every tool call (#3637).

Kimi answers 400 to an assistant tool call sent back with no ``reasoning_content``, also when the
model gave none, so Hermes fills one in there. It knows such an endpoint by provider or host; a
turn's Hermes sees only the local bridge. ``model.reasoning_echo`` is Hermes's own setting for that.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import textwrap
import unittest

import test_seat_models as tsm
from diaktoros import native_turn, seat_model, trusted_turn

ECHO = """
    def needs_reasoning_echo(provider, model, base_url):
        return provider == "kimi-coding" or "//api.moonshot.test/" in base_url
"""
RUNTIME = """
_resolve = resolve_runtime_provider
def resolve_runtime_provider(**kw):
    if resolve_requested_provider() == "kimi-coding":
        return {"provider": "kimi-coding", "api_mode": "chat_completions",
                "base_url": "https://kimi.test/v1", "api_key": "k-0000-1111"}
    return _resolve(**kw)
"""


class ReasoningEcho(tsm.Base):
    def setUp(self):
        super().setUp()
        source = pathlib.Path(self.settings["source"])
        self.module = source / "agent" / "message_sanitization.py"
        self.module.parent.mkdir(exist_ok=True)
        self.module.write_text(textwrap.dedent(ECHO))
        path = source / "hermes_cli" / "runtime_provider.py"
        path.write_text(path.read_text() + RUNTIME)

    def told(self, model, **extra):
        """Whether the sandbox's config, as the turn writes it for this profile, says to echo."""
        tsm.write_profile(self.home, "fix", {"default": "m", **model}, extra=extra)
        seat = seat_model.resolve_seat(self.loop, "fixer", self.settings)
        text, _, provider = trusted_turn.sandbox_config(seat.model, seat.api_mode,
                                                        seat.client_identity, seat.reasoning_effort)
        self.assertEqual(provider, "custom")
        return "\n  reasoning_echo: true\n" in text.split("plugins:")[0]

    def named(self, url):
        return {"custom_providers": [{"name": "Acme", "base_url": url, "api_key": "k-0000-1111"}]}

    def test_an_endpoint_hermes_knows_by_provider_or_host_and_no_other(self):
        self.assertTrue(self.told({"provider": "kimi-coding"}))
        self.assertTrue(self.told({"provider": "custom:acme"},
                                  **self.named("https://api.moonshot.test/v1")))
        self.assertFalse(self.told({"provider": "custom:acme"}, **self.named("https://gw.test/v1")))

    def test_the_profiles_own_setting_reaches_the_sandbox(self):
        for there in (True, False):
            if not there:
                self.module.unlink()                # a Hermes without the rule: the setting still counts
            self.assertTrue(self.told({"provider": "custom:acme", "reasoning_echo": True},
                                      **self.named("https://gw.test/v1")))

    def test_the_native_home_keeps_it(self):
        home = self.root / "native-home"
        native_turn.write_home(home, "m", "chat_completions", "reasoning_echo", "")
        self.assertIn("\n  reasoning_echo: true\n", (home / "config.yaml").read_text())


if __name__ == "__main__":
    unittest.main()
