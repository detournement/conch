"""Validate Works authority before the kernel accepts a mission."""
from ..plugins import register_extension


def _normalize(raw):
    from ..kernel.model import KernelError

    if not isinstance(raw, dict):
        raise KernelError('mission spec capitol must be a dict')
    unknown = set(raw) - {'workflows', 'allow_start', 'allow_respond', 'max_runs', 'bind_scheduled'}
    if unknown:
        raise KernelError(f'mission spec capitol has unknown field(s) {sorted(unknown)} — failing closed')
    if not raw:
        return {}
    workflows = raw.get('workflows', [])
    if not isinstance(workflows, (list, tuple)) or any(
        not isinstance(item, str) or not item.strip() for item in workflows
    ):
        raise KernelError('capitol.workflows must be a list of workflow id strings')
    try:
        max_runs = int(raw.get('max_runs', 3))
    except (TypeError, ValueError):
        raise KernelError('capitol.max_runs must be an integer') from None
    if max_runs < 0:
        raise KernelError('capitol.max_runs must not be negative')
    result = {'workflows': list(workflows), 'max_runs': max_runs}
    for key in ('allow_start', 'allow_respond', 'bind_scheduled'):
        value = raw.get(key, False)
        if not isinstance(value, bool):
            raise KernelError(f'capitol.{key} must be boolean')
        if value and key != 'allow_respond' and not workflows:
            raise KernelError(f'capitol.{key} requires a non-empty capitol.workflows allowlist')
        result[key] = value
    return result


register_extension('mission_spec', 'capitol', _normalize)
