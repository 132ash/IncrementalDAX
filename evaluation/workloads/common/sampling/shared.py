"""Plan and check cross-strategy reuse within one registered task.

A source is a completed root-to-submission path. Reused actions still execute
in the destination VM. A reference is never an inference or a new charge.
"""
from evaluation.workloads.common.graphs import shared_tree
from evaluation.workloads.common.sampling import flash
from evaluation.workloads.runner.events import check, identity, wait

BPO, PATR, TV = ("rollout-bpo", "rollout-patr", "rollout-tvcache")


def public_op(graph, op, *, anchor=None):
    """Use the same feedback projection during online selection and offline freezing."""
    if "feedback" not in op:
        return dict(op)
    from evaluation.workloads.common.replay.replay import comparison, maven_presentation
    view = op["feedback"]
    result = {k: v for k, v in op.items() if k != "feedback"}
    result["status"] = view["exit_code"]
    if result["kind"] == "TOOL":
        source = dict(graph, presentation=maven_presentation()) if flash.maven_graph(graph) else graph
        # Only independent verification can inherit a reviewed donor display.
        # A newly sampled suffix always keeps its own raw feedback key.
        reader = None
        if anchor and graph.get("continued_from") and graph["strategy"] == TV:
            from evaluation.workloads.common.replay import replay
            reference_op = dict(result, expected=anchor)
            reader = replay.reviewed_display(source, reference_op)
            policy = replay.operation_reader(source, reference_op)
            if policy and source.get("task") == "cython":
                from evaluation.workloads.tasks.cython import display
                replay.check_capture(view, schedule=source["schedule"], task=source["task"])
                view = display.restore(reference_op, view)
                result["expected"] = anchor
            elif policy and policy != replay.MAVEN_UNITS:
                # The registered donor readers compare against the entire
                # original TOOL. Keep the unmodified capture in the VM log.
                _, _, reason = replay.compare_operation(source, reference_op, view, reader=policy)
                check(reason is None, "first divergence while rebuilding TVCache source")
                result["expected"] = anchor
                return result
        compared, rules = reader.project(source, reference_op, view) if reader else comparison(source, view)
        if rules:
            result.update(replay_expected=identity(compared), replay_rules=rules)
    return result


def tools(path):
    return [o for o in path["ops"] if o["kind"] == "TOOL"]


def same_step(graph, observed, reference):
    """Apply only the registered TOOL projection. Keep raw keys for ancestry."""
    if (graph.get("limits", {}).get("prefix") == flash.TOOL_PREFIX and observed["kind"] == "TOOL"
            and observed.get("replay_rules") and "replay_expected" in observed):
        observed = dict(observed, expected=reference["expected"])
    return observed == reference


def checked_step(graph, actual, reference):
    """A clock may differ on the verification VM. Never use its normalized hash as a trie key."""
    public = public_op(graph, actual, anchor=reference["expected"])
    if "replay_expected" in public:
        public = dict(public, expected=reference["expected"])
    check(public == reference, "first divergence while rebuilding TVCache source")


def canonical_ops(graph, path):
    confirmed = graph["strategy"] == TV and (graph.get("schedule") != flash.DESIGNED or path["id"].startswith("t"))
    turns = graph["turns"][path["id"]] if confirmed else []
    ops = []
    for raw in path["ops"]:
        if raw["kind"] == "WAIT":
            continue
        turn = turns[len(ops)] if len(ops) < len(turns) else {}
        anchor = turn.get("reuse", {}).get("expected") if raw["kind"] == "TOOL" else None
        op = public_op(graph, raw, anchor=anchor)
        if anchor:
            check(op["expected"] == anchor or "replay_expected" in op, "changed TVCache reference")
            op["expected"] = anchor
        ops.append(op)
    return ops


def candidates(graph):
    """Flatten only complete submissions. Preserve distinct source decision coordinates."""
    chains = {None: ([], [])}
    parents = {None: []}
    for wave in graph["waves"]:
        for p in wave["paths"]:
            name = p["id"]
            if name == "natural":
                continue
            parents[name] = parents[p["parent"]] + [name]
            prefix, prior = chains[p["parent"]]
            ops = prefix + canonical_ops(graph, p)
            loc = prior + [(name, i) for i in range(len(graph["turns"][name]))]
            chains[name] = ops, loc
            if graph["endings"].get(name) == "submitted" and len(ops) > 2:
                yield dict(id=graph["strategy"] + "/" + name, ops=ops, origins=loc, chain=parents[name])


def pool_rows(pool):
    return [dict(id=name, ops=p["ops"]) for name, p in pool.items()]


def sources(graph, prior):
    expected = {BPO: [], PATR: [BPO], TV: [BPO, PATR]}[graph["strategy"]]
    check(list(prior) == expected, "missing or reordered rollout sources")
    for strategy, src in prior.items():
        linked = (src.get("digests_only") and strategy == BPO and graph.get("continued_from")
                  and src["digest"] == graph["continued_from"] and src["scope"] == graph["scope"])
        check(src["strategy"] == strategy and src["schedule"] == graph["schedule"] in flash.FOUR_WAY
              and (linked or src["registration_digest"] == graph["registration_digest"])
              and all(graph[k] == src[k] for k in ("task", "input", "provider")),
              "foreign source batch, task or protocol")
    donors = {k: v.get("sample_digest", v["digest"]) for k, v in prior.items()}
    pool = {p["id"]: p for src in prior.values() for p in candidates(src)}
    return donors, pool


def previous(graph, directory):
    from evaluation.workloads.runner.run import read_trajectory
    prior = {}
    for key in (BPO, PATR, TV):
        if key == graph["strategy"]:
            break
        label = graph["task"] + "-" + key
        if key == BPO and graph.get("continued_from"):
            from .continuation import anchor
            prior[key] = anchor(directory.parents[1], graph["continued_from"])
        else:
            prior[key] = read_trajectory(directory / label / "trajectory.json")
    return prior


def continuations(pool, history):
    """One BPO decision can seed only one sibling, even when five leaves inherit it."""
    chosen, seen = [], set()
    depth = len(history)
    for row in pool.values():
        ops = row["ops"]
        if ops[:depth] != history or len(ops) <= depth + 2:
            continue
        origin = row["origins"][depth]
        if origin not in seen:
            chosen.append(row)
            seen.add(origin)
    return chosen


def stage(ops):
    return min(4, 1 + sum(o["role"] == "attempt" for o in ops))


def reference(row, n):
    return dict(source=row["id"], index=n, expected=row["ops"][n]["expected"])


def split_tv(graph):
    if graph.get("digests_only"):
        return graph["supplements"], shared_tree.expand(graph["waves"])
    return ([w["paths"][0] for w in graph["waves"][:-1]], graph["waves"][-1]["paths"])


def supplement(graph, path):
    from . import checkpoints
    name = "s0" if path["id"].startswith("s0p") else path["id"]
    return dict(id="extra/" + name, ops=checkpoints.prefix(graph, path) + canonical_ops(graph, path))


def check_tv(graph, pool):
    from . import design
    designed = graph["schedule"] == flash.DESIGNED
    extras, finals = split_tv(graph)
    attempts = graph["requests"]
    from . import checkpoints
    reviews = set()
    if checkpoints.active(graph):
        _, _, reviews = checkpoints.state(graph, extras)
        extras = [p for p in extras if not p["save"]]
    check(len(extras) == len(attempts) <= graph["limits"]["max_supplements"], "unregistered supplements")
    for i, path in enumerate(extras):
        req = (design.tv_plan(graph, pool, i) if designed else
               shared_tree.plan(pool_rows(pool), task=graph["task"], attempts=attempts[:i]))["request"]
        check(req and req == attempts[i], "unnecessary or altered TVCache request")
        ref = pool[req["source"]]["ops"][:req["depth"]] if req["source"] else []
        entry = supplement(graph, path)
        check(entry["ops"][:len(ref)] == ref, "changed supplemental prefix")
        check_references(graph, path, pool.get(req["source"]), 0 if path["parent"] else len(ref))
        if len(entry["ops"]) > 2:
            pool[entry["id"]] = entry
    plan = (design.tv_plan(graph, pool, len(attempts)) if designed else
            shared_tree.plan(pool_rows(pool), task=graph["task"], attempts=attempts))
    if designed:
        check(set(graph["design"]) == reviews | {f"t{i}" for i in range(len(attempts)+1)}, "unused TVCache design")
    check(plan["sources"] and plan["sources"] == graph["sources"], "invalid TVCache selection")
    for path, name in zip(finals, plan["sources"], strict=True):
        row = pool[name]
        check(len(graph["turns"][path["id"]]) == len(row["ops"]) - 1, "wrong TVCache decision count")
        check_references(graph, path, row, len(row["ops"]) - 1)
        check(canonical_ops(graph, path) == row["ops"], "changed TVCache path or delivery")
    if graph.get("digests_only"):
        check(graph["waves"] == plan["waves"], "changed TVCache execution order")


def check_references(graph, path, row, count):
    for i, turn in enumerate(graph["turns"][path["id"]]):
        check(turn.get("reuse") == (reference(row, i) if i < count else None), "changed reuse origin")


def check_sources(graph, prior):
    """Run on raw inputs before freeze and again from just the portable inventory."""
    donors, pool = sources(graph, prior)
    check(graph["donors"] == donors, "changed donor digests")
    if graph["strategy"] == TV:
        check_tv(graph, pool)
    elif graph["strategy"] == PATR:
        histories = {None: []}
        for wave in graph["waves"]:
            history = histories[wave["paths"][0]["parent"]]
            choices = continuations(pool, history)
            for slot, path in enumerate(wave["paths"]):
                donor = choices[slot] if slot < len(choices) else None
                prefix = history.copy()
                ops = canonical_ops(graph, path)
                for i, turn in enumerate(graph["turns"][path["id"]]):
                    n = len(prefix)
                    if donor and donor["ops"][:n] == prefix and n < len(donor["origins"]):
                        expected = donor["ops"][n]
                        role = expected.get("role", "submit")
                        check(turn.get("reuse") == reference(donor, n) and turn["role"] == role
                              and (role == "submit" or ops[i]["command"] == expected["command"]),
                              "unverified BPO decision or parent")
                    else:
                        check("reuse" not in turn, "reuse beyond BPO prefix")
                    if turn["role"] != "submit":
                        prefix.append(ops[i])
                histories[path["id"]] = prefix


class Session:
    """Per-graph online state, bound only to already completed task siblings."""
    def __init__(self, sampler, graph, directory):
        self.s = sampler
        self.graph = graph
        self.prior = previous(graph, directory)
        graph["donors"], self.pool = sources(graph, self.prior)
        self.stops = {}
        self.divergence = None

    async def path(self, path, *, donor=None, depth=0, confirm=False, until=None):
        from . import shared_frontier
        from .rollout import interpret, observation
        s, name = self.s, path.name
        turns = s.turns[name] = []
        history = s.history[name] = s.history[path.parent].copy()
        ops = s.lineage[name] = s.lineage[path.parent].copy()
        if s.strategy == PATR:
            choices = continuations(self.pool, ops)
            index = int(name.split("p")[1])
            donor = choices[index] if index < len(choices) else None
        while self.divergence is None:
            i, n = len(turns) + 1, len(ops)
            phase = stage(ops)
            supplementing = s.strategy == TV and n == depth and not confirm
            query = s.prompt(s.spec, history, phase, None, None, branch=supplementing)
            turn = dict(stage=phase, adopt=False, hint=None)
            if s.strategy == PATR and donor and donor["ops"][:n] != ops:
                donor = None  # A different actual response ends reuse for this candidate.
            if donor and (s.strategy == PATR or confirm or n < depth):
                source = donor["ops"][n]
                role, command = source.get("role", "submit"), source["command"]
                if s.strategy == PATR:
                    node, offset = donor["origins"][n]
                    prior = self.prior[BPO]["turns"]
                    original = prior[node][offset]
                    if "reuse" in original:
                        original = prior["natural"][original["reuse"]["index"]]
                    if "reuse" in original:
                        # Reviewed seed actions have no new inference. The registered
                        # source receipt and the actual reconstructed prefix bind them.
                        check(self.graph.get("continued_from") and original["reuse"]["source"] == "seed",
                              "unregistered edited trunk")
                    else:
                        check(identity(query) == original["inference"]["prompt_sha256"],
                              "different PaTR history or prompt")
                if name == "natural" and role != "submit":
                    from .derived import edit
                    command = edit(self.graph["scope"], n + 1, command)
                turn.update(reuse=reference(donor, n))
            else:
                request = f"{name}-{i}"
                answer, meta = await s.provider.decide(query, request)
                role, command = interpret(answer, None)
                s.check_receipt(meta, answer, request, s.seen, query)
                await path.operation(wait(meta, i))
                turn.update(inference=meta)
            turn.update(role=role)
            turns.append(turn)
            if role == "submit":
                s.endings[name] = "submitted"
                return
            await path.exec(command)
            op = path.path["ops"][-1]
            op["role"] = role
            if s.task == "c4":
                op["c4_frontier"] = op["feedback"]["c4_frontier"]
            current = public_op(self.graph, op)
            if s.schedule == flash.DESIGNED and "reuse" in turn and (s.strategy == BPO or name.startswith("s")):
                if name != "natural":
                    matches = current == source if name.startswith("s") else same_step(self.graph, current, source)
                    check(matches, f"first raw prefix divergence at {name} T{n+1}")
            elif s.strategy == TV and "reuse" in turn:
                checked_step(self.graph, op, source)
            ops.append(current)
            history.append(observation(op, open_ended=True))
            if s.schedule == flash.DESIGNED:
                if len(ops) == until:
                    return
            elif name.startswith(("trunk", "g")):
                stop = shared_frontier.pause(s.task, name, ops, s.candidates)
                if stop:
                    self.stops[name] = stop
                    return

    async def tv(self, engine):
        g = self.graph
        g.update(layout="independent", requests=[])
        while True:
            if g["schedule"] == flash.DESIGNED:
                from . import design
                index = len(g["requests"])
                await design.review(engine, f"t{index}", self.pool)
                plan = design.tv_plan(g, self.pool, index)
            else:
                plan = shared_tree.plan(pool_rows(self.pool), task=g["task"], attempts=g["requests"])
            if plan["sources"]:
                break
            req = plan["request"]
            check(req and len(g["requests"]) < g["limits"]["max_supplements"],
                  "no valid four-leaf TVCache tree, retain the incomplete batch")
            name = "s" + str(len(g["requests"]))
            # Open the metered journal before dispatching even a reused
            # prefix. A failed TOOL may precede the first new decision.
            if not g["requests"]:
                await self.s.provider._catalog()
            g["requests"].append(req)

            async def extend(p):
                await self.path(p, donor=self.pool.get(req["source"]), depth=req["depth"])
                await self.s.finish(p)
            from . import checkpoints
            if checkpoints.active(g):
                path = await checkpoints.collect(self, engine, req, len(g["requests"])-1)
            else:
                paths = await engine.wave([(name, None, extend)])
                await engine.close_wave(paths)
                path = paths[0].path
            entry = supplement(g, path)
            if len(entry["ops"]) > 2:
                self.pool[entry["id"]] = entry
        g["sources"] = plan["sources"]
        if not g["requests"]:
            from .billing import record_unmetered_tv
            record_unmetered_tv(self.s.provider)
        await self.verify_tree(engine)

    async def verify_tree(self, engine):
        """Run the four fixed sources. This stage never needs a provider."""
        g = self.graph
        async def verify(p):
            row = self.pool[g["sources"][int(p.name[1:])]]
            try:
                await self.path(p, donor=row, confirm=True)
                if self.divergence is None:
                    await self.s.finish(p)
                if self.divergence is None:
                    check(canonical_ops(g, p.path) == row["ops"], "unverified TVCache terminal")
            except ValueError as error:
                # Stop new verification commands. Let already issued RPCs
                # return their actual feedback before retiring the four VMs.
                if self.divergence is None:
                    self.divergence = error
        paths = await engine.wave([(f"t{i}", None, verify) for i in range(4)])
        if self.divergence is not None:
            raise self.divergence
        await engine.close_wave(paths)
