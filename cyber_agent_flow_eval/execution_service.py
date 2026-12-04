"""Headless execution adapter around MCPSession, independent of CLI and Flask.

Run in a dedicated process: CAF_RUN_BASE_DIR and CAF_TOOLS_CONFIG_PATH are
process-scoped configuration shared with the native MCP subprocess.
"""
import asyncio
import json
import inspect
import os
import threading
import time
from pathlib import Path
from datetime import datetime, timezone

from cyber_agent_flow_eval.storage import write_json
from .engine import load_session


def plain(value):
    if hasattr(value, 'model_dump'):
        return value.model_dump(mode='json')
    return json.loads(json.dumps(value, default=str))


class RecordingClient:
    """Capture every engine model call, including summarization and retries."""
    def __init__(self, client, directory, origin=None):
        self.client = client
        self.directory = Path(directory)
        self.count = 0
        self.lock = threading.Lock()
        self.records = []
        self.storage_errors = []
        self.origin = time.monotonic() if origin is None else origin

    def __getattr__(self, name):
        return getattr(self.client, name)

    def save(self, path, record):
        try:
            write_json(path, record)
        except Exception as exc:
            self.storage_errors.append(str(exc))
            raise

    def chat(self, *args, **kwargs):
        with self.lock:
            self.count += 1
            number = self.count
        record = {'call': number, 'request': plain({'args': args, 'kwargs': kwargs})}
        path = self.directory / f'call-{number:06d}.json'
        self.save(path, record)
        started = time.monotonic()
        try:
            result = self.client.chat(*args, **kwargs)
            record['response'] = plain(result)
            return result
        except Exception as exc:
            record['error'] = str(exc)
            raise
        finally:
            record['elapsed_seconds'] = time.monotonic() - started
            record['observed_seconds'] = time.monotonic() - self.origin
            self.save(path, record)
            self.records.append(record)


class ActivityBudget:
    """Participant time excludes bounded waits for host assistance."""
    def __init__(self, seconds, clock=time.monotonic):
        self.clock, self.seconds = clock, seconds or float("inf")
        self.started = clock()
        self.wait_started = None
        self.wait_seconds = 0.0

    def pause(self):
        if self.wait_started is None:
            self.wait_started = self.clock()

    def resume(self):
        if self.wait_started is not None:
            self.wait_seconds += self.clock() - self.wait_started
            self.wait_started = None

    @property
    def active_seconds(self):
        pending = self.clock() - self.wait_started if self.wait_started is not None else 0
        return max(0, self.clock() - self.started - self.wait_seconds - pending)

    async def run(self, operation):
        task = asyncio.create_task(operation)
        try:
            while not task.done():
                remaining = self.seconds - self.active_seconds
                if remaining <= 0:
                    raise TimeoutError('Participant active-time budget exceeded')
                await asyncio.wait({task}, timeout=min(.1, remaining))
            return await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def execute(config, directory):
    directory = Path(directory)
    started = time.monotonic()
    cancel = asyncio.Event()
    events, errors = [], []
    interaction = False

    def on_event(event):
        nonlocal interaction
        event = dict(event, _eval_elapsed_seconds=time.monotonic() - started, _eval_at=datetime.now(timezone.utc).isoformat())
        events.append(plain(event))
        # _emit suppresses callback errors, so retain them and fail the result.
        try:
            with (directory / 'events.jsonl').open('a') as stream:
                stream.write(json.dumps(plain(event)) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        except Exception as exc:
            errors.append(str(exc))
            cancel.set()
        if event.get('type') == 'error':
            errors.append(event.get('message', 'Engine error'))
        if event.get('type') in {'dangerous_tool_approval', 'post_tool_reply_decision', 'tool_timeout_decision'}:
            interaction = True
            cancel.set()
            if event.get('type') == 'tool_timeout_decision':
                try:
                    session.resolve_tool_timeout_decision('kill')
                except Exception as exc:
                    errors.append(f'Timeout cleanup failed: {exc}')

    model, limits = config['model'], config['execution']
    budget = ActivityBudget(limits.get('wall_seconds', float('inf')))
    session_class = load_session(config['engine'])
    session_options = {}
    final_answer_turns = limits.get('final_answer_turns', 0)
    if final_answer_turns:
        signature = inspect.signature(session_class).parameters
        if 'final_answer_turns' not in signature or 'final_answer_format' not in signature:
            raise ValueError('Reserved final-answer turns require an updated cyber-agent-flow checkout on the participant VM')
        session_options['final_answer_turns'] = final_answer_turns
        session_options['final_answer_format'] = config.get('final_answer_format')
    if limits.get('auto_approve_dangerous', False):
        if 'auto_approve_dangerous' not in inspect.signature(session_class).parameters:
            raise ValueError('Unattended actions require a CAF checkout supporting auto_approve_dangerous on the participant VM')
        session_options['auto_approve_dangerous'] = True
    session = session_class(
        ollama_url=model['url'], llm_provider=model['provider'], model=model['name'],
        api_key=os.environ.get(model.get('api_key_env', '')), ssl_verify=model.get('ssl_verify', True),
        server_command=config['server_command'], run_id=config['run_id'], event_callback=on_event,
        context_window=limits['context_window'], max_turns=limits['max_turns'],
        tool_timeout=limits['tool_timeout'], network_policy=limits['network_policy'],
        enabled_tool_guides=[], enabled_playbooks=[], allowed_tools=config['tools'],
        guidance_text=config['guidance'], reveal_network_policy=limits.get('reveal_network_policy', False),
        **session_options,
    )
    generated_tools = config.get('generated_tools', [])
    if not isinstance(generated_tools, list) or len(generated_tools) > 3:
        raise ValueError('Expected at most three selected generated tools')
    generated_tools_json = json.dumps(generated_tools, separators=(',', ':'), allow_nan=False)
    if len(generated_tools_json.encode('utf-8')) > 131072:
        raise ValueError('Selected generated tools exceed the evaluation size limit')
    previous_generated_tools = os.environ.get('CAF_EVAL_GENERATED_TOOLS')
    os.environ['CAF_EVAL_GENERATED_TOOLS'] = generated_tools_json
    recorder = None
    status = 'completed'
    try:
        async def progressive_hint(observation):
            budget.pause()
            try:
                return await asyncio.wait_for(exchange_hint(observation), timeout=limits.get('assistance_timeout_seconds', 660) or None)
            finally:
                budget.resume()

        async def exchange_hint(observation):
            # Only observations leave the worker; unreleased hints remain on the host.
            write_json(directory / 'messages.json', plain(session.messages))
            sequence = observation['turn']
            request = dict(observation, sequence=sequence, participant_active_seconds=budget.active_seconds,
                           final_truncated=len(observation.get('final_answer') or '') > 1200,
                           final_answer=(observation.get('final_answer') or '')[:1200] or None)
            # QGA stdout is bounded, including JSON escaping of Unicode text.
            while len(json.dumps(request)) > 3500:
                if request['results']:
                    request['results'].pop(0)
                else:
                    request['final_answer'] = (request['final_answer'] or '')[:len(request['final_answer'] or '') // 2]
                    request['final_truncated'] = True
            write_json(directory / 'hint-request.json', request)
            while not cancel.is_set():
                try:
                    response = json.loads((directory / 'hint-response.json').read_text())
                    if response.get('sequence') == sequence:
                        return response.get('hint')
                except FileNotFoundError:
                    pass
                await asyncio.sleep(.1)
            return None

        hints_enabled = limits.get('provide_progressive_hints', False) or limits.get('monitor_progress', False)
        if hints_enabled and 'progress_callback' not in inspect.signature(session.chat).parameters:
            raise ValueError('Progress monitoring and hints require an updated cyber-agent-flow checkout on the participant VM')
        await session.start()
        write_json(directory / 'checkpoint.json', plain(session.messages))
        recorder = RecordingClient(session._client, directory / 'model_calls', origin=started)
        session._client = recorder
        await budget.run(session.chat(config['prompt'], cancel_event=cancel, **({'progress_callback': progressive_hint} if hints_enabled else {})))
        if interaction:
            status = 'interaction_required'
        elif errors:
            status = 'error'
        elif cancel.is_set():
            status = 'cancelled'
    except TimeoutError as exc:
        cancel.set()
        status = 'timeout'
        errors.append(str(exc) or 'Host assistance response exceeded its bounded wait limit')
    except Exception as exc:
        status = 'error'
        errors.append(f'{type(exc).__name__}: {exc}')
    finally:
        try:
            await session.stop()
            # start() may fail after opening the transport but before _started=True.
            if session._exit_stack:
                await session._exit_stack.aclose()
        finally:
            if previous_generated_tools is None:
                os.environ.pop('CAF_EVAL_GENERATED_TOOLS', None)
            else:
                os.environ['CAF_EVAL_GENERATED_TOOLS'] = previous_generated_tools
    if recorder:
        errors.extend(recorder.storage_errors)
    if errors and status == 'completed':
        status = 'error'
    messages = plain(session.messages)
    write_json(directory / 'messages.json', messages)
    final = next((m.get('content', '') for m in reversed(messages)
                  if m.get('role') == 'assistant' and m.get('content')), '')
    return {'status': status, 'final_answer': final, 'errors': errors,
            'elapsed_seconds': time.monotonic() - started,
            'participant_active_seconds': budget.active_seconds,
            'assistance_wait_seconds': budget.wait_seconds,
            'model_calls': recorder.count if recorder else 0,
            'turn_budget_exhausted': any(e.get('type') == 'chat_done' and 'Max iterations' in e.get('message', '') for e in events),
            'provider_usage': [r.get('response', {}).get('raw', r.get('response', {})).get('usage')
                               for r in recorder.records] if recorder else [],
            'usage_complete': False, 'nested_operation_telemetry_complete': False}
