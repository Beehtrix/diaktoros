"""What a profile sets for its provider reaches the provider on a seat's turn (#3635).

Hermes puts OpenRouter's ``provider_routing`` (``data_collection: deny``) and a custom provider's
``extra_body`` into every request, sends the operator's own headers, and compresses for the context
length the profile states. A turn's Hermes sees only the local bridge, so the host has to do it:
left out, a private repository's source goes to providers the operator excluded, and nothing says so.

Hermes's functions are miniatures here; ``test_seat_models.HermesAgreement`` asks the real ones.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import dataclasses
import http.client
import json
import pathlib
import socket
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import test_seat_models as tsm
from diaktoros import inference_proxy, seat_model, trusted_turn

URL, SERVICE = "https://acme.test/v1", "service-value-0000"
HERMES = {
    "agent/__init__.py": "",
    "agent/chat_completion_helpers.py": """
        from hermes_cli.config import load_config
        def _provider_preferences_for_agent(agent):
            told = {"only": agent.providers_allowed, "ignore": agent.providers_ignored,
                    "order": agent.providers_order, "sort": agent.provider_sort,
                    "require_parameters": agent.provider_require_parameters,
                    "data_collection": agent.provider_data_collection}
            told.update((load_config()["provider_routing"].get("models") or {}).get(agent.model) or {})
            return {k: v for k, v in told.items() if v}
    """,
    "agent/agent_init.py": """
        def _custom_provider_extra_body_for_agent(*, provider, model, base_url, custom_providers):
            return next((e["extra_body"] for e in custom_providers
                         if e["base_url"] == base_url and e.get("extra_body")), None)
        def _host_default_headers_factory(base_url):
            if "openrouter" in base_url:
                return lambda key, base: {"HTTP-Referer": "https://hermes-agent.nousresearch.com",
                                          "X-Title": "Hermes Agent",
                                          "X-OpenRouter-Cache": "true",
                                          "X-OpenRouter-Cache-TTL": "600"}
            return None
    """,
    "agent/custom_entry_pool.py": """
        def custom_header_name(provider, requested, base_url, key):
            return requested
    """,
    "agent/header_merge.py": """
        def merge_headers_ci(*layers):
            merged = {}
            for name, value in ((n, v) for layer in layers for n, v in (layer or {}).items()):
                merged = {k: v for k, v in merged.items() if k.lower() != name.lower()}
                merged[name] = str(value)
            return merged
    """,
    "agent/model_metadata.py": "MINIMUM_CONTEXT_LENGTH = 64_000\n",
}
CONFIG = """
def get_custom_provider_extra_headers(base_url, entries, provider_name=None):
    return next((e.get("extra_headers") or {} for e in entries if e["base_url"] == base_url), {})
def get_custom_provider_context_length(model, base_url, entries):
    return next((e.get("context_length") for e in entries if e["base_url"] == base_url), None)
"""


class Staged(Exception):
    """The turn has written its Hermes home."""


class Endpoint:
    """The provider: keeps the one request that reached it."""
    last_headers = {}

    def post(self, body, headers):
        wire = http.client.HTTPConnection("provider")           # what the real one would refuse
        wire.putrequest("POST", "/")
        for name, value in headers.items():
            wire.putheader(name, value)
        self.body, self.headers = json.loads(body), {k.lower(): v for k, v in headers.items()}
        assert len(self.headers) == len(headers), f"a header sent twice: {list(headers)}"
        return 200, "application/json", iter([b'{"choices": []}'])


class ProviderSettings(tsm.Base):
    def setUp(self):
        super().setUp()
        self.source = pathlib.Path(self.settings["source"])
        for name, text in HERMES.items():
            (self.source / name).parent.mkdir(exist_ok=True)
            (self.source / name).write_text(textwrap.dedent(text))
        config = self.source / "hermes_cli" / "config.py"
        config.write_text(config.read_text() + CONFIG)

    def openrouter(self, **extra):
        tsm.write_profile(self.home, "fix", {"default": "vendor/m", "provider": "openrouter"},
                          extra=extra, env={"OPENROUTER_API_KEY": tsm.KEYS["fix"]})
        return seat_model.resolve_seat(self.loop, "fixer", self.settings)

    def acme(self, model=None, **entry):
        tsm.write_profile(self.home, "fix", {"default": "m", "provider": "custom:acme", **(model or {})},
                          extra={"custom_providers": [{"name": "Acme", "base_url": URL,
                                                       "api_key": tsm.KEYS["fix"], **entry}]})
        return seat_model.resolve_seat(self.loop, "fixer", self.settings)

    def sent(self, seat, **asked):
        """The request the provider gets when the sandbox of ``seat``'s turn asks for ``asked``."""
        proxy = inference_proxy.InferenceCapability(
            pathlib.Path(tempfile.mkdtemp(dir=self.root)) / "proxy", seat.upstream, model=seat.proxy_model, quota=1,
            credential=seat.credential_provider(), api_mode=seat.api_mode)
        proxy.endpoint = Endpoint()
        with proxy:
            client = http.client.HTTPConnection("bridge")
            client.sock = socket.socket(socket.AF_UNIX)
            client.sock.connect(str(proxy.socket_path))
            client.request("POST", proxy.contract.local_path,
                           json.dumps({"model": "x", "messages": [], "max_tokens": 50, **asked}),
                           {"Content-Type": "application/json"})
            self.assertEqual(client.getresponse().status, 200)
            client.close()
        return proxy.endpoint

    def window(self, seat, platform="linux"):
        """The context length in the config the seat's turn writes for its Hermes, or None."""
        home = pathlib.Path(tempfile.mkdtemp(dir=self.root)) / "home"
        with mock.patch.multiple(trusted_turn, _check_turn=mock.DEFAULT, _stage_review=mock.DEFAULT,
                                 _private_work_root=lambda *_: self.root,
                                 _stage_source=lambda *_: (None, home, None),
                                 _stage_checkout=mock.Mock(side_effect=Staged)), \
                mock.patch.object(sys, "platform", platform), self.assertRaises(Staged):
            trusted_turn.run_turn(
                self.loop, None, source=None, venv=None, runtime=None, rust=None, prompt="p",
                upstream=seat.upstream, key=seat.key, model=seat.model, api_mode=seat.api_mode,
                credential=seat.credential_provider(), client_identity=seat.client_identity)
        block = (home / "config.yaml").read_text().split("plugins:")[0]
        found = [line.split(": ")[1] for line in block.splitlines() if "context_length" in line]
        return int(found[0]) if found else None

    def test_openrouter_is_told_which_providers_may_see_the_prompt(self):
        seat = self.openrouter(provider_routing={
            "data_collection": "deny", "ignore": ["one"], "order": [],
            "models": {"vendor/m": {"only": ["two"]}, "vendor/other": {"only": ["three"]}}})
        want = {"data_collection": "deny", "ignore": ["one"], "only": ["two"]}
        self.assertEqual(self.sent(seat).body.get("provider"), want)
        self.assertEqual(self.sent(seat, provider={"data_collection": "allow"}).body["provider"], want,
                         "the sandbox cannot say otherwise")
        renewed = dataclasses.replace(seat, refreshable=True)          # an OAuth seat's credential
        self.assertEqual(self.sent(renewed).body.get("provider"), want)

    def test_a_hermes_that_cannot_say_holds_the_seat(self):
        (self.source / "agent/chat_completion_helpers.py").write_text("")
        with self.assertRaisesRegex(seat_model.SeatModelError, "provider settings.*ImportError"):
            self.openrouter(provider_routing={"data_collection": "deny"})
        self.assertEqual(self.sent(self.openrouter()).body["model"], "vendor/m")   # nothing to ask it

    def test_no_legacy_model_stands_in_for_settings_that_cannot_be_read(self):
        """The same account may be behind both, and the legacy one knows no ``data_collection``."""
        self.settings.update(model="legacy/m", upstream="https://openrouter.ai/api/v1/chat/completions",
                             key_file=self.key_file("legacy.key", "LEGACY-KEY-5555"))
        (self.source / "agent/chat_completion_helpers.py").write_text("")
        with self.assertRaisesRegex(seat_model.SeatModelError, "provider settings.*ImportError"):
            self.openrouter(provider_routing={"data_collection": "deny"})
        self.assertEqual(self.openrouter().origin, "profile")

    def test_a_custom_providers_extra_body_is_sent(self):
        seat = self.acme(extra_body={"chat_template_kwargs": {"enable_thinking": False},
                                     "model": "other", "max_tokens": 10 ** 9, "n": 2})
        body = self.sent(seat).body
        self.assertEqual(body.get("chat_template_kwargs"), {"enable_thinking": False})
        self.assertEqual((body["model"], body["max_tokens"], body.get("n")), ("m", 50, None),
                         "the seat's model, the output cap and the one answer stay the proxy's")
        with self.assertRaisesRegex(seat_model.ProviderSettingsError, "provider settings"):   # no request can hold it
            self.acme(extra_body={"top_p": float("nan")})

    def test_the_operators_headers_are_sent_and_the_entrys_win(self):
        seat = self.acme({"default_headers": {"X-Org": "one", "X-Plain": "yes"}},
                         extra_headers={"x-org": "two", "X-Service-Token": SERVICE})
        self.assertNotIn(SERVICE, repr(seat) + seat.describe() + repr(seat.credential()))
        got = self.sent(seat).headers
        self.assertEqual((got.get("x-org"), got.get("x-plain"), got.get("x-service-token")),
                         ("two", "yes", SERVICE))
        self.assertEqual(seat_model._seat_headers(
            {"headers": {"User-Agent": "hermes"}, "own_headers": {"user-agent": "gw/1"}}, "p"),
            (("user-agent", "gw/1"),))                     # one the gateway's firewall lets through
        messages = dataclasses.replace(seat, api_mode="anthropic_messages", upstream="https://acme.test/v1/messages",
                                       headers=(("Anthropic-Version", "2024-01-01"),))
        self.assertEqual(self.sent(messages).headers["anthropic-version"], "2024-01-01")

    def test_a_header_the_proxy_owns_or_cannot_send_is_left_out(self):
        got = self.sent(self.acme(extra_headers={
            "Authorization": "Bearer other", "Host": "elsewhere", "X-Long": "v" * 5000, "X Bad": "1",
            "X-Two": "a\nb", "X-End\n": "1", "X-Sign": "\u2713", "X-Jwt": "j" * 1500})).headers
        self.assertEqual(got.pop("authorization"), "Bearer " + tsm.KEYS["fix"])
        self.assertEqual((set(got), got.get("x-jwt")), ({"content-type", "accept", "x-jwt"}, "j" * 1500))

    def test_the_stated_context_length_reaches_the_turns_hermes(self):
        for name, seat, want in (
                ("model block", self.acme({"context_length": 131072}, context_length=99000), 131072),
                ("provider entry", self.acme(context_length=99000), 99000),
                ("under Hermes's floor", self.acme({"context_length": 32000}), None),
                ("not stated", self.acme(), None)):
            with self.subTest(name):
                self.assertEqual(self.window(seat), want)
                self.assertEqual(self.window(seat, "darwin"), want)

    def test_a_profile_that_sets_none_sends_what_it_sent(self):
        got = self.sent(self.acme())
        self.assertEqual(got.body, {"model": "m", "messages": [], "max_tokens": 50})
        self.assertEqual(set(got.headers), {"content-type", "accept", "authorization"})

    def test_a_seat_never_asks_openrouter_to_replay_an_answer(self):
        seat = self.openrouter()
        got = self.sent(seat).headers
        self.assertEqual(got.get("http-referer"), "https://hermes-agent.nousresearch.com")
        self.assertNotIn("x-openrouter-cache", got)
        self.assertNotIn("x-openrouter-cache-ttl", got)
        names = {k.lower() for k, _ in seat.headers}
        self.assertNotIn("x-openrouter-cache", names)
        self.assertNotIn("x-openrouter-cache-ttl", names)
        own = self.sent(self.acme(extra_headers={"x-openrouter-cache": "true",
                                                 "X-OpenRouter-Cache-TTL": "600", "X-Keep": "1"})).headers
        self.assertEqual((own.get("x-openrouter-cache"), own.get("x-openrouter-cache-ttl"),
                          own.get("x-keep")), (None, None, "1"))


if __name__ == "__main__":
    unittest.main()
