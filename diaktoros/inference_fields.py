"""What a model request from the sandbox may ask of the provider: to answer, and nothing else.

A turn's sandbox has no network. The provider does, and its API can be asked to use it: to search
the web, call a server named in the request, run code, fetch an image's address, keep the
conversation, or continue one it kept. A request that did would carry what the agent read out of
the sandbox, to a place the text it read may have named. So a request is cut down to what Hermes
sends for a seat, by lists of what may pass and not of what may not: a field, tool or part that is
in no list is left out, and the turn goes on without it (``clean`` says what it left out).

- **Fields** (``FIELDS``): the conversation, the client's own tools, and how to generate. No
  plugins, search options, provider routing, stored prompts or responses, or remote servers.
- **Tools**: those the client runs itself. A hosted one (``web_search``, ``mcp``,
  ``code_execution_…``) is one the provider runs.
- **Parts of a message** (``TEXT``, ``INLINE``): text, tool calls and results, reasoning, and a
  file or image given whole. One given by address, or by the id of a file the provider holds, is
  replaced by a line that says so.

Recorded from Hermes 1.1.0 on each of a seat's five wires; the generation fields of its provider
profiles are in the lists too. Host only: the sandbox's copy of the proxy never imports this.
"""
from __future__ import annotations

_GENERATE = frozenset({
    'model', 'tools', 'tool_choice', 'parallel_tool_calls', 'stream', 'temperature', 'top_p', 'top_k',
    'reasoning', 'thinking', 'prompt_cache_key'})
FIELDS = {
    'chat_completions': _GENERATE | {
        'messages', 'stream_options', 'max_tokens', 'max_completion_tokens', 'n', 'best_of', 'min_p',
        'stop', 'seed', 'response_format', 'frequency_penalty', 'presence_penalty', 'verbosity',
        'reasoning_effort', 'thinking_config', 'think', 'enable_thinking', 'chat_template_kwargs',
        'options'},
    'codex_responses': _GENERATE | {
        'input', 'instructions', 'max_output_tokens', 'text', 'include', 'store', 'background',
        'truncation', 'context_management', 'prompt_cache_retention'},
    'anthropic_messages': _GENERATE | {
        'messages', 'system', 'max_tokens', 'stop_sequences', 'output_config', 'cache_control',
        'context_management'}}
CLIENT_TOOLS = {'function', 'custom'}
CHOICES = CLIENT_TOOLS | {'auto', 'any', 'none', 'tool', 'allowed_tools'}
# Parts and items that hold only text, or a call and its result by the client's own tools.
TEXT = {'text', 'input_text', 'output_text', 'summary_text', 'reasoning_text', 'refusal', 'message',
        'function_call', 'function_call_output', 'custom_tool_call', 'custom_tool_call_output',
        'tool_use', 'tool_result', 'thinking', 'redacted_thinking', 'reasoning', 'compaction'}
# Parts that hold a file, and where: whole (a ``data:`` address, base64, text), or it is left out.
INLINE = {'image_url': 'image_url', 'input_image': 'image_url', 'video_url': 'video_url',
          'input_audio': 'input_audio', 'file': 'file', 'input_file': 'file_data',
          'image': 'source', 'document': 'source'}
LABELS = {'detail', 'filename', 'format'}       # what else such a part may say of its file
NOTE = '[left out by the host: a turn has no network, and the provider would have to fetch this]'


def clean(payload: dict, mode: str) -> list[str]:
    """Cut ``payload`` down in place; what was left out, each once, in a few words."""
    left: dict[str, None] = {}

    def out(what: str, name) -> None:
        left[f'{what} {str(name)[:40]!r}'] = None
    for name in [name for name in payload if name not in FIELDS[mode]]:
        del payload[name]
        out('field', name)
    _tools(payload, mode, out)
    if mode == 'codex_responses':
        if payload.get('store') not in (None, False):
            out('field', 'store')
        payload['store'] = False            # the API's own default is to keep the response
    for name in ('messages', 'input', 'system'):
        if isinstance(payload.get(name), list):
            payload[name] = [_item(item, mode, out) for item in payload[name]]
    return list(left)


def _kind(value) -> str | None:
    """The ``type`` of a tool, item or part: None when it names none, "?" when it is no string."""
    kind = value.get('type') if isinstance(value, dict) else '?'
    return kind if kind is None or isinstance(kind, str) else '?'


def _tools(payload: dict, mode: str, out) -> None:
    tools = payload.get('tools')
    if tools is not None:
        kept = []
        for tool in tools if isinstance(tools, list) else [tools]:
            kind = _kind(tool)              # Messages names no type for a client's own tool
            if kind in CLIENT_TOOLS or (kind is None and mode == 'anthropic_messages'):
                kept.append(tool)
            else:
                out('tool', kind)
        payload['tools'] = kept
        if tools and not kept:              # a choice among no tools is refused
            del payload['tools']
            payload.pop('tool_choice', None)
    choice = payload.get('tool_choice')
    if isinstance(choice, dict) and _kind(choice) not in CHOICES:
        del payload['tool_choice']
        out('tool choice', _kind(choice))


def _item(item, mode: str, out):
    """One message or item of the conversation, with its parts cut down."""
    kind = _kind(item)
    if kind is not None and kind not in TEXT:
        out('item', kind)
        return {'role': 'user', 'content': [_note(mode)]}
    return _held(item, mode, out)


def _held(holder: dict, mode: str, out) -> dict:
    """``holder`` with the parts it holds each whole, or replaced by the note."""
    for name in ('content', 'output'):
        parts = holder.get(name)
        if isinstance(parts, dict):         # one part where a list belongs
            parts = [parts]
        if isinstance(parts, list):
            holder = {**holder, name: [_part(part, mode, out) for part in parts]}
    return holder


def _part(part, mode: str, out):
    if isinstance(part, str):
        return part
    kind = _kind(part)
    if kind in TEXT:
        return _held(part, mode, out)
    if _whole(part):
        return part
    out('part', kind)
    return _note(mode)


def _note(mode: str) -> dict:
    return {'type': 'input_text' if mode == 'codex_responses' else 'text', 'text': NOTE}


def _whole(part: dict) -> bool:
    """Whether a part that holds a file holds all of it, with nothing for the provider to fetch."""
    where = INLINE.get(_kind(part) or '')
    held = part.get(where) if where else None
    if not held or any(part.get(name) for name in ('url', 'file_url', 'file_id')):
        return False
    if where == 'source':
        kind = _kind(held)
        return kind in ('base64', 'text') or (kind == 'content' and _plain(held.get('content')))
    if isinstance(held, str):
        return _inline(held)
    said = set(held) - LABELS if isinstance(held, dict) else set()
    if where == 'input_audio':
        return said == {'data'} and isinstance(held['data'], str)
    return bool(said) and all(_inline(held[name]) for name in said)


def _inline(address) -> bool:
    return isinstance(address, str) and address.lstrip()[:5].lower() == 'data:'


def _plain(content) -> bool:
    """A document's own content: text, or images that are whole."""
    return isinstance(content, str) or (isinstance(content, list) and all(
        _kind(part) == 'text' or (isinstance(part, dict) and _whole(part)) for part in content))
