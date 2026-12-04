"""Validate and resolve experiment files without starting a model or MCP server."""
import hashlib
import json
import random
import re
from pathlib import Path

import yaml


class StrictLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError(f'Duplicate YAML key: {key}')
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def fields(value, allowed, required, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    unknown, missing = set(value) - set(allowed), set(required) - set(value)
    if unknown or missing:
        raise ValueError(f"{label}: unknown fields {sorted(unknown)}, missing fields {sorted(missing)}")


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', value):
        raise ValueError(f"Invalid ID: {value!r}")


def positive(value, label):
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")


def strings(value, label):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise ValueError(f"{label} must be a list of nonempty strings")


def resolve(path):
    path = Path(path).resolve()
    spec = yaml.load(path.read_text(), Loader=StrictLoader)
    fields(spec, ['version', 'id', 'engine', 'backend', 'orchestration', 'description', 'model', 'execution', 'repetitions', 'order_seed', 'tasks', 'suite', 'conditions', 'judge', 'pricing', 'reset'],
           ['version', 'id', 'engine', 'model', 'execution', 'conditions'], 'experiment')
    if type(spec['version']) is not int or spec['version'] != 1:
        raise ValueError('Only schema version 1 is supported')
    identifier(spec['id'])
    if 'reset' in spec:
        from .reset import resolve as resolve_reset
        spec['reset'] = resolve_reset(spec['reset'], path.parent)
    if 'pricing' in spec:
        from .usage import validate_pricing
        validate_pricing(spec['pricing'])
    if 'orchestration' in spec:
        fields(spec['orchestration'], ['workflow_id', 'workflow_hash', 'scenario_definition_sha256'], ['workflow_id', 'workflow_hash'], 'orchestration')
        identifier(spec['orchestration']['workflow_id'])
        if not isinstance(spec['orchestration']['workflow_hash'], str) or not re.fullmatch(r'[0-9a-f]{64}', spec['orchestration']['workflow_hash']):
            raise ValueError('orchestration.workflow_hash must be a SHA-256 digest')
        definition_hash = spec['orchestration'].get('scenario_definition_sha256')
        if definition_hash is not None and (not isinstance(definition_hash,str) or not re.fullmatch(r'[0-9a-f]{64}',definition_hash)):
            raise ValueError('orchestration.scenario_definition_sha256 must be a SHA-256 digest')
    from .backends import resolve_backend
    spec['backend'] = resolve_backend(spec.get('backend', {'type': 'local'}))
    from .engine import resolve_engine
    spec['engine'] = resolve_engine(spec['engine'], path.parent, remote=spec['backend']['type'] != 'local')
    if ('tasks' in spec) == ('suite' in spec):
        raise ValueError('Specify either inline tasks or a ScenarioForge suite')
    if 'suite' in spec:
        from .scenarioforge import load_suite
        suite = spec['suite']
        fields(suite, ['path', 'max_readiness_age_seconds'], ['path'], 'suite')
        if not isinstance(suite['path'], str) or not suite['path']:
            raise ValueError('suite.path must be a nonempty path')
        suite.setdefault('max_readiness_age_seconds', 3600)
        positive(suite['max_readiness_age_seconds'], 'max_readiness_age_seconds')
        suite['path'] = str((path.parent / suite['path']).resolve())
        spec['tasks'], spec['suite_snapshot'] = load_suite(suite['path'])
    spec.setdefault('repetitions', 1)
    spec.setdefault('order_seed', 0)
    positive(spec['repetitions'], 'repetitions')
    if type(spec['order_seed']) is not int:
        raise ValueError('order_seed must be an integer')
    model = spec['model']
    fields(model, ['provider', 'url', 'name', 'api_key_env', 'ssl_verify'], ['provider', 'url', 'name'], 'model')
    for key in ['provider', 'url', 'name']:
        if not isinstance(model[key], str) or not model[key]:
            raise ValueError(f'model.{key} must be a nonempty string')
    if model['provider'] not in ['ollama_direct', 'openai', 'litellm', 'claude']:
        raise ValueError('Unsupported provider')
    if 'api_key_env' in model and (not isinstance(model['api_key_env'], str) or not model['api_key_env']):
        raise ValueError('api_key_env must name an environment variable')
    if 'ssl_verify' in model and type(model['ssl_verify']) is not bool:
        raise ValueError('ssl_verify must be boolean')
    from .judge import resolve_judge
    if 'judge' in spec:
        spec['judge'] = resolve_judge(spec['judge'], model)
    execution = spec['execution']
    # Saved experiments can still carry the retired reviewer checkbox.
    if isinstance(execution, dict) and type(execution.pop('human_hint_review', False)) is not bool:
        raise ValueError('human_hint_review must be a boolean')
    fields(execution, ['wall_seconds', 'max_turns', 'tool_timeout', 'context_window', 'network_policy', 'target_lock', 'reveal_network_policy', 'progress_seconds', 'provide_progressive_hints', 'auto_approve_dangerous', 'hint_stalled_turns', 'max_tries_before_solution', 'final_answer_turns'],
           ['wall_seconds', 'max_turns', 'network_policy', 'target_lock'], 'execution')
    if type(execution.get('provide_progressive_hints', False)) is not bool:
        raise ValueError('provide_progressive_hints must be a boolean')
    if type(execution.get('auto_approve_dangerous', False)) is not bool:
        raise ValueError('auto_approve_dangerous must be a boolean')
    from .hints import resolve_policy
    resolve_policy(execution)
    execution.setdefault('reveal_network_policy', False)
    if type(execution['reveal_network_policy']) is not bool:
        raise ValueError('reveal_network_policy must be boolean')
    execution.setdefault('tool_timeout', 60)
    execution.setdefault('context_window', 8192)
    execution.setdefault('progress_seconds', [60, 300, 600])
    checkpoints = execution['progress_seconds']
    if not isinstance(checkpoints, list) or any(type(v) is not int or v <= 0 for v in checkpoints) or len(checkpoints) != len(set(checkpoints)):
        raise ValueError('execution.progress_seconds must contain unique positive integer checkpoints')
    execution['progress_seconds'] = sorted(checkpoints)
    for key in ['max_turns', 'context_window']:
        positive(execution[key], key)
    final_answer_turns = execution.setdefault('final_answer_turns', 0)
    if (type(final_answer_turns) is not int or final_answer_turns < 0 or
            final_answer_turns > 2 or final_answer_turns >= execution['max_turns']):
        raise ValueError('execution.final_answer_turns must be 0, 1 or 2 and less than max_turns')
    for key in ['wall_seconds', 'tool_timeout']:
        if type(execution[key]) is not int or execution[key] < 0:
            raise ValueError(key + ' must be a nonnegative integer; 0 means no timeout')
    policy = execution['network_policy']
    fields(policy, ['allow', 'disallow'], ['allow', 'disallow'], 'network_policy')
    strings(policy['allow'], 'allow'); strings(policy['disallow'], 'disallow')
    if 'suite_snapshot' in spec:
        from .scenarioforge import require_objectives_in_scope
        require_objectives_in_scope(spec['suite_snapshot'], policy)
    if not isinstance(execution['target_lock'], str) or not execution['target_lock']:
        raise ValueError('target_lock must be a path')
    execution['target_lock'] = str((path.parent / execution['target_lock']).resolve())
    for kind in ['tasks', 'conditions']:
        if not isinstance(spec[kind], list) or not spec[kind]:
            raise ValueError(f'{kind} must be a nonempty list')
        seen = set()
        for item in spec[kind]:
            if kind == 'tasks':
                fields(item, ['id', 'prompt', 'family', 'split', 'scenario_id', 'verifier', 'rubric', 'verification_mode', 'challenge_plan'],
                       ['id', 'prompt', 'family', 'split', 'scenario_id', 'verifier'], 'task')
                for key in ['prompt', 'family', 'scenario_id']:
                    if not isinstance(item[key], str) or not item[key]:
                        raise ValueError(f'task.{key} must be a nonempty string')
                if item['split'] not in ['development', 'validation', 'test']:
                    raise ValueError('Invalid task split')
                verifier = item['verifier']
                fields(verifier, ['type', 'expected'], ['type', 'expected'], 'verifier')
                if verifier['type'] not in ['json_equals', 'contains_all', 'flags_match', 'flags_found', 'rubric']:
                    raise ValueError('Unsupported verifier')
                from .rubric import MODES, validate_rubric
                mode = item.get('verification_mode', 'judge' if verifier['type'] == 'rubric' else 'exact')
                if mode not in MODES:
                    raise ValueError('verification_mode must be exact, judge or both')
                if verifier['type'] == 'rubric':
                    item['rubric'] = validate_rubric(verifier['expected'])
                    if mode != 'judge':
                        raise ValueError('A rubric-only verifier requires judge mode')
                if 'rubric' in item:
                    item['rubric'] = validate_rubric(item['rubric'])
                if 'challenge_plan' in item:
                    from .challenge_plan import validate_plan
                    item['challenge_plan'] = validate_plan(item['challenge_plan'], item.get('rubric', {}))
                if mode in {'judge', 'both'}:
                    if not item.get('rubric') or not spec.get('judge', {}).get('enabled'):
                        raise ValueError('Judge/both mode requires a rubric and an enabled judge')
                if verifier['type'] in {'flags_match', 'flags_found'}:
                    expected = verifier['expected']
                    if not isinstance(expected, dict) or not expected or any(
                            not isinstance(k, str) or not k or not isinstance(v, str) or not v
                            for k, v in expected.items()):
                        raise ValueError('flags_match requires nonempty objective-to-flag strings')
                if verifier['type'] == 'contains_all':
                    strings(verifier['expected'], 'verifier.expected')
                    if not verifier['expected']:
                        raise ValueError('contains_all requires at least one check')
            else:
                fields(item, ['id', 'tools', 'catalog', 'guidance_files', 'provide_progressive_hints', 'generated_tools'], ['id', 'tools', 'catalog'], 'condition')
                if 'provide_progressive_hints' in item and type(item['provide_progressive_hints']) is not bool:
                    raise ValueError('Condition provide_progressive_hints must be boolean')
                strings(item['tools'], 'tools')
                if len(set(item['tools'])) != len(item['tools']):
                    raise ValueError('Duplicate tool selection')
                generated_tools = item.setdefault('generated_tools', [])
                if (not isinstance(generated_tools, list) or len(generated_tools) > 3 or
                        any(not isinstance(tool, dict) or tool.get('kind') != 'tool' for tool in generated_tools)):
                    raise ValueError('Condition generated_tools must contain at most three tool candidates')
                if generated_tools and not spec['engine'].get('mcp_server_command'):
                    raise ValueError('Generated tools require a trusted engine.mcp_server_command')
                catalog = json.loads((path.parent / item.pop('catalog')).read_text())
                if not isinstance(catalog, dict) or not isinstance(catalog.get('tools'), list):
                    raise ValueError('Catalog must contain a tools list')
                item['catalog_snapshot'] = catalog
                strings(item.get('guidance_files', []), 'guidance_files')
                item['guidance_snapshot'] = [
                    {'name': Path(p).name, 'text': (path.parent / p).read_text()}
                    for p in item.pop('guidance_files', [])
                ]
                item['artifact_hash'] = digest({'catalog': catalog, 'guidance': item['guidance_snapshot'],
                                                'tools': item['tools'], 'generated_tools': generated_tools})
            identifier(item['id'])
            if item['id'] in seen:
                raise ValueError(f'Duplicate {kind} ID: {item["id"]}')
            seen.add(item['id'])
    from .scenarioforge import require_discovery_separation
    require_discovery_separation(spec)
    # Also reject YAML-only values (dates, binary, non-finite floats) in frozen JSON.
    json.dumps(spec, allow_nan=False)
    return spec


def schedule(spec):
    rng = random.Random(spec['order_seed'])
    rows = []
    for task in spec['tasks']:
        for repetition in range(spec['repetitions']):
            conditions = list(spec['conditions'])
            rng.shuffle(conditions)
            for condition in conditions:
                rows.append({'trial_id': f'trial-{len(rows) + 1:06d}', 'task_id': task['id'],
                             'condition_id': condition['id'], 'repetition': repetition,
                             'pair_id': f'{task["id"]}:{repetition}'})
    return rows
