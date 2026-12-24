"""Operator-selected foreground routing. Classifiers assign tasks, never authority."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Optional

from . import decisions
from .config import get_int, local_only_enabled
from .ebrake import checkpoint
from .fanout import ModelChoice, choose_auto, classify_effort, session_choice
from .images import has_images
from .plugins import is_plugin_id
from .providers import (MODEL_PRICING, PROVIDER_DEFAULT_CONTEXT_WINDOWS, RAW_FNS,
                        add_usage, estimate_cost, get_context_window, get_custom_base_url,
                        get_ollama_base_url, is_local_inference_url, record_session_usage)
from .route_inventory import Inventory, label
from .worker_routing import Outcomes

MODES = {
    'off': 'Use the selected model. No routing requests.',
    'private': 'Local models and local classification only. Requires a local primary.',
    'economy': 'Prefer lower estimated cost; reserve stronger models for difficult work.',
    'balanced': 'Match model tier to task difficulty and verified outcomes.',
    'performance': 'Prefer the strongest eligible tier, even for simple work.',
    'custom': 'Use routing_roles assignments; otherwise keep the primary.',
}
ENGINES = {
    'local': 'Local rules. No extra requests.',
    'jev': 'TypeSafe Jev · billable · sends up to 2,048 typed characters per task.',
    'openai': 'OpenAI Decisions · billable · sends up to 2,048 typed characters per task.',
}
_LINK = re.compile(r'https?://\S+', re.I)
_ROLE_RULES = (
    ('review', re.compile(r'\b(review|audit|critique|inspect (?:this |the )?(?:diff|pr))\b', re.I)),
    ('documentation', re.compile(r'\b(docs?|document(?:ation)?|readme|changelog|release notes)\b', re.I)),
    ('coding', re.compile(r'\b(fix|debug|implement|refactor|patch|edit|code|tests?|migrate|build|optimize)\b', re.I)),
    ('exploration', re.compile(r'\b(find|locate|search|list|grep|explain|summari[sz]e|where|explore)\b', re.I)),
)
_ROLES = {'supervisor', 'compaction', *(name for name, _ in _ROLE_RULES)}
_USAGE = '/routing off | private | economy | balanced | performance | custom [local|jev|openai] | status'


class RoutingError(ValueError):
    """No authorized route. Do not send the task."""


def routing_label(config):
    mode = config.get('routing_mode') or 'off'
    engine = config.get('routing_engine') or 'local'
    if mode not in MODES or engine not in ENGINES:
        return 'invalid'
    if mode == 'off':
        return 'off'
    return f'{mode} · {"local" if mode == "private" else engine}'


def _assignments(config):
    result = {}
    for entry in str(config.get('routing_roles') or '').split(','):
        if not entry.strip():
            continue
        role, _, model = entry.strip().partition('=')
        role, model = role.strip(), model.strip()
        if role not in _ROLES or role in result or '/' not in model:
            raise RoutingError('Invalid routing_roles. Use role=provider/model, once per role.')
        result[role] = model
    return result


def _local(config):
    provider = config.get('provider')
    if provider == 'ollama':
        model = config.get('chat_model') or config.get('model') or ''
        return (not model.endswith((':cloud', '-cloud'))
                and is_local_inference_url(get_ollama_base_url(config)))
    return provider == 'custom' and is_local_inference_url(get_custom_base_url(config))


def _allowed_rate(choice, primary, explicit):
    if choice.billing != 'api' or label(choice) in explicit:
        return True
    base = MODEL_PRICING.get(primary.model)
    rate = MODEL_PRICING.get(choice.model)
    return bool(base and rate and rate[0] <= base[0] and rate[1] <= base[1])


def _fits(choice, config, tokens):
    # Don't query every local server (or present credentials) just to rank
    # alternatives. The selected adapter checks its live window before use.
    provider = choice.provider
    if provider == 'ollama':
        from .model_tuning import context_for

        window = (context_for(config, provider, choice.model) or get_int(config, 'ollama_num_ctx')
                  or get_int(config, 'ollama_context_window') or PROVIDER_DEFAULT_CONTEXT_WINDOWS[provider])
    elif provider == 'custom':
        window = get_int(config, 'custom_context_window') or PROVIDER_DEFAULT_CONTEXT_WINDOWS[provider]
    else:
        window = get_context_window(provider, choice.model)
    return tokens <= int(window * 0.9)


def _cost(choice, tokens):
    if choice.billing == 'api':
        return estimate_cost(choice.model, tokens, 1000)
    return float('inf') if choice.billing == 'unknown' else 0.0


@dataclass
class Route:
    choice: ModelChoice
    config: dict
    role: str
    effort: str
    note: str
    compactor: ModelChoice
    router: Router
    system_prompt: str = ""

    def compact(self, cfg, messages):
        """Use an eligible side route, never an inherited endpoint credential."""
        from .runtime import is_error_response

        choice = self.compactor
        response = RAW_FNS[choice.provider](cfg, messages, None)
        if is_error_response(response):
            self.router.inventory.cooldown(choice, self.router.config)
            self.router.last += f' · compaction failed on {label(choice)}'
        usage = response.get('_usage') or {}
        if usage:
            record_session_usage(self.router.usage, choice.provider, choice.model,
                                 usage.get('input_tokens', 0), usage.get('output_tokens', 0), cfg,
                                 count_turn=False, cache_read_tokens=usage.get('cache_read_input_tokens', 0),
                                 cache_write_tokens=usage.get('cache_creation_input_tokens', 0))
        return response


class Router:
    def __init__(self, config, usage):
        self.config = config
        self.usage = usage
        self._original_local_only = config.get('local_only', 'auto')
        self.inventory = Inventory()
        self.outcomes = Outcomes()
        self.last = ''
        self._retry_at = 0.0

    @property
    def mode(self):
        return self.config.get('routing_mode') or 'off'

    @property
    def engine(self):
        return 'local' if self.mode == 'private' else self.config.get('routing_engine') or 'local'

    def status(self):
        if self.mode == 'off':
            return 'Routing: off · manual model'
        if self.mode not in MODES or self.engine not in ENGINES:
            return 'Routing: invalid configuration · ' + _USAGE
        status = f'Routing: {self.mode} · {self.engine} · {ENGINES[self.engine]}'
        if self.last:
            status += '\n  Last: ' + self.last
        return status

    def command(self, arg, ui=None):
        """Only the local command loop calls this. Changes last for this session."""
        args = arg.lower().split()
        if not args and ui:
            mode = ui.choose('Routing mode · this session', [
                (k, k + (' (current)' if k == self.mode else ''), v) for k, v in MODES.items()])
            if not mode:
                return ''
            args = [mode]
            if mode not in ('off', 'private') and self._cloud_allowed():
                engine = ui.choose('Classify each task · local or billable API', [
                    (k, k + (' (current)' if k == self.engine else ''), v) for k, v in ENGINES.items()])
                if not engine:
                    return ''
                args.append(engine)
        if not args or args == ['status']:
            return self.status() + '\n  ' + _USAGE
        mode = args[0]
        engine = args[1] if len(args) == 2 else 'local'
        if (len(args) > 2 or mode not in MODES or engine not in ENGINES
                or (mode in ('off', 'private') and engine != 'local')):
            raise RoutingError(_USAGE)
        if mode != 'off' and is_plugin_id(self.config.get('provider')):
            raise RoutingError('Plugin providers require /routing off.')
        if mode == 'private' and not _local(self.config):
            raise RoutingError('Private routing requires a local primary. Select one with /model first.')
        if engine != 'local':
            if not self._cloud_allowed():
                raise RoutingError('Cloud classification requires an API-billed primary and local_only off.')
            if not decisions.available(engine):
                key = 'TYPESAFE_API_KEY' if engine == 'jev' else 'OPENAI_API_KEY'
                raise RoutingError(f'{key} is missing. Use /keys set {key} or choose local.')
        if mode != 'off':
            _assignments(self.config)
        if mode == 'private':
            self.config['local_only'] = 'true'
        elif self.mode == 'private':
            self.config['local_only'] = self._original_local_only
        self.config.update(routing_mode=mode, routing_engine=engine)
        self._retry_at = 0.0
        self.last = ''
        return self.status()

    def _cloud_allowed(self):
        return not local_only_enabled(self.config) and session_choice(self.config).billing == 'api'

    def _classify(self, text, *, local_only=False):
        # Reference URLs aren't instructions (e.g. /docs/ in a coding request).
        intent = _LINK.sub(' ', text)
        role = next((name for name, pattern in _ROLE_RULES if pattern.search(intent)), 'supervisor')
        effort = classify_effort(intent)
        if local_only or self.engine == 'local' or self.mode == 'private' or not self._cloud_allowed():
            return role, effort, 'local'
        if get_int(self.config, 'turn_token_budget') > 0:
            return role, effort, 'local (token budget)'
        if time.monotonic() < self._retry_at:
            return role, effort, 'local (classifier cooling down)'
        if not decisions.available(self.engine):
            return role, effort, 'local (classifier key missing)'
        checkpoint()
        result = decisions.classify(self.engine, text, self.config)
        if not result.error or result.input_tokens or result.output_tokens or result.cost_usd is not None:
            add_usage(self.usage, {'input_tokens': result.input_tokens, 'output_tokens': result.output_tokens,
                                   'cost': result.cost_usd or 0.0, 'decision_calls': 1,
                                   'unknown_turns' if result.cost_usd is None else 'api_turns': 1})
        if result.error:
            if result.error != 'prompt withheld from classifier':
                self._retry_at = time.monotonic() + 60
            return role, effort, f'local ({self.engine}: {result.error})'
        price = 'cost unknown' if result.cost_usd is None else f'~${result.cost_usd:.6f}'
        info = f'{self.engine} {result.confidence:.0%} · {price}'
        if result.confidence < 0.7:
            return role, effort, f'local (low confidence: {info})'
        return result.role, result.effort, info

    def _pick(self, pool, primary, role, effort, tokens):
        if self.mode == 'performance':
            target = 'heavy'
        elif self.mode == 'economy' and effort != 'heavy':
            target = 'light'
        else:
            target = effort
        tier = choose_auto(pool, target, primary.provider).tier
        peers = [c for c in pool if c.tier == tier]
        if len(peers) == 1:
            return peers[0]
        if self.mode == 'economy':
            preferred = min(peers, key=lambda c: _cost(c, tokens))
        else:
            preferred = next((c for c in peers if c.provider == primary.provider), peers[0])
        return self.outcomes.choose(peers, preferred, self.config, 'chat:' + role, effort)

    def plan(self, text: str, messages, tools, *, compact=False) -> Optional[Route]:
        """Resolve once per typed request, not per tool round or retry."""
        from .runtime import calibration_key, estimate_tokens

        if self.mode == 'off':
            return None
        if self.mode not in MODES or self.engine not in ENGINES:
            raise RoutingError(_USAGE)
        if is_plugin_id(self.config.get('provider')):
            raise RoutingError('Plugin providers require /routing off.')
        if self.mode == 'private' and not _local(self.config):
            raise RoutingError('Private routing requires a local primary. Select one with /model first.')
        assignments = _assignments(self.config)
        primary = session_choice(self.config)
        explicit = {s.strip() for s in (self.config.get('routing_models') or '').split(',')}
        checkpoint()
        pool = [c for c in self.inventory.choices(self.config) if _allowed_rate(c, primary, explicit)]
        if not pool:
            raise RoutingError('No eligible model. Check /model or wait for the 60s cooldown.')
        by_name = {label(c): c for c in pool}
        base = by_name.get(label(primary))
        pinned = not text.strip() or has_images(messages)
        choice = base
        if compact:
            role, effort, source = 'compaction', 'light', 'configured'
            choice = by_name.get(assignments.get(role)) or base
        elif pinned:
            role, effort, source = 'supervisor', 'standard', 'primary (attachments or command)'
        else:
            tokens = estimate_tokens(messages, tools, key=calibration_key(primary.provider, self.config))
            eligible = [c for c in pool if c is base or _fits(c, self.config, tokens)]
            if not eligible:
                raise RoutingError('No available route fits the current context.')
            if len(eligible) == 1 or (self.mode == 'custom' and assignments.keys() <= {'compaction'}):
                role, effort, source = self._classify(text, local_only=True)
                source += ' · no alternative needed'
            else:
                role, effort, source = self._classify(text)
            if role in assignments:
                assigned = by_name.get(assignments[role])
                if assigned in eligible:
                    choice = assigned
                    source += ' · role assignment'
                else:
                    source += ' · assigned model unavailable'
            elif self.mode != 'custom':
                choice = self._pick(eligible, primary, role, effort, tokens)
                if 'outcomes' in choice.reason:
                    source += ' · verified outcomes'
        if not choice:
            raise RoutingError('Required model unavailable. Check /model or wait for cooldown.')
        cfg = choice.apply(self.config)
        if self.mode == 'private':
            cfg['local_only'] = 'true'
        compactor = by_name.get(assignments.get('compaction')) or choice
        self.last = f'{self.mode} · {role}/{effort} → {label(choice)} · {source}'
        return Route(choice, cfg, role, effort, self.last, compactor, self)

    def finish(self, route, usage, seconds):
        choice = route.choice
        if usage.get('error'):
            self.inventory.cooldown(choice, self.config)
            self.last += ' · unavailable for 60s'
            return
        # A normal completion is not evidence of correctness. Only observed
        # test outcomes influence later choices; never save prompts or output.
        status = usage.get('verification')
        if status in ('passed', 'failed'):
            cost = (estimate_cost(choice.model, usage.get('input_tokens', 0), usage.get('output_tokens', 0))
                    if choice.billing == 'api' else 0.0)
            self.outcomes.record(choice, self.config, 'chat:' + route.role, route.effort,
                                 'finished' if status == 'passed' else 'failed', seconds, cost)
            self.last += ' · tests ' + status
