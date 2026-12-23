"""Fit tool payloads before serialization, preserving valid JSON and control fields."""
import json

# Compact profile (AI_BRIDGE_RESPONSE_PROFILE=compact) byte budget for one
# backend response. Callers may tighten it per call; it is never a floor.
COMPACT_OUTPUT_BYTES = 4096


def clip_ends(text: str, limit: int) -> tuple[str, bool]:
    """Fit a UTF-8 preview into a byte limit without splitting a character."""
    data = text.encode('utf-8', 'replace')
    if len(data) <= limit:
        return text, False
    marker = b'\n...[truncated]...\n'
    if limit <= len(marker):
        return marker[:limit].decode('ascii'), True
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return (data[:head] + marker + data[-tail:]).decode('utf-8', 'ignore'), True


def compact_limit(requested=None) -> int:
    """Effective compact budget in bytes: the default cap or a bounded caller override."""
    try:
        limit = int(requested) if requested is not None else COMPACT_OUTPUT_BYTES
    except (TypeError, ValueError):
        limit = COMPACT_OUTPUT_BYTES
    return max(512, min(limit, 65536))


def scrub(item, redact):
    """Apply the redactor to every string in a payload (keys included)."""
    if isinstance(item, str):
        return redact(item)
    if isinstance(item, list):
        return [scrub(v, redact) for v in item]
    if isinstance(item, dict):
        return {redact(str(k)): scrub(v, redact) for k, v in item.items()}
    return item


def render(payload, limit, redact):
    floor = 1024 if isinstance(payload, dict) and ('privilege' in payload or 'remote_privilege' in payload) else 512
    limit = max(floor, limit)
    if isinstance(payload, str):
        text = redact(payload)
        if len(text) <= limit:
            return text
        return text[:limit//2]+'\n...[text truncated]...\n'+text[-max(0,limit//2-30):]
    # Serialize/redact first so replacement never breaks escape sequences in values.
    # Redactor replacements are plain ASCII and valid inside JSON strings.
    value = scrub(json.loads(json.dumps(payload, ensure_ascii=False, default=str)), redact)
    encode = lambda v: json.dumps(v, ensure_ascii=False, indent=1)
    if len(encode(value)) <= limit:
        return encode(value)
    if isinstance(value, dict) and 'approval' in value:
        # A shortened operation is unsafe to approve. Keep the exact request
        # and its execution status even when they exceed the preview budget.
        keys = ('status', 'approval', 'execution_started', 'automatic_retry', 'privilege',
                'privilege_message', 'remote_privilege', 'remote_privilege_message')
        required = {key: value[key] for key in keys if key in value}
        required['truncation'] = {'truncated': True}
        return encode(required)
    previous = value.get('truncation') if isinstance(value, dict) else None
    changed = set()
    def shrink(v, budget, path=''):
        if isinstance(v, str) and len(v) > budget:
            changed.add(path)
            return v[:budget//2]+' ...[cut]... '+v[-budget//2:]
        if isinstance(v, list):
            if len(v) > max(1, budget//128):
                changed.add(path)
                v = v[:max(1,budget//128)]
            return [shrink(item, budget, path+f'[{i}]') for i,item in enumerate(v)]
        if isinstance(v, dict):
            return {k: shrink(item, budget, path+'.'+k) for k,item in v.items()}
        return v
    budget = max(64, limit//3)
    while True:
        value = shrink(value, budget)
        result = dict(value) if isinstance(value, dict) else {'items': value}
        truncation = dict(previous) if isinstance(previous, dict) else {}
        truncation.update(truncated=True, fields=sorted(changed | set(truncation.get('fields') or ()))[:12])
        result['truncation'] = truncation
        text = encode(result)
        if len(text) <= limit:
            return text
        if budget == 64:
            # Very large metadata shapes: preserve known control fields, never
            # splice serialized JSON. Normal tool schemas do not need this fallback.
            keys = ('job_id','agent','status','outcome','session_id','exit_code','is_error','failure','error','next','next_offset','next_start_line','next_offset_bytes','generation','privilege','privilege_message','remote_privilege','remote_privilege_message','host','method','committed','staging_cleanup')
            result = {k: shrink(value[k],64,k) for k in keys if isinstance(value,dict) and k in value}
            result['truncation'] = {**truncation, 'metadata_omitted': True}
            if len(encode(result)) > limit:
                result = {'error': 'Result metadata exceeds response limit.', 'truncation': {'truncated': True},
                          **{k: value[k] for k in ('privilege', 'privilege_message', 'remote_privilege', 'remote_privilege_message', 'host', 'method', 'generation', 'next_offset', 'next_start_line', 'next_offset_bytes') if isinstance(value, dict) and k in value}}
            return encode(result)
        budget = max(64, budget//2)


def render_bytes(payload, limit, redact):
    """Render within a byte budget, re-fitting by the measured encoded size.

    render bounds characters; Unicode content can still exceed a byte budget.
    Each round re-measures the actual encoded size and lowers the character
    budget by the observed bytes-per-character ratio until the bytes fit.
    """
    text = render(payload, limit, redact)
    if isinstance(payload, dict) and 'approval' in payload:
        return text
    for _ in range(8):
        encoded = text.encode('utf-8', 'replace')
        if len(encoded) <= limit:
            break
        chars = max(64, limit * len(text) // len(encoded))
        if chars >= len(text):
            break  # cannot make progress; return the last safe render
        text = render(payload, chars, redact)
    return text
