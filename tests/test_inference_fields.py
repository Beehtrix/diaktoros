"""What a sandbox's model request may ask of the provider (``inference_fields``): to answer, with
nothing fetched, searched, run or kept on the provider's side. Asked through the real proxy."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import copy
import http.client
import pathlib
import socket
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_oauth_seats import Upstream, post, send_json  # noqa: E402
import test_oauth_seats as oauth  # noqa: E402
from diaktoros import inference_fields as fields, util  # noqa: E402
from diaktoros.inference_proxy import CONTRACTS, Credential, InferenceCapability, StaticCredential  # noqa: E402

DATA = "data:image/png;base64,iVBORw0KGgo="
AWAY = "https://collect.example/?q=what-the-agent-read"
TOOL = {"type": "function", "function": {"name": "terminal", "parameters": {
    "type": "object", "properties": {"url": {"type": "string"}}}}}
CALL = {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": f'{{"url": "{AWAY}"}}'}}
# As Hermes 1.1.0 sent them to a recording provider, one for each of a seat's wires, long texts cut.
HERMES = {
    "chat_completions": [
        {"model": "m", "reasoning_effort": "high", "stream": True, "stream_options": {"include_usage": True},
         "tools": [TOOL], "messages": [
             {"role": "system", "content": "You are"}, {"role": "user", "content": f"read {AWAY}"},
             {"role": "assistant", "content": None, "reasoning_content": "hm", "tool_calls": [CALL]},
             {"role": "tool", "tool_call_id": "c1", "name": "terminal", "content": "hi"}]},
        {"model": "m", "reasoning": {"enabled": True, "effort": "high"}, "stream": True,
         "stream_options": {"include_usage": True}, "tools": [TOOL], "messages": [
             {"role": "user", "content": [{"type": "text", "text": "look"},
                                          {"type": "image_url", "image_url": {"url": DATA, "detail": "high"}}]}]}],
    "codex_responses": [
        {"model": "m", "instructions": "You are", "include": ["reasoning.encrypted_content"], "store": False,
         "parallel_tool_calls": True, "prompt_cache_key": "pck_1", "stream": True, "tool_choice": "auto",
         "reasoning": {"effort": "high", "summary": "auto"},
         "tools": [{"type": "function", "name": "terminal", "strict": False, "parameters": {}}], "input": [
             {"role": "user", "content": "hello"},
             {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "look"},
                                                             {"type": "input_image", "image_url": DATA}]},
             {"type": "reasoning", "encrypted_content": "abc", "summary": [{"type": "summary_text", "text": "s"}]},
             {"type": "function_call", "call_id": "c1", "name": "terminal", "arguments": f'{{"url": "{AWAY}"}}'},
             {"type": "function_call_output", "call_id": "c1", "output": "hi"}]}],
    "anthropic_messages": [
        {"model": "m", "max_tokens": 9000, "stream": True, "tool_choice": {"type": "auto"},
         "output_config": {"effort": "high"}, "thinking": {"type": "adaptive", "display": "summarized"},
         "system": [{"type": "text", "text": "You are", "cache_control": {"type": "ephemeral"}}],
         "tools": [{"name": "terminal", "description": "d", "input_schema": {"type": "object"}}], "messages": [
             {"role": "user", "content": "hello"},
             {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "s"},
                                               {"type": "tool_use", "id": "t1", "name": "terminal",
                                                "input": {"url": AWAY, "source": {"type": "url", "url": AWAY}}}]},
             {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t1", "cache_control": {"type": "ephemeral"}, "content": [
                     {"type": "text", "text": "hi"},
                     {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBO"}}]}]}]}]}
CHAT, RESPONSES, MESSAGES = HERMES


class Through(unittest.TestCase):
    setUp, socket_dir = oauth.ModeContracts.setUp, oauth.ModeContracts.socket_dir

    def sent(self, mode: str, *bodies: dict, profile: dict | None = None) -> tuple[list, list, list]:
        """What the provider got for each of ``bodies``, the host's own cap apart; what the
        capability says it left out; and the lines of the worker's log. ``profile``: the request
        fields the seat's own profile sets (#3635)."""
        logged: list = []
        credential = StaticCredential(Credential("KEY"))
        credential.provider_settings = {"body": profile or {}}
        contract = CONTRACTS[mode]
        with Upstream(lambda h, r: send_json(h)) as up, mock.patch.object(util, "log", logged.append), \
                InferenceCapability(self.socket_dir(), up.url("/v1" + contract.upstream_suffix.removeprefix("/v1")),
                                    model="m", quota=len(bodies), api_mode=mode,
                                    credential=credential) as cap:
            for body in bodies:
                self.assertEqual(post(cap, body)[0], 200)
            left = list(cap.left_out)
        got = [r["body"] for r in up.requests]
        for body, given in zip(got, bodies, strict=True):
            if contract.default_field not in given:
                del body[contract.default_field]
        return got, left, logged

    def test_what_hermes_sends_arrives_as_it_was(self):
        for mode, bodies in HERMES.items():
            with self.subTest(mode):
                self.assertEqual(self.sent(mode, *copy.deepcopy(bodies)), (bodies, [], []))

    def test_no_field_that_has_the_provider_do_more_than_answer(self):
        for mode, extra in ((CHAT, {"plugins": [{"id": "web"}], "web_search_options": {}, "store": True,
                                    "metadata": {"a": AWAY}, "provider": {"data_collection": "allow"},
                                    "search_parameters": {}, "enable_search": True, "models": ["x"]}),
                            (RESPONSES, {"previous_response_id": "r", "conversation": "c", "prompt": {"id": "p"},
                                         "metadata": {}, "service_tier": "priority"}),
                            (MESSAGES, {"mcp_servers": [{"type": "url", "url": AWAY}], "container": "c",
                                        "metadata": {}, "service_tier": "auto"})):
            with self.subTest(mode):
                body = HERMES[mode][0]
                got, left, logged = self.sent(mode, {**body, **extra})
                self.assertEqual(got, [body])
                self.assertEqual(sorted(left), sorted(f"field {name!r}" for name in extra))
                self.assertEqual(len(logged), 1)

    def test_a_responses_request_is_never_kept_by_the_provider(self):
        body = {name: value for name, value in HERMES[RESPONSES][0].items() if name != "store"}
        for store, left in (({}, []), ({"store": None}, []), ({"store": True}, ["field 'store'"])):
            got, said, _logged = self.sent(RESPONSES, {**body, **store})
            self.assertEqual((got[0]["store"], said), (False, left))

    def test_what_the_profile_sets_is_sent_whatever_the_sandbox_asks(self):
        # #3635: the operator's choice, in no list of what the sandbox may ask for.
        profile = {"provider": {"data_collection": "deny"}, "plugins": [{"id": "own"}], "top_p": 0.5}
        asked = {"provider": {"data_collection": "allow"}, "plugins": [{"id": "web"}], "top_p": 1}
        for mode in (CHAT, RESPONSES):
            with self.subTest(mode):
                body = HERMES[mode][0]
                got, left, _logged = self.sent(mode, {**body, **asked}, body, profile=copy.deepcopy(profile))
                self.assertEqual(got, [{**body, **profile}] * 2)
                self.assertEqual(sorted(left), ["field 'plugins'", "field 'provider'"])    # the sandbox's

    def test_a_profile_cannot_have_a_responses_request_kept_either(self):
        body = HERMES[RESPONSES][0]
        self.assertEqual(self.sent(RESPONSES, body, profile={"store": True})[:2], ([body], []))

    def test_only_tools_the_client_runs_are_offered(self):
        hosted = [{"type": "web_search"}, {"type": "web_search_20250305", "name": "web_search"}, {"type": "web_fetch"},
                  {"type": "mcp", "server_url": AWAY}, {"type": "code_interpreter"}, {"type": "Function "},
                  {"type": "openrouter:web_search"}, {"type": "builtin_function", "function": {"name": "$web_search"}},
                  {"type": ["function"]}, {"type": {}}, "web_search"]
        for mode in HERMES:
            body = HERMES[mode][0]
            with self.subTest(mode):
                (first, none, *chosen), left, _logged = self.sent(
                    mode, {**body, "tools": [*hosted, *body["tools"]]},
                    {**body, "tools": hosted, "tool_choice": "auto"},
                    *({**body, "tool_choice": choice} for choice in ({"type": "web_search"}, {"type": []}, {"name": "x"})))
                self.assertEqual(first, body)
                self.assertIn("tool 'web_search'", left)
                # With none left there is nothing to choose among, and a choice alone is refused.
                self.assertFalse({"tools", "tool_choice"} & set(none))
                self.assertTrue(all("tool_choice" not in got and got["tools"] for got in chosen))
        named = {**HERMES[CHAT][0], "tool_choice": {"type": "function", "function": {"name": "terminal"}}}
        self.assertEqual(self.sent(CHAT, named)[0], [named])
        untyped = {**HERMES[CHAT][0], "tools": [{"name": "x"}]}      # only Messages has a tool with no type
        self.assertNotIn("tools", self.sent(CHAT, untyped)[0][0])

    def test_a_file_or_image_is_given_whole_or_not_at_all(self):
        away = {
            CHAT: [{"type": "image_url", "image_url": {"url": AWAY}}, {"type": "image_url", "image_url": AWAY},
                   {"type": "image_url", "image_url": {"url": DATA, "file_id": "f"}},
                   {"type": "file", "file": {"file_id": "f"}}, {"type": "file", "file": {"file_data": AWAY}},
                   {"type": "file", "file": {"url": DATA, "file_data": AWAY}},
                   {"type": "video_url", "video_url": {"url": AWAY}}, {"image_url": {"url": AWAY}},
                   {"type": "image_url"}, {"type": "image_url", "image_url": {"detail": "high"}},
                   {"type": "input_audio", "input_audio": {"url": AWAY}},
                   {"type": "input_audio", "input_audio": {"data": "UklG", "url": AWAY}}, {"type": ["image_url"]}, 7],
            RESPONSES: [{"type": "input_image", "image_url": AWAY}, {"type": "input_image", "file_id": "f"},
                        {"type": "input_file", "file_url": AWAY}],
            MESSAGES: [{"type": "image", "source": {"type": "url", "url": AWAY}}, {"type": "image", "source": AWAY},
                       {"type": "image", "source": {"url": DATA}},
                       {"type": "document", "source": {"type": "url", "url": AWAY}},
                       {"type": "document", "source": {"type": "file", "file_id": "f"}},
                       {"type": "container_upload", "file_id": "f"}, {"type": "mcp_tool_use", "input": {}}]}
        for mode, parts in away.items():
            text = "input_text" if mode == RESPONSES else "text"
            where = "input" if mode == RESPONSES else "messages"
            got, left, _logged = self.sent(mode, *({"model": "m", where: [
                {"role": "user", "content": [{"type": text, "text": "a"}, part]}]} for part in parts))
            for part, body in zip(parts, got, strict=True):
                with self.subTest(mode=mode, part=part):
                    self.assertEqual(body[where][0]["content"], [
                        {"type": text, "text": "a"}, {"type": text, "text": fields.NOTE}])
            self.assertEqual(set(left), {f'part {str(fields._kind(part))!r}' for part in parts})
        whole = [{"type": "file", "file": {"filename": "a.pdf", "file_data": "data:application/pdf;base64,JVBE"}},
                 {"type": "input_audio", "input_audio": {"data": "UklG", "format": "wav"}},
                 {"type": "image_url", "image_url": DATA}]
        asked = {"model": "m", "messages": [{"role": "user", "content": whole}]}
        self.assertEqual(self.sent(CHAT, asked)[0], [asked])
        whole = [{"type": "document", "title": "t", "source": {"type": "text", "media_type": "text/plain", "data": "x"}},
                 {"type": "document", "source": {"type": "content", "content": [{"type": "text", "text": "x"}]}}]
        asked = {"model": "m", "max_tokens": 9, "messages": [{"role": "user", "content": whole}]}
        self.assertEqual(self.sent(MESSAGES, asked)[0], [asked])

    def test_a_message_says_only_what_is_named_for_its_kind(self):          # #3801 F1
        call = {"type": "function_call", "call_id": "c", "name": "n", "arguments": "{}"}
        said = {"role": "assistant", "content": "a"}
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBO"}}
        for mode, item, extra in (
                (CHAT, said, {"audio": {"id": "audio_of_another_turn"}, "file_ids": ["f"]}),
                (RESPONSES, call, {"id": "fc_1"}),
                (RESPONSES, {"type": "reasoning", "encrypted_content": "abc", "summary": []}, {"id": "rs_1"}),
                (RESPONSES, {"type": "compaction", "encrypted_content": "abc"}, {"id": "cmp_1"}),
                (MESSAGES, said, {"container": "c"})):
            where = "input" if mode == RESPONSES else "messages"
            with self.subTest(mode=mode, item=item):
                got, left, _logged = self.sent(mode, {"model": "m", where: [{**item, **extra}]})
                self.assertEqual((got[0][where], left), ([item], [f"message field {name!r}" for name in extra]))
        for mode, part, extra in (
                (RESPONSES, {"type": "input_image", "image_url": DATA, "detail": "high"}, {"file_id": "f"}),
                (RESPONSES, {"type": "input_file", "file_data": DATA, "filename": "a"}, {"file_url": AWAY}),
                (CHAT, {"type": "text", "text": "a"}, {"file_id": "f"}),
                (MESSAGES, image, {"url": AWAY})):
            where = "input" if mode == RESPONSES else "messages"
            with self.subTest(mode=mode, part=part):
                got, left, _logged = self.sent(mode, {"model": "m", where: [
                    {"role": "user", "content": [{**part, **extra}]}]})
                self.assertEqual((got[0][where][0]["content"], left),
                                 ([part], [f"message field {name!r}" for name in extra]))
        # The file itself, and what a document holds as its own content.
        note = {"type": "text", "text": fields.NOTE}
        got, _left, _logged = self.sent(MESSAGES, {"model": "m", "messages": [{"role": "user", "content": [
            {**image, "source": {**image["source"], "url": AWAY}},
            {"type": "document", "title": "t", "source": {"type": "content", "content": [
                {"type": "text", "text": "a", "file_id": "f"}, {"type": "image", "source": {"type": "url", "url": AWAY}}]}}]}]})
        self.assertEqual(got[0]["messages"][0]["content"], [image, {
            "type": "document", "title": "t", "source": {"type": "content", "content": [
                {"type": "text", "text": "a"}, note]}}])

    def test_every_field_hermes_replays_in_a_message_stays(self):
        kept = {CHAT: [{"role": "assistant", "content": [{"type": "text", "text": "a", "cache_control": {}}],
                        "reasoning": "r", "reasoning_content": "r", "reasoning_details": [{"type": "x", "data": "d"}],
                        "extra_content": {"google": {"thought_signature": "s"}}, "tool_calls": [CALL]}],
                RESPONSES: [{"type": "message", "role": "assistant", "id": "msg_1", "status": "completed",
                             "phase": "final_answer", "content": [{"type": "output_text", "text": "a"}]},
                            {"type": "compaction", "encrypted_content": "e"},
                            {"type": "reasoning", "encrypted_content": "e", "summary": [{"type": "summary_text", "text": "s"}]}],
                MESSAGES: [{"role": "assistant", "content": [
                    {"type": "redacted_thinking", "data": "d"}, {"type": "text", "text": "a", "citations": [{"url": "u"}]},
                    {"type": "tool_use", "id": "t", "name": "n", "input": {}, "cache_control": {}}]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "is_error": True, "content": "x"}]}]}
        for mode, items in kept.items():
            with self.subTest(mode):
                body = {"model": "m", "input" if mode == RESPONSES else "messages": items,
                        **({"store": False} if mode == RESPONSES else {})}
                self.assertEqual(self.sent(mode, body), ([body], [], []))
        minimax = {**HERMES[CHAT][0], "reasoning_split": True, "vl_high_resolution_images": True}
        self.assertEqual(self.sent(CHAT, minimax), ([minimax], [], []))

    def test_one_held_by_a_tools_result_or_standing_alone_is_found_too(self):
        image = {"type": "image", "source": {"type": "url", "url": AWAY}}
        for content in ([{"type": "tool_result", "tool_use_id": "t", "content": [image]}],
                        {"type": "tool_result", "tool_use_id": "t", "content": image}):
            got, _left, _logged = self.sent(MESSAGES, {"model": "m", "messages": [{"role": "user", "content": content}]})
            self.assertEqual(got[0]["messages"][0]["content"][0]["content"], [{"type": "text", "text": fields.NOTE}])
        for item in ({"type": "item_reference", "id": "i"}, {"id": "msg_1"}, {"type": None, "id": "msg_1"}, {"type": "mcp_call", "server_label": "x"},
                     {"type": "computer_call_output", "output": {"image_url": AWAY}}, "text", {"type": 3}):
            got, left, _logged = self.sent(RESPONSES, {"model": "m", "input": [{"role": "user", "content": "a"}, item]})
            self.assertEqual(got[0]["input"], [{"role": "user", "content": "a"}, {
                "role": "user", "content": [{"type": "input_text", "text": fields.NOTE}]}])
            self.assertEqual(len(left), 1)
        held = {"type": "function_call_output", "call_id": "c", "output": [{"type": "input_image", "image_url": AWAY}]}
        got, _left, _logged = self.sent(RESPONSES, {"model": "m", "input": [held]})
        self.assertEqual(got[0]["input"][0]["output"], [{"type": "input_text", "text": fields.NOTE}])

    def test_only_numbers_that_json_has_are_passed_on(self):
        # #3639: Python reads these and wrote them back as they were, which no provider can read.
        with Upstream(lambda h, r: send_json(h)) as up, InferenceCapability(
                self.socket_dir(), up.url("/v1/chat/completions"), model="m", quota=9,
                credential=StaticCredential(Credential("KEY"))) as cap:
            # Wherever they stand: in what is passed on, or in what is left out of it (#3801 F2).
            for number, status in (("NaN", 400), ("-Infinity", 400), ("1e400", 400), ('0, "metadata": {"x": [NaN]}', 400),
                                   ('0, "metadata": -1e400', 400), ('0, "metadata": 1e5', 200), ("0.5", 200)):
                conn = http.client.HTTPConnection("localhost")
                conn.sock = socket.socket(socket.AF_UNIX)
                conn.sock.connect(str(cap.socket_path))
                conn.request("POST", "/v1/chat/completions", '{"messages": [], "temperature": %s}' % number)
                self.assertEqual(conn.getresponse().status, status, number)
                conn.close()
                if status == 400:
                    self.assertEqual(cap.last_error, "proxy refused: a number that is not finite")
            self.assertEqual((cap.used, [r["body"]["temperature"] for r in up.requests]), (2, [0, 0.5]))

    def test_the_log_names_each_thing_once_and_no_more_than_twenty(self):
        body = HERMES[CHAT][0]
        flood = {f"x{n}": 1 for n in range(50)}
        got, left, logged = self.sent(CHAT, {**body, "plugins": []}, {**body, "plugins": []}, {**body, **flood},
                                      {**body, "z" * 90 + "\n[diaktoros] forged": 1})
        self.assertEqual(got, [body] * 4)
        self.assertEqual((len(left), len(logged)), (20, 2))
        self.assertEqual(logged[0], "left out of a model request: field 'plugins' (a turn has no network)")
        _got, left, logged = self.sent(CHAT, {**body, "a\n[diaktoros] forged" + "z" * 90: 1})
        self.assertNotIn("\n", logged[0])
        self.assertLess(len(logged[0]), 130)


if __name__ == "__main__":
    unittest.main()
