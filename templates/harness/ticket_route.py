#!/usr/bin/env python3
"""Best-effort ticket event logging for route decisions and runs. Stdlib only."""

_MAX_TEXT = 160
_MAX_ID = 64


def _short_text(value, limit=_MAX_TEXT):
    if value is None:
        return None
    if isinstance(value, dict):
        for key in ('verdict', 'status', 'decision', 'id', 'code', 'where', 'reason'):
            if key in value and isinstance(value[key], str):
                value = value[key]
                break
        else:
            return ''
    if not isinstance(value, str):
        value = str(value)
    if '\n' in value or '\r' in value:
        value = value.splitlines()[0]
    if len(value) > limit:
        return value[:limit - 3] + '...'
    return value


def _short_list(values, limit=_MAX_ID):
    if values is None:
        return None
    if isinstance(values, (list, tuple)):
        return [_short_text(item, limit) for item in values]
    return [_short_text(values, limit)]


def _short_defects(defects):
    if defects is None:
        return None
    if isinstance(defects, bool):
        return int(defects)
    if isinstance(defects, int):
        return defects
    if isinstance(defects, (list, tuple)):
        return [
            item if isinstance(item, int) and not isinstance(item, bool)
            else _short_text(item, _MAX_ID)
            for item in defects
        ]
    return _short_text(defects, _MAX_ID)


def _short_scalar_or_map(value):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _short_text(value, _MAX_ID)
    if isinstance(value, (list, tuple)):
        return [
            item if isinstance(item, (bool, int, float)) or item is None
            else _short_text(item, _MAX_ID)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            _short_text(k, _MAX_ID): (
                v if isinstance(v, (bool, int, float)) or v is None
                else _short_text(v, _MAX_ID)
            )
            for k, v in value.items()
        }
    return _short_text(value, _MAX_ID)


def _emit(etype, data, project):
    try:
        import tickets
        try:
            ticket = tickets.get_current_ticket(project) or ''
        except Exception:
            ticket = ''
        tickets.event(type=etype, ticket=ticket, data=data, session=None, project=project)
    except Exception:
        pass


def log_decision(run_id, slice_id, pick, alternatives, reason, project):
    """Record a router pick decision without ever raising."""
    try:
        run_val = _short_text(run_id, _MAX_TEXT)
        slice_val = _short_text(slice_id, _MAX_ID)
        pick_val = _short_text(pick, _MAX_ID)
        alts_val = _short_list(alternatives, _MAX_ID)
        reason_val = _short_text(reason, _MAX_TEXT)
        data = {
            'run': run_val,
            'run_id': run_val,
            'slice': slice_val,
            'phase': 'pick',
            'model': pick_val,
            'pick': pick_val,
            'alternatives': alts_val,
            'inputs': {'slice': slice_val, 'alternatives': alts_val},
            'reason': reason_val,
        }
        _emit('route_decision', data, project)
    except Exception:
        pass


def log_outcome(run_id, slice_id, model, status, review, defects, project):
    """Record a router slice outcome without ever raising."""
    try:
        run_val = _short_text(run_id, _MAX_TEXT)
        slice_val = _short_text(slice_id, _MAX_ID)
        data = {
            'run': run_val,
            'run_id': run_val,
            'slice': slice_val,
            'phase': 'outcome',
            'model': _short_text(model, _MAX_ID),
            'status': _short_text(status, _MAX_ID),
            'review': _short_text(review, _MAX_TEXT),
            'defects': _short_defects(defects),
        }
        _emit('route_decision', data, project)
    except Exception:
        pass


def log_run(run_id, status, slices, tokens, wall_s, project):
    """Record a completed route run summary without ever raising."""
    try:
        wall_val = (
            wall_s if isinstance(wall_s, (int, float)) and not isinstance(wall_s, bool)
            else _short_text(wall_s, _MAX_ID)
        )
        data = {
            'run': _short_text(run_id, _MAX_TEXT),
            'status': _short_text(status, _MAX_ID),
            'slices': _short_scalar_or_map(slices),
            'tokens': _short_scalar_or_map(tokens),
            'wall_s': wall_val,
        }
        _emit('route_run', data, project)
    except Exception:
        pass
