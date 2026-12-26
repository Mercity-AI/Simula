from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
import re
import uuid
from typing import Any

from .config import Config
from .console import info, phase, track, warn
from .evaluate import coverage_aware_trim, dedupe_rows, validate_record
from .models import ModelRouter
from .data_models import TaskType
from .prompts import mix_text
from .taxonomy import (
    _norm_segment,
    apply_shares_given,
    build_strategies,
    choose_strategy,
    find_option,
    level_options,
    load_or_build_taxonomy,
    mix_space,
    restricting_strategies,
    sample_mix,
    situation_factors,
    STRATIFIED_BLOCK,
    stratified_block,
    subject_factor,
)
from .utils import (
    append_jsonl,
    artifact_path,
    extract_json_object,
    load_completed_attempt_indexes,
    now_iso,
    read_json,
    read_jsonl,
    write_json,
    write_jsonl,
)


async def generate_dataset(cfg: Config, router: ModelRouter, *, resume: bool = True, quiet: bool = False) -> list[dict[str, Any]]:
    """Build/load taxonomy + strategies (+ meta-prompts), run record generation, then dedupe + trim.

    Two record paths: with generation.meta_prompts (the default) every attempt first gets a reviewable
    meta-prompt in meta_prompts.jsonl and then its own record call; without it, records are written
    straight from their sampled mixes, generation.record_batch_size records per call. Writes raw/accepted rows
    as each attempt completes, checkpoints run_state.json, and finally writes dataset.final.jsonl from
    accepted rows. Resume (the default) skips attempt indexes already present and refuses to mix rows
    across a fingerprint change. generation.stop_after halts the run at a stage boundary so its
    artifact can be edited first. Evaluation stays a separate command.
    """
    taxonomy = await load_or_build_taxonomy(cfg, router)
    _check_picked_factors(cfg, taxonomy)
    _stop_if_requested(cfg, "taxonomy")
    strategies = await build_strategies(cfg, router, taxonomy)
    # The attempt queue is fixed by target size and overgeneration. Report what the design will draw before
    # the strategies stop, so a review of the design sees it.
    target = cfg.generation.target_size
    attempts = math.ceil(target * cfg.generation.overgenerate_ratio)
    _report_mix_space(cfg, taxonomy, strategies, attempts)
    _report_strategy_skew(cfg, taxonomy, strategies)
    _stop_if_requested(cfg, "strategies")
    raw_path = artifact_path(cfg.output_dir, "raw")
    accepted_path = artifact_path(cfg.output_dir, "accepted")
    final_path = artifact_path(cfg.output_dir, "final")
    state_path = artifact_path(cfg.output_dir, "state")

    # Resume reuses accepted rows by attempt_index. If an input that determines a row's content or
    # validity changed since the last checkpoint, blending old and new rows would corrupt the
    # dataset, so refuse to resume across a fingerprint change and tell the user to pass --no-resume.
    fingerprint = _run_fingerprint(cfg, taxonomy, strategies)
    if resume:
        prior = read_json(state_path)
        if prior and prior.get("fingerprint") and prior["fingerprint"] != fingerprint:
            raise ValueError(
                "Run config changed since the last checkpoint (schema/seed/model/prompts/sampling/"
                "taxonomy/strategies/generation mode). Resuming would mix inconsistent rows; rerun with --no-resume."
            )

    # Optional restart clears generated dataset artifacts without touching taxonomy/strategies.
    if not resume:
        write_jsonl(raw_path, [])
        write_jsonl(accepted_path, [])
        write_jsonl(final_path, [])
        write_json(state_path, {"attempted": 0, "accepted": 0, "fingerprint": fingerprint})

    meta_rows = await _build_meta_prompts(cfg, router, taxonomy, strategies, attempts, quiet=quiet) if cfg.generation.meta_prompts else {}
    _stop_if_requested(cfg, "meta_prompts")
    completed_indexes = load_completed_attempt_indexes(raw_path) if resume else set()
    indexes = [index for index in range(attempts) if index not in completed_indexes]

    # Run generation concurrently, writing artifacts in completion order from the main task.
    # accepted.jsonl is read tolerantly: a crash mid-append can leave a torn final line.
    completed = len(completed_indexes)
    accepted_count = len([row for row in read_jsonl(accepted_path, tolerant=True) if row.get("accepted")]) if resume else 0
    checkpoint_every = max(1, cfg.generation.checkpoint_every)
    if indexes:
        phase(f"Generating {len(indexes)} attempts (target {target})")
        # A unit is the record_batch_size attempts one record call writes: from their meta-prompts on the
        # meta-prompt path (record_batch_size 1 = one record per call), or straight from their mixes on the
        # combined path. A unit's records are then critiqued in parallel. Bounding whole units
        # (concurrency // record_batch_size of them) keeps in-flight model calls near `concurrency`, so a large
        # target does not launch every attempt at once and exhaust the HTTP pool or trip provider rate
        # limits, and a unit's critiques never queue behind other units' batch calls. Missing indexes are
        # regrouped on resume, so a batch that was cut short is finished in a later batch.
        size = cfg.generation.record_batch_size
        limiter = asyncio.Semaphore(max(1, cfg.generation.concurrency // size))

        nodes: SubjectNodes = {}
        situations: dict[int, str] = {}  # combined path only: on the meta-prompt path the meta-prompts carry them

        async def _unit(unit: list[int]) -> list[dict[str, Any]]:
            async with limiter:
                if not cfg.generation.meta_prompts:
                    return await _combined_batch(cfg, router, taxonomy, strategies, unit, situations)
                if size == 1:
                    return [await _generate_one_safe(cfg, router, meta_rows[unit[0]])]
                return await _meta_prompt_batch(cfg, router, [meta_rows[index] for index in unit])

        def _mix_of(index: int) -> list[dict[str, Any]]:
            if cfg.generation.meta_prompts:
                return meta_rows.get(index, {}).get("taxonomy_mix", [])
            try:  # the same deterministic draw _combined_batch makes for this attempt
                return _sample_lineage(cfg, taxonomy, strategies, index, 1)["taxonomy_mix"]
            except Exception:  # noqa: BLE001 - unusable mixes are rejected inside the batch
                return []

        if subject := subject_factor(cfg, taxonomy):
            mixes = {index: _mix_of(index) for index in indexes}
            nodes = _subject_nodes(mixes, subject)
            if not cfg.generation.meta_prompts:
                sees = situation_factors(cfg, taxonomy)
                shown = {index: [entry for entry in mix if entry["factor"] in sees] for index, mix in mixes.items()} if sees else {}
                situations = await _write_situations(cfg, router, nodes, shown)
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(_unit(unit)) for unit in _batches(indexes, size, nodes)]
            with track(len(indexes), "Generating", quiet=quiet) as advance:
                for future in asyncio.as_completed(tasks):
                    for row in await future:
                        completed += 1
                        append_jsonl(raw_path, row)
                        if row["accepted"]:
                            accepted_count += 1
                            append_jsonl(accepted_path, row)
                        advance(description=f"Generating · {accepted_count} accepted")
                        if completed % checkpoint_every == 0 or completed >= attempts:
                            write_json(
                                state_path,
                                {"attempted": completed, "target_attempts": attempts, "accepted": accepted_count, "fingerprint": fingerprint},
                            )
    else:
        info("")
        info("[dim]All attempts already complete; nothing to generate.[/dim]")

    # Build the final artifact from accepted rows only; evaluation remains a separate command.
    # In attempt order, not completion order: once coverage is met the trim keeps the earliest rows, and
    # completion order follows the subject node when batches are grouped (it would cut whole nodes).
    accepted = sorted((row for row in read_jsonl(accepted_path, tolerant=True) if row.get("accepted")), key=lambda row: row["attempt_index"])
    accepted_total = len(accepted)
    if cfg.evaluation.dedupe:
        accepted, _ = dedupe_rows(accepted)
    final = coverage_aware_trim(accepted, target) if cfg.generation.trim else accepted
    write_jsonl(final_path, final)
    info(f"[dim]Accepted {accepted_total} → {len(final)} final (target {target}, trim {'enabled' if cfg.generation.trim else 'disabled'})[/dim]")
    return final


def _stop_if_requested(cfg: Config, stage: str) -> None:
    # Halt at a stage boundary (same SystemExit mechanism as write_then_edit) so the stage's artifact
    # can be inspected/edited; a rerun reuses existing artifacts and continues from here.
    if cfg.generation.stop_after != stage:
        return
    info("")
    info(f"Stopped after {stage}. Edit the artifacts in {cfg.output_dir}, then rerun to continue.")
    raise SystemExit(0)


def _check_picked_factors(cfg: Config, taxonomy: dict[str, Any]) -> None:
    # Fail before strategies and generation spend calls: code_depth factors must exist, and every
    # model-picked factor must exist and offer options at its level.
    names = [factor["name"] for factor in taxonomy.get("factors", [])]
    for factor in cfg.generation.code_depth:
        if factor not in names:
            raise ValueError(f"generation.code_depth names factor {factor!r}, which is not in the taxonomy (factors: {names}).")
    for factor, level in cfg.generation.model_picked.items():
        if factor not in names:
            raise ValueError(f"generation.model_picked names factor {factor!r}, which is not in the taxonomy (factors: {names}).")
        if not level_options(taxonomy, factor, level):
            raise ValueError(f"generation.model_picked: factor {factor!r} has no nodes to offer at level {level}.")
    subject = subject_factor(cfg, taxonomy)
    if subject is not None and subject not in names:
        raise ValueError(f"generation.subject names factor {subject!r}, which is not in the taxonomy (factors: {names}).")
    if isinstance(cfg.generation.situation_sees, list) and (unknown := [f for f in cfg.generation.situation_sees if f not in names]):
        raise ValueError(f"generation.situation_sees names {unknown}, which are not in the taxonomy (factors: {names}).")
    # A misspelled branch would silently keep (or lose) its share, so every name in shares_given must be a real one.
    branches = {factor["name"]: {_norm_segment(child["name"]) for child in factor.get("children", [])} for factor in taxonomy.get("factors", [])}
    for name, rule in cfg.generation.shares_given.items():
        if missing := [factor for factor in (name, rule.given) if factor not in branches]:
            raise ValueError(f"generation.shares_given names {missing}, which are not in the taxonomy (factors: {names}).")
        unknown = [key for key in rule.shares if _norm_segment(key) not in branches[rule.given]] + [key for row in rule.shares.values() for key in row if _norm_segment(key) not in branches[name]]
        if unknown:
            raise ValueError(f"generation.shares_given.{name}: no such top-level branch: {sorted(set(unknown))}.")
    for field in cfg.generation.complexify_check:
        try:
            _field_schema(cfg.schema or {}, field)
        except (KeyError, TypeError) as exc:
            raise ValueError(f"generation.complexify_check names {field!r}, which is not a field of the schema.") from exc


# Subject and situations (generation.subject). The subject is the factor that says what a record is about. Each of its
# nodes gets a list of situations, one per record, and a batch holds one node, so records that share a node are written
# about different concrete things instead of every call inventing the node's most obvious instance.
SITUATIONS_PER_CALL = 25  # situations one listing call writes
SITUATIONS_SHOWN = 120    # earlier situations of the node shown to a listing call

SubjectNodes = dict[tuple[str, ...], tuple[dict[str, Any], list[int]]]  # node path -> (its mix entry, attempt indexes)


def _subject_nodes(mixes: dict[int, list[dict[str, Any]]], subject: str) -> SubjectNodes:
    """Attempts grouped by the subject node their mix sampled. An attempt whose mix has no entry for the subject
    (an unusable mix) belongs to no node."""
    nodes: SubjectNodes = {}
    for index, mix in mixes.items():
        entry = next((entry for entry in mix if entry.get("factor") == subject), None)
        if entry:
            nodes.setdefault(tuple(entry.get("path") or [entry["node"]]), (entry, []))[1].append(index)
    return nodes


def _batches(indexes: list[int], size: int, nodes: SubjectNodes) -> list[list[int]]:
    """Attempt indexes in batches of at most `size`, one subject node per batch; attempts outside every node (all of
    them when there is no subject) are batched in the order given."""
    in_a_node = {index for _, members in nodes.values() for index in members}
    groups = [members for _, members in nodes.values()] + [[index for index in indexes if index not in in_a_node]]
    return [group[start : start + size] for group in groups for start in range(0, len(group), size)]


async def _write_situations(cfg: Config, router: ModelRouter, nodes: SubjectNodes, shown: dict[int, list[dict[str, Any]]] | None = None) -> dict[int, str]:
    """One situation per attempt, each used once: every subject node gets a list as long as its attempts. Listing
    calls for one node run one after another (each sees what the node already has, so the list stays distinct); nodes
    run in parallel. Reuse-if-present like the other artifacts: situations.jsonl keeps {attempt_index, subject,
    situation} and only missing attempts are filled. An attempt left without a situation (a short or twice-failed
    call) is written from its mix alone. shown (generation.situation_sees) holds each attempt's sampled nodes that its situation
    must fit; the listing then answers by record number."""
    path = artifact_path(cfg.output_dir, "situations")
    situations = {row["attempt_index"]: row["situation"] for row in read_jsonl(path, tolerant=True) if isinstance(row.get("attempt_index"), int)}
    todo = {key: [index for index in members if index not in situations] for key, (_, members) in nodes.items()}
    todo = {key: missing for key, missing in todo.items() if missing}
    if not todo:
        return situations
    phase(f"Writing situations for {sum(map(len, todo.values()))} attempts over {len(todo)} subject nodes")
    limiter = asyncio.Semaphore(cfg.generation.concurrency)

    async def _node(key: tuple[str, ...], missing: list[int]) -> list[dict[str, Any]]:
        entry, members = nodes[key]
        listed = [situations[index] for index in members if index in situations]
        rows = []
        for start in range(0, len(missing), SITUATIONS_PER_CALL):
            chunk = missing[start : start + SITUATIONS_PER_CALL]
            written: dict[int, str] = {}  # attempt index -> situation
            for _ in range(2):  # a malformed reply loses the whole chunk, so ask once more (for what is still missing)
                asked = [index for index in chunk if index not in written]
                if shown:
                    prompt = cfg.prompts.situations_for_mixes_prompt(cfg.description, entry, [shown[index] for index in asked], [*listed, *written.values()][-SITUATIONS_SHOWN:])
                else:
                    prompt = cfg.prompts.situations_prompt(cfg.description, entry, len(chunk), listed[-SITUATIONS_SHOWN:])
                try:
                    async with limiter:
                        response = await router.complete_json("bulk", prompt, system=cfg.prompts.SYSTEM_JSON, task=TaskType.SITUATIONS)
                    if shown:  # by number, so a skipped one leaves a gap instead of shifting the rest onto other records
                        for row in response["situations"]:
                            if 1 <= int(row["n"]) <= len(asked) and str(row["situation"]).strip():
                                written[asked[int(row["n"]) - 1]] = str(row["situation"]).strip()
                    else:
                        texts = [text.strip() for text in response.get("situations") or [] if isinstance(text, str) and text.strip()]
                        written = dict(zip(chunk, texts))
                except Exception:  # noqa: BLE001 - a call that fails twice leaves its attempts to their mixes
                    continue
                if written and (not shown or len(written) == len(chunk)):
                    break
            rows.extend({"attempt_index": index, "subject": list(key), "situation": situation} for index, situation in written.items())
            listed.extend(written.values())
        return rows

    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(_node(key, missing)) for key, missing in todo.items()]
        for future in asyncio.as_completed(tasks):
            for row in await future:
                situations[row["attempt_index"]] = row["situation"]
                append_jsonl(path, row)
    return situations


def _report_mix_space(cfg: Config, taxonomy: dict[str, Any], strategies: list[dict[str, Any]], attempts: int) -> None:
    # Sampling is independent per mix (with replacement), so a mix space near the number of mixes
    # drawn means repeated combinations; say how big the space is before paying for generation.
    space = sum(mix_space(taxonomy, strategy, cfg.generation.code_depth) for strategy in strategies)
    mixes = math.ceil(attempts / cfg.generation.meta_prompts_per_mix)
    info(f"[dim]Mix space: up to {space:,} distinct mixes; this run samples {mixes:,}[/dim]")
    if space < mixes:
        warn(f"only {space:,} distinct mixes for {mixes:,} samples, so mixes will repeat; widen or deepen the taxonomy for more variety.")


SKEW_SAMPLE = 5000     # mixes drawn to measure what the strategies do to each factor's shares
SKEW_TOLERANCE = 0.05  # a top-level branch this far from its tree share is reported


def _report_strategy_skew(cfg: Config, taxonomy: dict[str, Any], strategies: list[dict[str, Any]]) -> None:
    # A factor's tree weights say how often each branch should appear. A strategy that restricts the factor to some
    # branches (or a never_combine rule) overrides them, and the dataset silently gets other shares. Draw mixes the
    # way the run will (the same seeds, so a large run's first mixes) and compare every code-sampled factor's
    # top-level shares with its weights. The sample size is fixed so a small design-step target still shows the skew.
    drawn: dict[str, dict[str, int]] = {}
    for mix_id in range(SKEW_SAMPLE):
        try:
            mix = _sample_lineage(cfg, taxonomy, strategies, mix_id, 1)["taxonomy_mix"]
        except Exception:  # noqa: BLE001 - an unusable mix is rejected when its attempt runs
            continue
        for entry in mix:
            path = entry.get("path") or []
            branch = path[1] if len(path) > 1 else entry["node"]
            counts = drawn.setdefault(entry["factor"], {})
            counts[branch] = counts.get(branch, 0) + 1
    for factor, counts in drawn.items():
        if factor in cfg.generation.model_picked or factor in cfg.generation.shares_given:
            continue  # its shares are set per branch of another factor, not by the tree
        total = sum(counts.values())
        shares = [(option["name"], counts.get(option["name"], 0) / total, option["share"]) for option in level_options(taxonomy, factor, 1)]
        off = [f"{name} {actual:.0%} of mixes (tree weight {share:.0%})" for name, actual, share in shares if abs(actual - share) > SKEW_TOLERANCE]
        if off:
            restricted = restricting_strategies(strategies, factor)
            cause = f"strategies restricting it: {', '.join(restricted)}" if restricted else "caused by never_combine rules"
            warn(f"strategies skew {factor!r}: {'; '.join(off)} ({cause}). Edit strategies.json if the tree weights are the shares you want.")


def _sample_lineage(cfg: Config, taxonomy: dict[str, Any], strategies: list[dict[str, Any]], mix_id: int, count: int) -> dict[str, Any]:
    # All generation randomness lives here: the strategy pick, the mix, then one complexify coin per
    # attempt sharing the mix (spent on the meta-prompt, or on the record on the combined path). Seeded per mix (seed + mix_id), so reruns and resumes redraw identical
    # lineage; record/critic calls stay rng-free.
    if cfg.generation.stratified:
        block, position = divmod(mix_id, STRATIFIED_BLOCK)
        planned = _planned_block(cfg, taxonomy, strategies, block, count)[position]
        return {"strategy_id": planned["strategy"].get("id", "general"), "taxonomy_mix": [dict(entry) for entry in planned["mix"]],
                "harder": [coin < cfg.generation.complexity_ratio for coin in planned["coins"]]}
    rng = random.Random(cfg.seed + mix_id)
    strategy = choose_strategy(strategies, rng)
    mix = sample_mix(taxonomy, strategy, rng, cfg.generation.code_depth)
    harder = [rng.random() < cfg.generation.complexity_ratio for _ in range(count)]
    if cfg.generation.shares_given:
        mix = apply_shares_given(taxonomy, strategy, mix, cfg.generation.shares_given, f"{cfg.seed + mix_id}", cfg.generation.code_depth)
    return {"strategy_id": strategy.get("id", "general"), "taxonomy_mix": mix, "harder": harder}


_BLOCKS: dict[tuple[Any, ...], tuple[Any, ...]] = {}  # planned blocks of this process; the tree and strategies are kept with them so ids stay valid


def _planned_block(cfg: Config, taxonomy: dict[str, Any], strategies: list[dict[str, Any]], block: int, coins: int) -> list[dict[str, Any]]:
    # A block depends only on the seed, the design and its number, so a resumed or grown run plans the same mixes again.
    key = (id(cfg), id(taxonomy), id(strategies), block, coins)
    if key not in _BLOCKS:
        plan = stratified_block(taxonomy, strategies, f"{cfg.seed}:{block}", cfg.generation.code_depth, coins, cfg.generation.shares_given)
        _BLOCKS[key] = (plan, cfg, taxonomy, strategies)
    return _BLOCKS[key][0]


async def _build_meta_prompts(
    cfg: Config,
    router: ModelRouter,
    taxonomy: dict[str, Any],
    strategies: list[dict[str, Any]],
    attempts: int,
    *,
    quiet: bool,
) -> dict[int, dict[str, Any]]:
    """Produce one meta-prompt row per attempt index and persist them to meta_prompts.jsonl.

    One call writes meta_prompts_per_mix (K) distinct meta-prompts for one sampled mix, and every meta-prompt
    becomes its own attempt: attempts mix_id*K .. mix_id*K+K-1 share that mix's lineage. Reuse-if-present
    like taxonomy/strategies: existing indexes are kept (so hand edits survive a rerun), only missing
    ones are generated; delete lines or the file to regenerate. A failed model call is stored with an
    `error` field and becomes a rejected dataset row downstream. Returns {attempt_index: row}.
    """
    path = artifact_path(cfg.output_dir, "meta_prompts")
    rows = {row["attempt_index"]: row for row in read_jsonl(path, tolerant=True) if isinstance(row.get("attempt_index"), int)}
    missing = [index for index in range(attempts) if index not in rows]
    if not missing:
        info(f"[dim]Reusing meta_prompts.jsonl ({len(rows)} prompts)[/dim]")
        return rows

    phase(f"Generating {len(missing)} meta-prompts")
    k = cfg.generation.meta_prompts_per_mix
    limiter = asyncio.Semaphore(cfg.generation.concurrency)

    def _mix_attempts(mix_id: int) -> list[dict[str, Any]]:
        # The attempts sharing one mix, each carrying the mix's lineage and its own complexify coin. A mix
        # whose sampling fails (e.g. unsatisfiable never_combine rules) marks only its own attempts.
        attempt_rows = [
            {"attempt_index": index, "strategy_id": "error", "taxonomy_mix": [], "meta_prompt": "", "complexified": False}
            for index in range(mix_id * k, min(mix_id * k + k, attempts))
        ]
        try:
            lineage = _sample_lineage(cfg, taxonomy, strategies, mix_id, len(attempt_rows))
        except Exception as exc:  # noqa: BLE001
            for row in attempt_rows:
                row["error"] = str(exc)
            return attempt_rows
        for row, harder in zip(attempt_rows, lineage["harder"]):
            row.update(strategy_id=lineage["strategy_id"], taxonomy_mix=lineage["taxonomy_mix"], complexified=harder)
        return attempt_rows

    async def _attach(row: dict[str, Any], meta_prompt: str) -> None:
        # One attempt gets its meta-prompt, complexified when its coin says so; a failed complexify only
        # loses this attempt.
        try:
            row["meta_prompt"] = await _complexify(cfg, router, meta_prompt) if row["complexified"] else meta_prompt
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)

    async def _mix_group(mix_ids: list[int]) -> list[dict[str, Any]]:
        # One meta-prompt call covers meta_batch_size mixes (1 = one call per mix); with a subject they share one node.
        mixes = [_mix_attempts(mix_id) for mix_id in mix_ids]
        live = [attempt_rows for attempt_rows in mixes if "error" not in attempt_rows[0]]
        async with limiter:
            try:
                specs = [(attempt_rows[0]["taxonomy_mix"], len(attempt_rows)) for attempt_rows in live]
                spec_situations = [situations.get(attempt_rows[0]["attempt_index"]) for attempt_rows in live]
                meta_prompt_lists = await _make_meta_prompts(cfg, router, specs, spec_situations) if live else []
            except Exception as exc:  # noqa: BLE001 - a failed meta-prompt call should not abort the phase.
                meta_prompt_lists = [[] for _ in live]
                for row in (row for attempt_rows in live for row in attempt_rows):
                    row["error"] = str(exc)
            for attempt_rows, meta_prompts in zip(live, meta_prompt_lists):
                for position, row in enumerate(attempt_rows):
                    if position < len(meta_prompts):
                        await _attach(row, meta_prompts[position])
                    elif "error" not in row:
                        row["error"] = f"meta-prompt call returned {len(meta_prompts)} of {len(attempt_rows)} meta-prompts"
        return [row for attempt_rows in mixes for row in attempt_rows if row["attempt_index"] not in rows]

    # Append rows in completion order from the main task, mirroring the generation loop's IO pattern.
    mix_ids = sorted({index // k for index in missing})
    size = cfg.generation.meta_batch_size
    # A mix is known by its first attempt index, which is also where its situation is kept.
    first = [mix_id * k for mix_id in mix_ids]
    nodes: SubjectNodes = {}
    situations: dict[int, str] = {}
    if subject := subject_factor(cfg, taxonomy):
        nodes = _subject_nodes({index: _mix_attempts(index // k)[0]["taxonomy_mix"] for index in first}, subject)
        situations = await _write_situations(cfg, router, nodes)
    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(_mix_group([index // k for index in batch])) for batch in _batches(first, size, nodes)]
        with track(len(missing), "Meta-prompts", quiet=quiet) as advance:
            for future in asyncio.as_completed(tasks):
                for row in await future:
                    rows[row["attempt_index"]] = row
                    append_jsonl(path, row)
                    advance()
    return rows


def _run_fingerprint(cfg: Config, taxonomy: dict[str, Any], strategies: list[dict[str, Any]]) -> str:
    # Hash only the inputs that change a generated row's content or validity. target_size,
    # overgenerate_ratio, trim, concurrency, and checkpoint_every are deliberately excluded so a run can
    # be grown or re-paced and still resume. A prompt-module edit is caught via its file contents.
    # meta_prompts.jsonl is also excluded: growing a run appends new rows (which would spuriously
    # change the hash), and each dataset row records the meta_prompt it was actually built from.
    module_path = cfg.prompts.module_path
    generation = cfg.generation
    payload = {
        "description": cfg.description,
        "schema": cfg.schema,
        "seed": cfg.seed,
        "models": {role: cfg.data["models"][role]["model"] for role in ("strategic", "bulk", "critic")},
        "meta_prompts": generation.meta_prompts,
        "meta_prompts_per_mix": generation.meta_prompts_per_mix,
        "meta_batch_size": generation.meta_batch_size,
        "record_batch_size": generation.record_batch_size,
        "model_picked": generation.model_picked,
        "code_depth": generation.code_depth,
        "subject": generation.subject,
        **({"situation_sees": generation.situation_sees} if generation.situation_sees else {}),  # absent when off: older runs still resume
        **({"shares_given": {name: rule.model_dump() for name, rule in generation.shares_given.items()}} if generation.shares_given else {}),
        **({"stratified": True} if generation.stratified else {}),
        "complexity_ratio": generation.complexity_ratio,
        **({"complexify_check": generation.complexify_check} if generation.complexify_check else {}),
        "critic": generation.critic,
        "max_refine_attempts": generation.max_refine_attempts,
        "sampling": cfg.data.get("sampling"),
        "prompts": module_path.read_text(encoding="utf-8") if module_path else None,
        "taxonomy": taxonomy,
        "strategies": strategies,
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _build_row(
    cfg: Config,
    router: ModelRouter,
    meta_row: dict[str, Any],
    *,
    record: Any,
    schema_valid: bool,
    accepted: bool,
    rejection_reason: str | None,
    critic_verdicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    # Single source of truth for the dataset row shape (see the Artifact Contract in AGENTS.md).
    # Lineage (strategy, mix, meta-prompt, complexify flag) always comes from the attempt's meta row,
    # so a failed attempt reports the same lineage a success would.
    index = meta_row["attempt_index"]
    return {
        "id": f"item-{index}-{uuid.uuid4().hex[:8]}",
        "attempt_index": index,
        "record": record,
        "output_format": cfg.output_format,
        "taxonomy_mix": meta_row.get("taxonomy_mix", []),
        "strategy_id": meta_row.get("strategy_id", "error"),
        "meta_prompt": meta_row.get("meta_prompt", ""),
        "complexified": bool(meta_row.get("complexified")),
        "generator_model": router.model_name("bulk"),
        "critic_verdicts": critic_verdicts or [],
        "schema_valid": schema_valid,
        "accepted": accepted,
        "rejection_reason": rejection_reason,
        "created_at": now_iso(),
    }


def _rejected(cfg: Config, router: ModelRouter, meta_row: dict[str, Any], reason: str) -> dict[str, Any]:
    return _build_row(cfg, router, meta_row, record="" if cfg.is_schema_free else {}, schema_valid=cfg.is_schema_free, accepted=False, rejection_reason=reason)


async def _generate_one_safe(cfg: Config, router: ModelRouter, meta_row: dict[str, Any]) -> dict[str, Any]:
    """Run one point generation from its meta-prompt row, converting failure into a rejected row.

    asyncio.TaskGroup cancels sibling tasks on the first unhandled exception, so this boundary stops a
    single bad point from aborting the whole batch.
    """
    # A meta row that failed (or was edited down to nothing) rejects without spending model calls.
    if meta_row.get("error") or not meta_row.get("meta_prompt"):
        return _rejected(cfg, router, meta_row, f"Meta-prompt failed: {meta_row.get('error') or 'empty meta-prompt'}")
    try:
        make = _make_text if cfg.is_schema_free else _make_record
        record, schema_valid, rejection_reason = await make(cfg, router, meta_row["meta_prompt"])
        return await _finish_row(cfg, router, meta_row, record, schema_valid, rejection_reason)
    except Exception as exc:  # noqa: BLE001 - point-level failures should checkpoint as rejected rows.
        return _rejected(cfg, router, meta_row, f"Generation failed: {exc}")


async def _meta_prompt_batch(cfg: Config, router: ModelRouter, metas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Meta-prompt path with record_batch_size > 1: one call writes the records for several meta-prompts.

    Each record keeps its own meta row (lineage + meta-prompt); a failed meta row rejects without a call.
    """
    rows = [
        _rejected(cfg, router, meta_row, f"Meta-prompt failed: {meta_row.get('error') or 'empty meta-prompt'}")
        for meta_row in metas
        if meta_row.get("error") or not meta_row.get("meta_prompt")
    ]
    live = [meta_row for meta_row in metas if not meta_row.get("error") and meta_row.get("meta_prompt")]
    items = [{"id": f"r{position + 1}", "meta_prompt": meta_row["meta_prompt"]} for position, meta_row in enumerate(live)]
    if not items:
        return rows
    written, missing_reason = await _send_batch(cfg, router, cfg.prompts.generate_record_batch_prompt(cfg.description, cfg.schema, items))
    finished = await asyncio.gather(*(_finish_item(cfg, router, meta_row, written.get(spec["id"]), missing_reason) for meta_row, spec in zip(live, items)))
    return rows + list(finished)


async def _combined_batch(
    cfg: Config,
    router: ModelRouter,
    taxonomy: dict[str, Any],
    strategies: list[dict[str, Any]],
    indexes: list[int],
    situations: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Combined path: write one record per attempt in a single call, straight from the sampled mixes.

    No meta-prompt step: each attempt's lineage is sampled here (seeded per attempt, like the
    meta-prompt phase) and the model writes a one-line plan plus the record for every spec. The row's
    meta_prompt holds the plan + the sampled ingredients: what the record was built from, and what the
    critic judges it against. A record whose complexify coin came up is then rewritten by its own
    complexify call (record in, harder record out) before validation and critique, so the model has
    something concrete to make harder. Factors in generation.model_picked are left out of the specs and offered
    as options instead; the model's pick becomes that factor's lineage entry ("picked_by": "model").
    The full mix is still sampled first, so code-picked factors draw exactly what they would otherwise.
    """
    picked = cfg.generation.model_picked
    choices = [{"factor": factor, "options": level_options(taxonomy, factor, level)} for factor, level in picked.items()]
    rows: list[dict[str, Any]] = []
    metas: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    for index in indexes:
        meta_row = {"attempt_index": index, "strategy_id": "error", "taxonomy_mix": [], "meta_prompt": "", "complexified": False}
        try:
            lineage = _sample_lineage(cfg, taxonomy, strategies, index, 1)
        except Exception as exc:  # noqa: BLE001 - e.g. unsatisfiable never_combine rules.
            rows.append(_rejected(cfg, router, meta_row, f"Mix sampling failed: {exc}"))
            continue
        meta_row.update(strategy_id=lineage["strategy_id"], taxonomy_mix=lineage["taxonomy_mix"], complexified=lineage["harder"][0])
        meta_row["taxonomy_mix"] = [entry for entry in meta_row["taxonomy_mix"] if entry["factor"] not in picked]
        metas.append(meta_row)
        situation = (situations or {}).get(index)
        if situation:
            meta_row["situation"] = situation
        items.append({"id": f"r{len(items) + 1}", "mix": meta_row["taxonomy_mix"], **({"situation": situation} if situation else {})})
    if not items:
        return rows
    written, missing_reason = await _send_batch(cfg, router, cfg.prompts.combined_batch_prompt(cfg.description, cfg.schema, items, choices))
    async def finish(meta_row: dict[str, Any], item: dict[str, Any] | None) -> dict[str, Any]:
        _record_plan(meta_row, item, choices, taxonomy)
        if item is not None and meta_row["complexified"] and cfg.generation.complexify_check:
            if row := await _checked_complexify(cfg, router, meta_row, item):
                return row
        elif item is not None and meta_row["complexified"]:
            item = await _complexify_record(cfg, router, meta_row, item)
        return await _finish_item(cfg, router, meta_row, item, missing_reason)

    finished = await asyncio.gather(*(finish(meta_row, written.get(spec["id"])) for meta_row, spec in zip(metas, items)))
    return rows + list(finished)


async def _complexify_record(cfg: Config, router: ModelRouter, meta_row: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """Combined-path complexify: one call takes the written record and returns a harder version of it.

    The harder record replaces the original and goes through validation, repair and critique as usual.
    If there is no usable record to work from, or the call fails, the original is kept and the row is
    not marked complexified.
    """
    record = item.get("record")
    try:
        if not record:
            raise ValueError("no record to complexify")
        prompt = cfg.prompts.complexify_record_prompt(cfg.description, cfg.schema, meta_row["meta_prompt"], record)
        if cfg.is_schema_free:
            harder: Any = (await router.complete("bulk", prompt, system=cfg.prompts.SYSTEM_TEXT, task=TaskType.COMPLEXIFY)).strip()
        else:
            harder = await router.complete_json("bulk", prompt, system=cfg.prompts.SYSTEM_JSON, task=TaskType.COMPLEXIFY)
        if harder:
            return {**item, "record": harder}
    except Exception:  # noqa: BLE001 - a failed complexify keeps the record as written.
        pass
    meta_row["complexified"] = False
    return item


async def _checked_complexify(cfg: Config, router: ModelRouter, meta_row: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
    """Complexify with a check (generation.complexify_check): returns the finished row, or None when the record should go on as
    it was written, no longer marked complexified.

    The top-level property holding a checked field is taken from the original record and hidden from the reader, who fills the
    fields in from the rest. A miss is rewritten once with the reason. A rewrite that passes goes to a critic that is told about
    it; an edit of that critic is kept only if the reader still reaches the same values.
    """
    original, fields = item.get("record"), cfg.generation.complexify_check
    holders = {field.split(".")[0] for field in fields}
    tries = 0
    try:
        if not validate_record(cfg.schema, original, validator=cfg.validator)[0]:
            raise ValueError("the record as written is not valid")
        keep = {field: _field(original, field) for field in fields}
        schemas = {field: _field_schema(cfg.schema, field) for field in fields}

        async def misses(record: dict[str, Any]) -> str:
            shown = {key: value for key, value in record.items() if key not in holders}
            reply = await router.complete_json("critic", cfg.prompts.blind_read_prompt(cfg.description, schemas, shown), system=cfg.prompts.SYSTEM_JSON, task=TaskType.BLIND_READ)
            read = reply.get("fields") if isinstance(reply.get("fields"), dict) else {}
            return "; ".join(f"{field} read as {read.get(field)!r} instead of {value!r}" for field, value in keep.items() if read.get(field) != value)

        attempt, miss = None, ""
        for tries in (1, 2):
            prompt = cfg.prompts.complexify_checked_prompt(cfg.description, cfg.schema, meta_row["meta_prompt"], original, keep, attempt, miss)
            reply = await router.complete_json("bulk", prompt, system=cfg.prompts.SYSTEM_JSON, task=TaskType.COMPLEXIFY)
            harder = {**(reply.get("record") or {}), **{key: original[key] for key in holders}}
            if not validate_record(cfg.schema, harder, validator=cfg.validator)[0]:
                continue
            attempt, miss = harder, await misses(harder)
            if miss:
                continue
            record, verdicts, critic = harder, [], "off"
            if cfg.generation.critic:
                edited, accepted, _, verdicts = await _critic_loop(cfg, router, meta_row["meta_prompt"], harder, cfg.prompts.critique_hardened_prompt)
                critic = "left alone" if edited == harder else "edit dropped"
                if edited != harder and accepted and validate_record(cfg.schema, edited, validator=cfg.validator)[0] and not await misses(edited):
                    record, critic = edited, "edited"
            row = _build_row(cfg, router, meta_row, record=record, schema_valid=True, accepted=True, rejection_reason=None, critic_verdicts=verdicts)
            return {**row, "complexify_check": {"tries": tries, "critic": critic}}
    except Exception:  # noqa: BLE001 - like complexify itself: a failed step keeps the record as written.
        pass
    meta_row["complexified"] = False
    return None


def _field(record: dict[str, Any], path: str) -> Any:
    for key in path.split("."):
        record = record[key]
    return record


def _field_schema(schema: dict[str, Any], path: str) -> dict[str, Any]:
    for key in path.split("."):
        schema = schema["properties"][key]
    return schema


def _record_plan(meta_row: dict[str, Any], item: dict[str, Any] | None, choices: list[dict[str, Any]], taxonomy: dict[str, Any]) -> None:
    # Combined-path lineage: add the model-picked factors back (one entry per factor, taxonomy order, also
    # for a record missing from the response), then store the model's plan + the ingredients as the row's
    # meta_prompt, which the critic judges against.
    if choices:
        entries = {entry["factor"]: entry for entry in [*meta_row["taxonomy_mix"], *_picked_entries(item or {}, choices)]}
        meta_row["taxonomy_mix"] = [entries[factor["name"]] for factor in taxonomy["factors"] if factor["name"] in entries]
    if item is None:
        return
    plan = str(item.get("plan") or "").strip()
    situation = f"Situation: {meta_row['situation']}" if meta_row.get("situation") else ""
    meta_row["meta_prompt"] = "\n".join(filter(None, [plan, situation, "Sampled ingredients:", mix_text(meta_row["taxonomy_mix"])]))


def _picked_entries(item: dict[str, Any], choices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Lineage for model-picked factors: the option the model named, or the factor root if it named none.
    picks = item.get("picked") if isinstance(item.get("picked"), dict) else {}
    entries = []
    for choice in choices:
        factor, name = choice["factor"], str(picks.get(choice["factor"], "")).strip()
        option = find_option(choice["options"], name)
        if option is None:
            description = "model pick not among the offered options" if name else "no model pick (record missing or pick omitted)"
            option = {"name": name or "unpicked", "level": 0, "path": [factor], "description": description}
        entries.append({"factor": factor, "node": option["name"], "level": option["level"], "path": option["path"],
                        "description": option["description"], "picked_by": "model"})
    return entries


async def _send_batch(cfg: Config, router: ModelRouter, prompt: str) -> tuple[dict[str, dict[str, Any]], str]:
    """Send one batch prompt; return its items by id and the reason a missing item is rejected with."""
    try:
        response = await router.complete("bulk", prompt, system=cfg.prompts.SYSTEM_JSON, task=TaskType.GENERATE)
    except Exception as exc:  # noqa: BLE001 - a failed batch call rejects its attempts, not the run.
        return {}, f"Batch generation failed: {exc}"
    return {str(item.get("id")): item for item in _batch_items(response, "record")}, "Record missing from the batch response (or malformed in it)."


async def _finish_item(cfg: Config, router: ModelRouter, meta_row: dict[str, Any], item: dict[str, Any] | None, missing_reason: str) -> dict[str, Any]:
    """Validate, repair and critique one batched record on its own, so one bad item never sinks the batch."""
    if item is None:
        return _rejected(cfg, router, meta_row, missing_reason)
    record = item.get("record")
    if cfg.is_schema_free and not (isinstance(record, str) and record.strip()):
        return _rejected(cfg, router, meta_row, "Batch item has no text record.")
    try:
        if cfg.is_schema_free:
            checked = (record.strip(), True, None)
        else:
            checked = await _check_record(cfg, router, record, json.dumps(item, ensure_ascii=False))
        return await _finish_row(cfg, router, meta_row, *checked)
    except Exception as exc:  # noqa: BLE001 - point-level failures should checkpoint as rejected rows.
        return _rejected(cfg, router, meta_row, f"Generation failed: {exc}")


def _batch_items(text: str, field: str) -> list[dict[str, Any]]:
    """The {"id": ..., field: ...} items of a batch response (the first list in the JSON object).

    Long batch JSON sometimes breaks at one item (a dropped brace or opener) while every other item is
    fine, so a response that does not parse as a whole is salvaged item by item: each `{"id": ...`
    object is decoded on its own and a malformed item loses only itself, never the batch.
    """
    try:
        parsed = extract_json_object(text)
        items = next((value for value in parsed.values() if isinstance(value, list)), None) if isinstance(parsed, dict) else None
    except ValueError:
        items = None
    if not isinstance(items, list):
        decoder = json.JSONDecoder()
        items = []
        for match in re.finditer(r'\{\s*"id"\s*:', text):
            try:
                items.append(decoder.raw_decode(text, match.start())[0])
            except json.JSONDecodeError:
                continue
    return [item for item in items if isinstance(item, dict) and field in item]


async def _finish_row(
    cfg: Config,
    router: ModelRouter,
    meta_row: dict[str, Any],
    record: Any,
    schema_valid: bool,
    rejection_reason: str | None,
) -> dict[str, Any]:
    # Shared tail of both record paths: build the row, then critique/refine a structurally valid record
    # (or accept it as is when generation.critic is off). Applies to JSON and free-text records alike.
    row = _build_row(cfg, router, meta_row, record=record, schema_valid=schema_valid, accepted=False, rejection_reason=rejection_reason)
    if not schema_valid:
        return row
    if not cfg.generation.critic:
        row["accepted"] = True
        return row
    row["record"], row["accepted"], row["rejection_reason"], row["critic_verdicts"] = await _critic_loop(cfg, router, meta_row["meta_prompt"], record)
    if not cfg.is_schema_free:
        row["schema_valid"] = validate_record(cfg.schema, row["record"], validator=cfg.validator)[0]
        if not row["schema_valid"]:
            row["accepted"] = False
            row["rejection_reason"] = "Record failed schema validation after critique refinement."
    return row


async def _make_meta_prompts(
    cfg: Config, router: ModelRouter, specs: list[tuple[list[dict[str, Any]], int]], situations: list[str | None] | None = None
) -> list[list[str]]:
    """Meta-prompt lists for (mix, count) specs: one meta_prompt call for a single mix, or one batched call
    covering every mix (meta_batch_size > 1). A mix missing from a batched reply gets no meta-prompts."""

    def clean(values: Any) -> list[str]:
        # Every non-blank meta-prompt is kept (each one becomes its own attempt); blanks and non-strings drop.
        return [text.strip() for text in values or [] if isinstance(text, str) and text.strip()]

    if len(specs) == 1 and not any(situations or []):
        mix, count = specs[0]
        prompt = cfg.prompts.meta_prompt_prompt(cfg.description, cfg.schema, mix, count)
        response = await router.complete_json("bulk", prompt, system=cfg.prompts.SYSTEM_JSON, task=TaskType.META_PROMPT)
        return [clean(response.get("meta_prompts"))]
    items = [{"id": f"m{position + 1}", "mix": mix, "count": count, **({"situation": situations[position]} if situations and situations[position] else {})}
             for position, (mix, count) in enumerate(specs)]
    prompt = cfg.prompts.meta_prompt_batch_prompt(cfg.description, cfg.schema, items)
    response = await router.complete("bulk", prompt, system=cfg.prompts.SYSTEM_JSON, task=TaskType.META_PROMPT)
    written = {str(item.get("id")): item for item in _batch_items(response, "meta_prompts")}
    return [clean(written.get(item["id"], {}).get("meta_prompts")) for item in items]


async def _complexify(cfg: Config, router: ModelRouter, meta_prompt: str) -> str:
    # Sampled per attempt (the complexify coin) so the final set mixes simple and difficult items.
    response = await router.complete_json(
        "bulk",
        cfg.prompts.complexify_prompt(cfg.description, meta_prompt),
        system=cfg.prompts.SYSTEM_JSON,
        task=TaskType.COMPLEXIFY,
    )
    return response.get("meta_prompt") or meta_prompt


async def _make_record(cfg: Config, router: ModelRouter, meta_prompt: str) -> tuple[Any, bool, str | None]:
    """Generate a JSON record from a meta-prompt; _check_record validates (and repairs) it."""
    raw_response = await router.complete(
        "bulk",
        cfg.prompts.generate_record_prompt(cfg.description, cfg.schema, meta_prompt),  # type: ignore[arg-type]
        system=cfg.prompts.SYSTEM_JSON,
        task=TaskType.GENERATE,
    )
    try:
        record = extract_json_object(raw_response)
    except Exception as exc:
        return await _check_record(cfg, router, None, raw_response, str(exc))
    return await _check_record(cfg, router, record, raw_response)


async def _check_record(cfg: Config, router: ModelRouter, record: Any, raw: str, error: str | None = None) -> tuple[Any, bool, str | None]:
    """Validate a parsed JSON record against the schema and give one repair attempt on failure.

    Returns (record, schema_valid, rejection_reason). `error` carries a parse failure (record None) into
    the repair prompt. The repair pass is the only place we re-ask the model after a parse/validation
    miss; persistent failures become a rejected row.
    """
    if error is None:
        valid, error = validate_record(cfg.schema, record, validator=cfg.validator)
        if valid:
            return record, True, None

    # Give the model one tightly scoped repair attempt before rejecting.
    try:
        repaired = await router.complete_json(
            "bulk",
            cfg.prompts.repair_json_prompt(cfg.schema, raw, error or "schema validation failed"),  # type: ignore[arg-type]
            system=cfg.prompts.SYSTEM_JSON,
            task=TaskType.REPAIR,
        )
        valid, repair_error = validate_record(cfg.schema, repaired, validator=cfg.validator)
        return repaired, valid, None if valid else repair_error
    except Exception as exc:
        return record, False, f"JSON repair failed: {exc}"


async def _make_text(cfg: Config, router: ModelRouter, meta_prompt: str) -> tuple[str, bool, str | None]:
    """Generate a free-text data point. Text has no schema, so it is always structurally valid."""
    text = await router.complete(
        "bulk",
        cfg.prompts.generate_text_prompt(cfg.description, meta_prompt),
        system=cfg.prompts.SYSTEM_TEXT,
        task=TaskType.GENERATE,
    )
    return text.strip(), True, None


async def _critic_loop(
    cfg: Config,
    router: ModelRouter,
    meta_prompt: str,
    record: Any,
    critique_prompt: Any = None,  # another critic prompt than cfg.prompts.critique_prompt (complexify_check)
) -> tuple[Any, bool, str | None, list[dict[str, Any]]]:
    """Critique, refine, and critique again, at most max_refine_attempts refines; shared by JSON and text.

    Every refined record is critiqued before it can be accepted, so the loop always ends on a verdict.
    A rejecting critic may also return "revised", a corrected record: when it is structurally valid it
    is accepted as is (the critic wrote it against its own findings), which skips the refine call and
    the re-critique. Such a fix shows up as an accepted row whose last verdict is "reject". The other
    mode-specific parts are the prompts and that a JSON refine re-validates against the schema (a
    refine that breaks the schema rejects the point). Returns (record, accepted, reason, verdicts).
    """
    schema_free = cfg.is_schema_free

    async def critique(current: Any) -> dict[str, Any]:
        prompt = (
            cfg.prompts.critique_text_prompt(cfg.description, meta_prompt, str(current))
            if schema_free
            else (critique_prompt or cfg.prompts.critique_prompt)(cfg.description, cfg.schema, meta_prompt, current)
        )
        return await router.complete_json("critic", prompt, system=cfg.prompts.SYSTEM_JSON, task=TaskType.SEMANTIC_CRITIC)

    async def refine(current: Any, explanation: str) -> tuple[Any, str | None]:
        # Returns (revised, error). Text refine never errors here; JSON refine reports a schema miss.
        if schema_free:
            text = await router.complete(
                "bulk",
                cfg.prompts.refine_text_prompt(cfg.description, meta_prompt, str(current), explanation),
                system=cfg.prompts.SYSTEM_TEXT,
                task=TaskType.REFINE,
            )
            return text.strip(), None
        revised = await router.complete_json(
            "bulk",
            cfg.prompts.refine_record_prompt(cfg.schema, meta_prompt, current, explanation),
            system=cfg.prompts.SYSTEM_JSON,
            task=TaskType.REFINE,
        )
        valid, error = validate_record(cfg.schema, revised, validator=cfg.validator)
        return revised, None if valid else error

    def usable(fix: Any) -> bool:
        if schema_free:
            return isinstance(fix, str) and bool(fix.strip())
        return fix is not None and validate_record(cfg.schema, fix, validator=cfg.validator)[0]

    verdicts: list[dict[str, Any]] = []
    current = record
    for refines in range(cfg.generation.max_refine_attempts + 1):
        verdict = await critique(current)
        fix = verdict.pop("revised", None)
        verdicts.append(verdict)
        if verdict.get("verdict") == "accept":
            return current, True, None, verdicts
        if usable(fix):
            return fix.strip() if schema_free else fix, True, None, verdicts
        if refines == cfg.generation.max_refine_attempts:
            break
        try:
            current, error = await refine(current, verdict.get("explanation", ""))
        except Exception as exc:  # noqa: BLE001 - a failed refine call rejects this point.
            return current, False, f"Refinement failed: {exc}", verdicts
        if error is not None:  # JSON refinement produced a schema-invalid record.
            return current, False, error, verdicts
    return current, False, verdicts[-1].get("explanation", "Critic rejected record."), verdicts
