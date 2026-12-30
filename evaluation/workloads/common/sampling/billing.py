"""Reconcile both rollout contracts. Old attempts retain their own request limit."""
from collections import Counter
from math import fsum
import re

from evaluation.workloads.common.sampling import agent_provider as epcc, flash
from evaluation.workloads.common.sampling.model_client import LIMITS
from evaluation.workloads.common.sampling.request_queue import HTTP_CONCURRENCY, TRANSPORT, transient_failure
from evaluation.workloads.runner.events import check, identity
from evaluation.workloads.common.sampling.provenance import charge, close

MODEL = epcc.DEFAULT_MODEL
SHELL = dict(max_completion_tokens=epcc.SHELL_OUTPUT, decision_format="shell-v1")
THROTTLE = ("http_concurrency", "rpm", "tpm", "limits_sha256")


def contract(row):
    config = {k: row[k] for k in SHELL if k in row}
    check(config in ({}, SHELL) and row["models"] == [MODEL]
          and row["price_id"] == identity(epcc.PRICING) and row["tokens"] == row["usd"] == 0,
          "wrong provider, format, output ceiling or price")
    # The early failed attempts have no queue fields. Their costs still
    # count, but they cannot certify a successful four-slot run.
    if any(k in row for k in THROTTLE):
        check(config == SHELL and type(row.get("http_concurrency")) is int
              and row["http_concurrency"] == HTTP_CONCURRENCY
              and all(row.get(k) in (None, "") for k in THROTTLE[1:]),
              "unexpected request queue settings")
        config.update(http_concurrency=HTTP_CONCURRENCY)
    return config


def queue_attempt(group, batch, schedule, *, legacy=False, unmetered=False):
    """Reconstruct the live queue in journal order, including out-of-order completions."""
    native = batch[0].get("configuration", {}).get("response_format") == "tool_calls"
    group.update({k: batch[0].get(k) for k in THROTTLE})
    active, retry, issued = {}, {}, set()
    review = {}
    reviewed = review_ns = 0
    stopped = False
    previous = resume = peak = queued = backoff = 0
    for row in batch[1:]:
        if row["event"] == "resume":
            check(review and not active and not stopped and row["reservations"] == sorted(review)
                  and type(row["reviewed_ns"]) is int and row["reviewed_ns"] >= previous,
                  "invalid Flash receipt review")
            reviewed += len(review)
            review_ns += row["reviewed_ns"] - previous
            previous = row["reviewed_ns"]
            for rejected in review.values():
                retry[rejected["request_id"]] = rejected
            review.clear()
            continue
        if row["event"] == "reserve":
            check(not stopped and not review and type(row["inflight"]) is int and row["inflight"] == len(active)+1
                  and type(row["attempt"]) is int and 1 <= row["attempt"] <= 5
                  and type(row["queued_ns"]) is int and row["queued_ns"] >= 0
                  and type(row["started_ns"]) is int and row["started_ns"] >= max(previous, resume),
                  "concurrent request or queue delay violation")
            key = row["request_id"]
            prior = retry.pop(key, None)
            if prior:
                check(row["attempt"] == prior["attempt"] + 1 and all(
                    row[k] == prior[k] for k in ("prompt_sha256", "tokens", "model", "api", "timeout_s"))
                    and row.get("body_sha256") == prior.get("body_sha256"),
                    "changed retry")
            else:
                check(key not in issued and row["attempt"] == 1, "reissued decision")
                issued.add(key)
            queued += row["queued_ns"]
            previous = row["started_ns"]
            active[row["index"]] = row
            peak = max(peak, len(active))
            continue

        current = active.pop(row["reservation"])
        check(type(row.get("http_peak")) is int and row["http_peak"] == peak
              and type(row["finished_ns"]) is int and row["finished_ns"] >= previous,
              "invalid request interval or peak")
        previous = row["finished_ns"]
        if row["event"] == "unknown":
            pause = row["retry_after_ns"]
            check(type(pause) is int and pause >= 0 and row["error"], "missing failure reason or delay")
            if row.get("review_required"):
                check(group["decision_format"] == flash.FORMAT and not stopped and not pause
                      and current["decision_attempt"] < flash.MAX_ATTEMPTS
                      and flash.reviewable(row, legacy=legacy, native=native),
                      "invalid Flash review request")
                review[row["reservation"]] = current
            elif pause:
                check(not stopped and current["attempt"] < 5 and transient_failure(row),
                      "retry of a non-transient failure")
                retry[current["request_id"]] = current
                # Siblings may return while the queue is paused. A shorter
                # Retry-After must not shorten or double-count that pause.
                until = previous + pause
                backoff += max(0, until - max(previous, resume))
                resume = max(resume, until)
            else:
                stopped = True
        elif group.get("limit") is not None and row["completion_tokens"] > group["limit"]:
            stopped = True

    group.update(queued_ns=queued, backoff_ns=backoff, retries=group["provider_attempts"]-len(issued),
                 stopped=int(bool(active or stopped or retry or review or (not issued and not unmetered))))
    if group.get("decision_format") == flash.FORMAT:
        group.update(reviewed=reviewed, review_ns=review_ns)
    if issued:
        # A crash without a settlement leaves a debit. It does not prove the
        # HTTP request continued past the recorded attempt and VM teardown.
        schedule.append((batch[1]["started_ns"], max(previous, resume)))


def check_schedule(schedule):
    """No two graph attempts can own the queue or its outstanding pause together."""
    previous = 0
    for start, end in sorted(schedule):
        check(previous <= start <= end, "overlapping graph attempts")
        previous = end


def reconcile(label, entries, seen, *, quarantine_overflow=False, schedule=None):
    """Check each reservation and settlement before aggregating. Never refund a lost response."""
    check(entries[0] == dict(event="initial", graph=label, tokens=0, usd=0.), "wrong ledger origin")
    groups, over = [], []
    pending = {}
    total = tokens = 0
    for i, row in enumerate(entries[1:], 1):
        check(row["index"] == i and row["graph"] == label and type(row["tokens"]) is int, "ledger order")
        event = row["event"]
        if event == "catalog":
            cfg = contract(row)
            limit = cfg.get("max_completion_tokens", epcc.MAX_OUTPUT)
            pending.clear()
            groups.append(dict(graph=label, attempt=len(groups)+1, limit=limit, max_inflight=0,
                               decision_format=cfg.get("decision_format", "json"), start=i, over_limit=0))
            continue
        check(groups and event in ("reserve", "unknown", "receipt"), "missing catalog or unexpected event")
        total += row["usd"]
        tokens += row["tokens"]
        check(0 <= total <= LIMITS["max_cost_usd"] and 0 <= tokens <= LIMITS["max_total_tokens"],
              "budget breach during sampling")
        if event == "reserve":
            rates = epcc.RATES[MODEL]
            inp = row["tokens"] - limit
            reserved = (max(rates[0], rates[3])*inp + rates[1]*limit) / 1e6
            check(row["model"] == MODEL and row["api"] == "responses" and row["timeout_s"] > 0
                  and 512 < inp and row["tokens"] <= 128000 and close(row["usd"], reserved), "wrong debit")
            pending[i] = row
            groups[-1]["max_inflight"] = max(groups[-1]["max_inflight"], len(pending))
            check(len(pending) <= HTTP_CONCURRENCY, "too many outstanding requests")
            continue
        debit = pending.pop(row["reservation"], None)
        check(debit is not None, "unmatched or duplicate settlement")
        if event == "unknown":
            check(not row["usd"] and not row["tokens"], "refund without receipt")
            continue
        rid = row["provider_request_sha256"]
        check(rid not in seen and re.fullmatch("[a-f0-9]{64}", rid)
              and all(row[k] == debit[k] for k in ("model", "api", "prompt_sha256", "request_id")),
              "reused or mismatched response")
        seen.add(rid)
        inp, out, hit, write = (row[k] for k in ("prompt_tokens", "completion_tokens",
                                                "cache_hit_tokens", "cache_write_tokens"))
        check(all(type(n) is int and n >= 0 for n in (inp, out, hit, write)) and inp and out and hit + write <= inp
              and close(epcc._price(MODEL, inp, out, hit, write), row["cost_usd"])
              and row["tokens"] + debit["tokens"] == inp + out
              and close(row["usd"] + debit["usd"], row["cost_usd"]), "invalid receipt amount")
        if out > limit:
            check(quarantine_overflow, "completion token limit exceeded in " + label)
            groups[-1]["over_limit"] += 1
            over.append(dict(graph=label, attempt=len(groups), request_id=row["request_id"],
                             reservation=row["reservation"], prompt_tokens=inp, completion_tokens=out,
                             limit=limit, reserved_usd=round(debit["usd"], 12), usage_usd=round(row["cost_usd"], 12)))
        else:
            check(row["tokens"] <= 0 and row["usd"] <= 0
                  and ("http_concurrency" not in cfg or inp <= debit["tokens"] - limit),
                  "usage above reservation")
            if not cfg:
                charge(row)

    check(groups, "empty request ledger")
    intervals = []
    for j, group in enumerate(groups):
        end = groups[j+1]["start"] if j+1 < len(groups) else len(entries)
        batch = entries[group["start"]:end]
        group.update(amounts(batch))
        unknown = [e for e in batch if e["event"] == "unknown"]
        codes = Counter(e["status"] for e in unknown)
        reasons = Counter(e["error"] for e in unknown)
        # A sibling closing its socket after a fatal response is not a network failure.
        cancelled = reasons["CancelledError"]
        check(cancelled == sum(e["status"] is None and e["error"] == "CancelledError" for e in unknown),
              "unexpected status on cancelled request")
        group.update(unknown=len(unknown), unknown_transport=codes[None]-cancelled, unknown_cancelled=cancelled,
                     unknown_http200=codes[200], unknown_http400=codes[400], unknown_http429=codes[429],
                     unknown_messages=reasons["unexpected message count"],
                     unknown_header=reasons["invalid shell header"], unknown_body=reasons["invalid shell body"])
        group["inflight"] = group["provider_unknown"] - group["unknown"]
        if "http_concurrency" in batch[0]:
            queue_attempt(group, batch, intervals)
    check_schedule(intervals)
    if schedule is not None:
        schedule.extend(intervals)
    return groups, over


def amounts(entries):
    receipts = [e for e in entries if e["event"] == "receipt"]
    reserves = [e for e in entries if e["event"] == "reserve"]
    usage = fsum(row["cost_usd"] for row in receipts)
    cost = fsum(row["usd"] for row in entries)
    return dict(provider_attempts=len(reserves), provider_receipts=len(receipts),
                provider_unknown=len(reserves)-len(receipts), budget_tokens=sum(e["tokens"] for e in entries),
                prompt_tokens=sum(e["prompt_tokens"] for e in receipts),
                completion_tokens=sum(e["completion_tokens"] for e in receipts),
                reserved_usd=round(fsum(e["usd"] for e in reserves), 12), usage_usd=round(usage, 12),
                held_usd=round(cost-usage, 12), estimated_usd=round(cost, 12))


def _flash_error(debit, row):
    """Keep rejected usage separate from verified tokens. Do not export arbitrary provider strings."""
    shape = row.get("response_shape", {})
    request = debit["request_id"]
    issue, finish = shape.get("json_issue"), shape.get("finish_reason")
    detail = dict(request_id=request if re.fullmatch(r"(?:probe|[a-z0-9]+-[1-9][0-9]*)", request) else None,
                  json_issue=issue if issue in (*flash.JSON_ISSUES, "envelope") else None,
                  finish_reason=finish if finish in ("stop", "length", "content_filter", "tool_calls",
                                                      "function_call") else None)
    for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
        value = shape.get(key)
        detail["reported_" + key] = value if type(value) is int and value >= 0 else None
    for key in ("model_matches", "thinking_matches", "effort_matches", "reasoning_observed"):
        if type(shape.get(key)) is bool:
            detail[key] = int(shape[key])
    if shape.get("suffix_kind") in ("json", "tag", "fence", "escaped_newline", "punctuation", "space", "other"):
        detail["suffix_kind"] = shape["suffix_kind"]
        if type(shape.get("suffix_chars")) is int and shape["suffix_chars"] >= 0:
            detail["suffix_chars"] = shape["suffix_chars"]
        if type(shape.get("repeats")) is bool:
            detail["repeats"] = int(shape["repeats"])
    if shape.get("action_issue") in flash.ACTION_ISSUES:
        detail["action_issue"] = shape["action_issue"]
    if issue == "syntax" and shape.get("json_expected") in (*flash.JSON_EXPECTED.values(), "other"):
        detail["json_expected"] = shape["json_expected"]
        if shape.get("json_marker") in (*flash.JSON_MARKERS.values(), "other"):
            detail["json_marker"] = shape["json_marker"]
        if type(shape.get("before_first_value")) is bool:
            detail["before_first_value"] = int(shape["before_first_value"])
        for key in ("json_offset", "content_chars"):
            if type(shape.get(key)) is int and shape[key] >= 0:
                detail[key] = shape[key]
    if row.get("review_required"):
        detail["review_required"] = 1
    return detail


def queue_errors(entries, groups):
    """Expose failed dispatches of the current queue without prompts or provider text."""
    reasons = TRANSPORT | {"CancelledError", "invalid shell header", "invalid shell body",
                           "invalid_request", "rate_limit", "authentication", "quota", "billing", "http_error",
                           "incomplete answer", "unverified model or request", "invalid token receipt",
                           "invalid message", "credential echo", "unverified thinking mode", "invalid decision",
                           "conflicting thinking settings",
                           "invalid probe", "unexpected command", "invalid persistent shell decision"}
    decisions = Counter()
    cumulative = {}
    for group, following in zip(groups, [*groups[1:], None], strict=True):
        if not group.get("http_concurrency"):
            continue
        end = following["start"] if following else len(entries)
        for row in entries[group["start"]:end]:
            if group["decision_format"] == flash.FORMAT and row["event"] == "reserve":
                decisions[row["request_id"]] += 1
                cumulative[row["index"]] = decisions[row["request_id"]]
            if row["event"] != "unknown":
                continue
            debit = entries[row["reservation"]]
            if group["decision_format"] == flash.FORMAT:
                yield dict(graph=group["graph"], attempt=group["attempt"], reservation=debit["index"],
                           dispatch=debit["attempt"], decision_attempt=cumulative[debit["index"]], status=row["status"],
                           reason=row["error"] if row["error"] in reasons | {"JSONDecodeError"} else "other",
                           elapsed_ns=row["finished_ns"] - debit["started_ns"], retry_after_ns=row["retry_after_ns"],
                           **_flash_error(debit, row))
                continue
            yield dict(graph=group["graph"], attempt=group["attempt"], reservation=debit["index"],
                       dispatch=debit["attempt"], status=row["status"],
                       reason=row["error"] if row["error"] in reasons else "other",
                       canonical_bytes=debit["tokens"] - group["limit"] - 512,
                       elapsed_ns=row["finished_ns"] - debit["started_ns"],
                       retry_after_ns=row["retry_after_ns"], held_usd=round(debit["usd"], 12))


def graph_costs(graph, entries, groups):
    """Only the last catalog can supply decisions, while all catalogs consume budget."""
    group = groups[-1]
    config = dict(epcc.branch_config(MODEL), http_concurrency=HTTP_CONCURRENCY)
    config.update(contract(entries[group["start"]]))
    usage = amounts(entries)
    meta = [t["inference"] for turns in graph["turns"].values() for t in turns]
    last = [{k: row[k] for k in epcc.META_KEYS} for row in entries[group["start"]:] if row["event"] == "receipt"]
    check(config == graph["provider"] and len(last) == len(meta) > 0
          and Counter(map(identity, last)) == Counter(map(identity, meta))
          and usage["budget_tokens"] == graph["tokens"] and close(usage["estimated_usd"], graph["estimated_usd"]),
          "graph and cumulative ledger differ")
    return dict(models=MODEL, decisions=len(meta), catalogs=len(groups), limit=group["limit"],
                decision_format=group["decision_format"], over_limit=group["over_limit"], **usage)


def _local_catalog():
    """Describe the pinned client. No provider price lookup or model invocation occurred."""
    config = flash.config(native=True)
    return dict(event="catalog", metering="reuse-only", models=[epcc.BRANCH_MODEL],
                configuration=config, price_id=config["price_id"], http_concurrency=HTTP_CONCURRENCY,
                review_policy=flash.AUTO_REVIEW)


def record_unmetered_tv(provider):
    """Journal a local attempt before verifying four previously chosen submissions."""
    check(provider.graph.endswith("-rollout-tvcache") and provider.flash and provider.native
          and provider.cfg == flash.config(native=True) and provider.available is None
          and not provider.dispatches and provider.tokens == provider.cost == 0,
          "expected a fresh Flash TVCache client")
    provider._account(_local_catalog())


def is_unmetered_tv(graph):
    """Only a complete shared TVCache graph without any supplement can have zero receipts."""
    turns, sources = graph.get("turns", {}), graph.get("sources", [])
    if not (graph.get("schedule") in flash.FOUR_WAY and graph.get("strategy") == "rollout-tvcache"
            and graph.get("protocol") == flash.PROTOCOL and graph.get("native") is True
            and graph.get("origin") == flash.ORIGIN and graph.get("requests") == []
            and not graph.get("supplements") and graph.get("tokens") == graph.get("estimated_usd") == 0
            and len(sources) == len(set(sources)) == 4 and set(turns) == {"t0", "t1", "t2", "t3"}):
        return False
    for i, source in enumerate(sources):
        path = turns[f"t{i}"]
        if (len(path) < 2 or path[-1]["role"] != "submit"
                or any("inference" in t or t.get("reuse", {}).get("source") != source
                       or t["reuse"].get("index") != j for j, t in enumerate(path))):
            return False
    return True


def flash_usage(entries, *, unmetered=False):
    receipts = [row for row in entries if row["event"] == "receipt"]
    calls = sum(row["event"] == "reserve" for row in entries)
    reasoning = [r["reasoning_tokens"] for r in receipts if r["reasoning_tokens"] is not None]
    return dict(provider_attempts=calls, provider_receipts=len(receipts), provider_unknown=calls-len(receipts),
                verified_tokens=sum(r["tokens"] for r in receipts),
                prompt_tokens=sum(r["prompt_tokens"] for r in receipts),
                completion_tokens=sum(r["completion_tokens"] for r in receipts),
                cache_hit_tokens=sum(r["cache_hit_tokens"] for r in receipts),
                reasoning_tokens=sum(reasoning) if reasoning else None, reasoning_receipts=len(reasoning),
                effort_confirmed=sum(r["effort_observed"] == flash.EFFORT for r in receipts),
                estimated_usd=round(fsum(r["cost_usd"] for r in receipts), 12) if receipts or unmetered else None)


def flash_ledger(label, entries, seen, schedule, row, errors, *, archived=None):
    """Audit each request against its pinned profile. No reservations or token ceilings."""
    check(entries[0] == dict(event="initial", graph=label, tokens=0, usd=0.), "wrong Flash ledger origin")
    native = row.get("response_format") == "tool_calls"
    policy = flash.review_policy(label, row.get("scope"), native=native)
    check(not policy or archived is None, "automatic review for an archived Flash client")
    groups, active, history, settled = [], {}, {}, set()
    # A failed VM startup can leave an earlier local catalog. The failed
    # attempt audit binds each to its own receipt. Never mix this journal
    # with online catalog entries, reservations or settlements.
    unmetered = any("metering" in e for e in entries)
    if unmetered:
        check(native and archived is None and row.get("native") is True
              and row.get("schedule") in flash.FOUR_WAY and row.get("protocol") == flash.PROTOCOL
              and row.get("strategy") == "rollout-tvcache" and label == f'{row["task"]}-rollout-tvcache'
              and all(e == dict(_local_catalog(), graph=label, index=i, tokens=0, usd=0.)
                      for i, e in enumerate(entries[1:], 1)), "invalid reuse-only Flash journal")
    for i, item in enumerate(entries[1:], 1):
        check(item["index"] == i and item["graph"] == label and type(item["tokens"]) is int,
              "Flash journal order")
        kind = item["event"]
        if kind in ("catalog", "resume"):
            check(item.get("review_policy") == policy, "wrong Flash review policy")
        if kind != "receipt":
            check(item["tokens"] == 0 and item["usd"] == 0, "unexpected Flash charge")
        if kind == "catalog":
            check(not active and item["configuration"] == flash.config(archived=archived, native=native)
                  and item["models"] == [epcc.BRANCH_MODEL]
                  and item["http_concurrency"] == HTTP_CONCURRENCY and item["price_id"] == identity(epcc.BRANCH_PRICING),
                  "wrong Flash catalog")
            groups.append(dict(graph=label, attempt=len(groups)+1, start=i, max_inflight=0, decision_format=flash.FORMAT))
            continue
        check(groups and kind in ("reserve", "receipt", "unknown", "resume"), "unexpected Flash event")
        if kind == "resume":
            check(not active and archived in (None, flash.TEXT_TURNS) and label != "probe", "unexpected Flash review")
            if "reviewed_sha256" in item or (not archived and ("-rollout-" in label or label == "maven-check")):
                check(item.get("reviewed_sha256") == identity(entries[:i]), "changed reviewed Flash journal")
            continue
        if kind == "reserve":
            check(item["model"] == epcc.BRANCH_MODEL and item["api"] == flash.ENDPOINT
                  and item["timeout_s"] == flash.TIMEOUT and len(active) < HTTP_CONCURRENCY
                  and all(re.fullmatch("[a-f0-9]{64}", item[k]) for k in ("prompt_sha256", "body_sha256")),
                  "wrong Flash dispatch")
            attempt = flash.count_dispatch(history, item)
            check(item["request_id"] not in settled and
                  item.get("decision_attempt", attempt if archived else None) == attempt,
                  "wrong cumulative Flash attempt or repeated receipt")
            active[i] = item
            groups[-1]["max_inflight"] = max(len(active), groups[-1]["max_inflight"])
            continue
        debit = active.pop(item["reservation"], None)
        check(debit, "unmatched Flash settlement")
        if kind == "unknown":
            check(not item["retry_after_ns"] or history[debit["request_id"]][1] < flash.MAX_ATTEMPTS,
                  "retry after fifth Flash dispatch")
            continue
        meta = flash.metadata(item)
        flash.check_meta(meta)
        rid = meta["provider_request_sha256"]
        check(rid not in seen and all(debit[k] == item[k] for k in
              ("model", "api", "request_id", "prompt_sha256", "body_sha256"))
              and item["tokens"] == meta["prompt_tokens"] + meta["completion_tokens"]
              and item["usd"] == meta["cost_usd"], "reused or mismatched Flash receipt")
        seen.add(rid)
        settled.add(debit["request_id"])
    check(groups and not active, "missing Flash settlement or catalog")
    for g, following in zip(groups, [*groups[1:], None], strict=True):
        batch = entries[g["start"]:following["start"] if following else None]
        g.update(flash_usage(batch, unmetered=unmetered))
        # The original independent check recorded a stop for zero reasoning tokens.
        legacy = archived is not None or (label == "client-check" and any(
            e["event"] == "resume" and "reviewed_sha256" not in e for e in batch))
        queue_attempt(g, batch, schedule, legacy=legacy, unmetered=unmetered)
    errors.extend(queue_errors(entries, groups))
    row.update(flash_usage(entries, unmetered=unmetered), max_inflight=max(g["max_inflight"] for g in groups))
    row.update({k: sum(g[k] for g in groups) for k in ("queued_ns", "backoff_ns", "retries", "reviewed", "review_ns")})
    row["resumed_requests"] = row["provider_attempts"] - len(history) - row["retries"]
    return groups


def flash_costs(graph, entries, groups, *, archived=None):
    unmetered = is_unmetered_tv(graph)
    shared = (graph.get("schedule") in flash.FOUR_WAY and graph.get("native") is True
              and (graph.get("strategy") in ("rollout-patr", "rollout-tvcache")
                   or graph["schedule"] == flash.DESIGNED and graph["strategy"] == "rollout-bpo"))
    turns = [t for seq in graph["turns"].values() for t in seq]
    check(all(("inference" in t) != ("reuse" in t) and (shared or "reuse" not in t) for t in turns),
          "invalid Flash decision origin")
    check(unmetered == (entries[-1].get("metering") == "reuse-only"),
          "reuse-only journal requires a four-path TVCache graph without supplements")
    usage = flash_usage(entries, unmetered=unmetered)
    meta = [t["inference"] for t in turns if "inference" in t]
    receipts = [flash.metadata(e) for e in entries[groups[-1]["start"]:] if e["event"] == "receipt"]
    check(graph["provider"] == flash.config(archived=archived, native=graph.get("native", False))
          and graph["origin"] == flash.ORIGIN
          and (meta or unmetered) and Counter(map(identity, meta)) == Counter(map(identity, receipts))
          and usage["verified_tokens"] == graph["tokens"] and close(usage["estimated_usd"], graph["estimated_usd"]),
          "Flash trajectory and ledger differ")
    return dict(models=epcc.BRANCH_MODEL, decisions=len(turns), catalogs=len(groups),
                decision_format=flash.FORMAT, **usage)
