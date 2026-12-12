"""Offline response generator for sampler tests."""
import copy
import json
import threading
from deepseek_client import Budget, exact_usage, estimate_cost


class MockDeepSeekClient:
    """Scripted offline responses. A callable can depend on messages and rollout ID."""
    def __init__(self, script=None, budget=None):
        self.script = script
        self.budget = budget or Budget()
        self.requests = []
        self.lock = threading.Lock()

    def complete(self, messages, *, temperature=None, rollout_id=None):
        self.budget.check()
        with self.lock:
            self.requests.append(copy.deepcopy(messages))
            index = len(self.requests) - 1
        response = self.script(messages, rollout_id) if callable(self.script) else (
            copy.deepcopy(self.script[index]) if self.script else mock_response("printf 'offline fixture\\n'"))
        usage = exact_usage(response)
        cost = estimate_cost(usage, "deepseek-flash", "off_peak")
        self.budget.record(usage, cost)
        return {"response": response, "usage": usage, "api_latency_ms": 1.0,
                "pricing_tier": "off_peak", "estimated_cost_usd": cost, "requested_at": "2026-12-10T12:00:00+00:00"}


def mock_response(*commands, tokens=12, model="deepseek-flash"):
    message = {"role": "assistant", "content": "" if commands else "Done.", "reasoning_content": "Mock reasoning."}
    if commands:
        message["tool_calls"] = [{"id": f"call_{i}", "type": "function", "function": {
            "name": "bash", "arguments": json.dumps({"command": c})}} for i, c in enumerate(commands)]
    return {"model": model, "system_fingerprint": "offline-fixture", "choices": [{"message": message,
        "finish_reason": "tool_calls" if commands else "stop"}], "usage": {"prompt_tokens": 100,
        "completion_tokens": tokens, "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20,
        "completion_tokens_details": {"reasoning_tokens": min(4, tokens)}}}
