"""What a model request from the sandbox may ask of the provider: to answer, and nothing else.

A turn's sandbox has no network. The provider does, and its API can be asked to use it: to search
the web, call a server named in the request, run code, fetch an image's address, keep the
conversation, or continue one it kept. A request that did would carry what the agent read out of
the sandbox, to a place the text it read may have named. So a request is cut down to what Hermes
sends for a seat, by lists of what may pass and not of what may not: a field, tool or part that is
in no list is left out, and the turn goes on without it (``clean`` says what it left out).

- **Fields** (``FIELDS``): the conversation, the client's own tools, and how to generate. No
  plugins, search options, provider routing, stored prompts or responses, or remote servers. What
  the operator's own profile sets (#3635) is not the sandbox's: the proxy adds it afterwards.
- **Tools**: those the client runs itself. A hosted one (``web_search``, ``mcp``,
  ``code_execution_…``) is one the provider runs.
- **Messages, items and their parts** (``MEMBERS``, ``INLINE``): text, tool calls and results,
  reasoning, and a file or image given whole; and of each, what is named for its kind. One that is
  only an address, or the id of something the provider holds, is replaced by a line that says so.

From Hermes 1.1.0: recorded on each of a seat's five wires, and its own record of what every provider
it knows is sent, whose generation fields are in the lists too. Host only: the sandbox's copy of the
proxy never imports this.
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
        'options', 'reasoning_split', 'vl_high_resolution_images'},
    'codex_responses': _GENERATE | {
        'input', 'instructions', 'max_output_tokens', 'text', 'include', 'store', 'background',
        'truncation', 'context_management', 'prompt_cache_retention'},
    'anthropic_messages': _GENERATE | {
        'messages', 'system', 'max_tokens', 'stop_sequences', 'output_config', 'cache_control',
        'context_management'}}
CLIENT_TOOLS = {'function', 'custom'}
CHOICES = CLIENT_TOOLS | {'auto', 'any', 'none', 'tool', 'allowed_tools'}
_MESSAGE = frozenset({
    'role', 'content', 'name', 'tool_calls', 'tool_call_id', 'refusal', 'reasoning', 'reasoning_content',
    'reasoning_details', 'extra_content', 'cache_control'})
# What a message, item or part that holds text, or a call by the client's own tools, may say, by its
# kind. An id is there only beside the whole of what it names: alone it is something the provider kept.
MEMBERS = {
    None: _MESSAGE, 'message': _MESSAGE | {'type', 'id', 'status', 'phase'},
    **{kind: {'type', *names.split()} for kind, names in {
        'text': 'text citations cache_control', 'input_text': 'text', 'output_text': 'text',
        'summary_text': 'text', 'reasoning_text': 'text', 'refusal': 'refusal',
        'thinking': 'thinking signature', 'redacted_thinking': 'data',
        'reasoning': 'encrypted_content summary content', 'compaction': 'encrypted_content content cache_control',
        'function_call': 'call_id name arguments', 'function_call_output': 'call_id output',
        'custom_tool_call': 'call_id name input', 'custom_tool_call_output': 'call_id output',
        'tool_use': 'id name input cache_control',
        'tool_result': 'tool_use_id content is_error cache_control'}.items()}}
HOLDS = ('content', 'output', 'summary', 'thinking')     # those that may be a list of parts
# Parts that hold a file, and where: whole (a ``data:`` address, base64, text), or it is left out.
INLINE = {'image_url': 'image_url', 'input_image': 'image_url', 'video_url': 'video_url',
          'input_audio': 'input_audio', 'file': 'file', 'input_file': 'file_data',
          'image': 'source', 'document': 'source'}
LABELS = {'detail', 'filename', 'format'}       # what else such a part may say of its file
ABOUT = LABELS | {'type', 'title', 'context', 'citations', 'cache_control'}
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
    if mode == 'codex_responses' and payload.get('store') not in (None, False):
        del payload['store']                # ``bounded_request`` says false, whoever asks
        out('field', 'store')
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
    """One message or item of the conversation, cut down. One with no kind is a message, which has
    a role: an id alone asks for an item the provider kept."""
    kind = _kind(item)
    if kind in MEMBERS and (kind is not None or 'role' in item):
        return _held(item, MEMBERS[kind], mode, out)
    out('item', kind)
    return {'role': 'user', 'content': [_note(mode)]}


def _held(holder: dict, may: set, mode: str, out) -> dict:
    """What ``holder`` may say, with the parts it holds each whole, or replaced by the note."""
    kept = {}
    for name, value in holder.items():
        if name not in may:
            out('message field', name)
            continue
        if name in HOLDS and isinstance(value, dict):       # one part where a list belongs
            value = [value]
        if name in HOLDS and isinstance(value, list):
            value = [_part(part, mode, out) for part in value]
        kept[name] = value
    return kept


def _part(part, mode: str, out):
    if isinstance(part, str):
        return part
    kind = _kind(part)
    if kind is not None and kind in MEMBERS:
        return _held(part, MEMBERS[kind], mode, out)
    where = INLINE.get(kind)
    file = part.get(where) if where else None
    if where == 'source' and _kind(file) in ('base64', 'text', 'content'):
        # A document's own content is a list of parts, each cut down as any other.
        file = _held(file, {'type', 'media_type', 'data', 'content'}, mode, out)
    elif not _whole(file, where):
        out('part', kind)
        return _note(mode)
    return {**_held(part, {where, *ABOUT}, mode, out), where: file}


def _note(mode: str) -> dict:
    return {'type': 'input_text' if mode == 'codex_responses' else 'text', 'text': NOTE}


def _whole(file, where: str | None) -> bool:
    """Whether what a part holds as its file is all of it, with nothing for the provider to fetch."""
    if isinstance(file, str):
        return where not in (None, 'source') and _inline(file)
    said = set(file) - LABELS if isinstance(file, dict) and where != 'source' else set()
    if where == 'input_audio':
        return said == {'data'} and isinstance(file['data'], str)
    return bool(said) and all(_inline(file[name]) for name in said)


def _inline(address) -> bool:
    return isinstance(address, str) and address.lstrip()[:5].lower() == 'data:'
