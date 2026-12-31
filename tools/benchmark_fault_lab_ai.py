"""Evaluate local Ollama on blind fault-lab observations."""

import argparse
import http.client
import json
import math
import sys
from collections import defaultdict
from pathlib import Path
from time import perf_counter
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from .fault_lab_mcp import project_request
    from .score_fault_lab import jsonl, label, rate, services, unique_object
else:
    from fault_lab_mcp import project_request
    from score_fault_lab import jsonl, label, rate, services, unique_object


MODEL = "qwen2.5:3b"
METHODS = ("ollama_qwen2.5_3b_blind", "ollama_qwen2.5_3b_with_agent_rca")
CONTEXT_TOKENS = 8192
OUTPUT_TOKENS = 256
SEED = 42
INSTRUCTIONS = (
    'Identify the causal services for abnormal errors or latency, if any. '
    'Use only the supplied observations. Compare route and span metrics, favor self time '
    'over inclusive time, and distinguish a failing dependency from an upstream symptom. '
    'Cache misses can cause downstream work. Optional agent_rca rank groups are an advisory '
    'signal (first group is strongest); null means unavailable. '
    'Return only a JSON object {"services":[...]} with the exact observed service names '
    'jointly responsible. Use [] when no cause is supported. Select multiple services only '
    'when the observations support distinct simultaneous causes. '
    'Timing summaries are [sample count, minimum, median, p95] in milliseconds.'
)


def timing(values):
    values = sorted(values)
    middle = len(values) // 2
    median = values[middle] if len(values) % 2 else values[middle - 1] / 2 + values[middle] / 2
    return [len(values), values[0], round(median, 3), values[math.ceil(len(values) * .95) - 1]]


def summarize(samples, error_key, fields):
    summary = {"n": len(samples), "errors": sum(sample[error_key] for sample in samples)}
    for field in fields:
        values = [sample[field] for sample in samples if field in sample]
        if values:
            summary[field] = timing(values)
    return summary


def load_cases(path):
    cases = {}
    for where, row in jsonl(path):
        case_id = label(row.get("case_id"), f"{where}.case_id")
        if case_id in cases or not isinstance(row.get("requests"), list):
            raise ValueError(f"{where}: duplicate case_id or invalid requests array")
        routes = defaultdict(list)
        names = set()
        for raw in row["requests"]:
            request = project_request(raw, where)
            request["error"] = request["outcome"] == "error"
            if "cache_hit" in raw:
                if type(raw["cache_hit"]) is not bool:
                    raise ValueError(f"{where}.cache_hit: expected a boolean")
                request["cache_hit"] = raw["cache_hit"]
            routes[request["route"]].append(request)
            names.update(span["service"] for span in request["spans"])
        evidence = {}
        for route, requests in routes.items():
            spans = defaultdict(list)
            cache = defaultdict(list)
            for request in requests:
                for span in request["spans"]:
                    spans[span["service"]].append(span)
                if "cache_hit" in request:
                    cache["hits" if request["cache_hit"] else "misses"].append(request)
            evidence[route] = {
                **summarize(requests, "error", ("duration_ms",)),
                "services": {
                    name: summarize(samples, "error", ("duration_ms", "self_ms"))
                    for name, samples in spans.items()
                },
            }
            if cache:
                evidence[route]["cache"] = {
                    key: summarize(samples, "error", ("duration_ms",))
                    for key, samples in cache.items()
                }
        cases[case_id] = (evidence, names)
    if not cases:
        raise ValueError("cases must contain at least one case")
    return cases


def load_ranks(path, cases):
    ranks = {}
    if path is None:
        return ranks
    for where, row in jsonl(path):
        if row.get("method") != "agent_rca":
            continue
        case_id = label(row.get("case_id"), f"{where}.case_id")
        if case_id not in cases or case_id in ranks:
            raise ValueError(f"{where}: unknown or duplicate agent_rca case")
        groups = row.get("ranked_services")
        if not isinstance(groups, list):
            raise ValueError(f"{where}: expected an array of rank groups")
        seen = set()
        for group in groups:
            names = services(group, where)
            if not names or seen & names or names - cases[case_id][1]:
                raise ValueError(f"{where}: empty rank, repeated service or service absent from observations")
            seen.update(names)
        ranks[case_id] = [sorted(group) for group in groups]
    return ranks


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def local_endpoint(base_url):
    parsed = urlsplit(base_url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.username is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Ollama URL must be an HTTP loopback IP and optional port")
    host = "[::1]" if parsed.hostname == "::1" else parsed.hostname
    port = 11434 if parsed.port is None else parsed.port
    if port == 0:
        raise ValueError("Ollama port must be positive")
    return f"http://{host}:{port}/api/generate"


def ollama_request(endpoint, payload, timeout):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(
        endpoint, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with opener.open(request, timeout=timeout) as response:
        return json.loads(response.read(), object_pairs_hook=unique_object)


def prompt_for(evidence, ranks):
    data = json.dumps(
        {"observations": evidence, "agent_rca_ranks": ranks},
        sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).replace("<", "\\u003c")
    return (
        f"<|im_start|>system\n{INSTRUCTIONS}<|im_end|>\n"
        f"<|im_start|>user\n{data}<|im_end|>\n<|im_start|>assistant\n"
    )


def evaluate(endpoint, timeout, case_id, method, evidence, names, ranks):
    prompt = prompt_for(evidence, ranks)
    # Qwen's byte-level tokenizer cannot emit more tokens than the raw prompt
    # has bytes, plus tokenizer-added tokens. Reserve a small margin for those.
    prompt_bytes = len(prompt.encode("utf-8"))
    budget = CONTEXT_TOKENS - OUTPUT_TOKENS
    diagnostic = {
        "case_id": case_id, "method": method, "ranks_supplied": ranks is not None,
        "prompt_bytes": prompt_bytes, "prompt_token_budget": budget,
        "prompt_truncation_check": "preflight_rejected",
        "elapsed_ms": 0, "external_calls": 0,
    }
    if prompt_bytes + 32 >= budget:
        diagnostic["status"] = "prompt_too_large"
        return None, diagnostic
    diagnostic["prompt_truncation_check"] = "preflight_passed"
    payload = {
        "model": MODEL, "prompt": prompt, "stream": False, "raw": True,
        "format": {
            "type": "object", "required": ["services"], "additionalProperties": False,
            "properties": {"services": {"type": "array", "items": {"type": "string"}}},
        },
        "options": {
            "temperature": 0, "seed": SEED, "num_ctx": CONTEXT_TOKENS,
            "num_predict": OUTPUT_TOKENS,
        },
    }
    start = perf_counter()
    diagnostic["external_calls"] = 1
    try:
        response = ollama_request(endpoint, payload, timeout)
    except (OSError, URLError, http.client.HTTPException) as error:
        diagnostic.update(status="request_failed", error=str(error))
        return None, diagnostic
    except ValueError as error:
        diagnostic.update(status="invalid_response", error=str(error))
        return None, diagnostic
    finally:
        diagnostic["elapsed_ms"] = (perf_counter() - start) * 1000
    try:
        if not isinstance(response, dict):
            raise ValueError("expected an Ollama response object")
        for field, key in (("prompt_eval_count", "input_tokens"), ("eval_count", "output_tokens")):
            value = response.get(field)
            if type(value) is int and value >= 0:
                diagnostic[key] = value
        input_tokens = diagnostic.get("input_tokens")
        if input_tokens is None or input_tokens == 0:
            diagnostic["prompt_truncation_check"] = "token_count_unavailable"
            raise ValueError("missing positive prompt_eval_count")
        if input_tokens >= budget:
            diagnostic.update(status="prompt_budget_exceeded", prompt_truncation_check="token_budget_exceeded")
            return None, diagnostic
        diagnostic["prompt_truncation_check"] = "within_budget"
        if response.get("done") is not True or response.get("done_reason") != "stop":
            raise ValueError("generation did not complete with done_reason=stop")
        if not isinstance(response.get("response"), str):
            raise ValueError("expected string response content")
        answer = json.loads(response["response"], object_pairs_hook=unique_object)
        if not isinstance(answer, dict) or answer.keys() != {"services"}:
            raise ValueError("expected exactly the services key")
        selected = services(answer["services"], "model response")
        if selected - names:
            raise ValueError("model selected a service absent from the observations")
    except ValueError as error:
        diagnostic.update(status="invalid_response", error=str(error))
        return None, diagnostic
    diagnostic["status"] = "ok"
    prediction = {
        key: diagnostic[key] for key in
        ("case_id", "method", "elapsed_ms", "input_tokens", "output_tokens", "external_calls")
        if key in diagnostic
    }
    prediction.update(ranked_services=[sorted(selected)] if selected else [], confirmed_services=[])
    return prediction, diagnostic


def run(cases, ranks, endpoint, timeout, output_dir):
    output_dir.mkdir(parents=True, exist_ok=False)
    succeeded = dict.fromkeys(METHODS, 0)
    pairs = 0
    with (
        (output_dir / "predictions.jsonl").open("w", encoding="utf-8") as predictions,
        (output_dir / "diagnostics.jsonl").open("w", encoding="utf-8") as diagnostics,
    ):
        for case_id, (evidence, names) in cases.items():
            pair_successes = 0
            for method, hints in zip(METHODS, (None, ranks.get(case_id))):
                prediction, diagnostic = evaluate(endpoint, timeout, case_id, method, evidence, names, hints)
                print(json.dumps(diagnostic), file=diagnostics, flush=True)
                if prediction is not None:
                    print(json.dumps(prediction), file=predictions, flush=True)
                    succeeded[method] += 1
                    pair_successes += 1
            pairs += pair_successes == len(METHODS)
    summary = {
        "model": MODEL, "temperature": 0, "seed": SEED, "case_count": len(cases),
        "agent_rca_rank_coverage": rate(len(ranks), len(cases)),
        "paired_coverage": rate(pairs, len(cases)),
        "methods": {
            method: {"coverage": rate(count, len(cases)), "failures": len(cases) - count}
            for method, count in succeeded.items()
        },
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--predictions", type=Path, help="Optional JSONL containing agent_rca ranks")
    parser.add_argument("--output-dir", type=Path, required=True, help="New directory for results")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    parser.add_argument("--timeout", type=float, default=120, help="Per-call HTTP timeout in seconds")
    args = parser.parse_args(argv)
    try:
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        endpoint = local_endpoint(args.ollama_url)
        cases = load_cases(args.cases)
        ranks = load_ranks(args.predictions, cases)
        print(json.dumps(run(cases, ranks, endpoint, args.timeout, args.output_dir), indent=2))
    except (ValueError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
