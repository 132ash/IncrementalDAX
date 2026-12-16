#!/usr/bin/env bash
# Run one stage at a time. Only "sample" contacts the model.
set -euo pipefail
cd "$(dirname "$0")/.."
usage() {
    echo "Usage: $0 ablation prepare|check|run|report [--batch NAME ...]" >&2
    echo "Usage: $0 prepare|check|report  or  $0 plan|sample|inspect|compile|replay xarray|hf|c4 grpo|bpo|tvcache" >&2
    exit 2
}
stage=${1:-}
short=${2:-}
strategy=${3:-}
provider=${DAG_PROVIDER:-epcc}
case $provider in
    deepseek) key_name=DEEPSEEK_API_KEY; default_out=dag4 ;;
    epcc) key_name=EPCC_API_KEY; default_out=epcc ;;
    *) echo "DAG_PROVIDER must be deepseek or epcc" >&2; exit 2 ;;
esac
batch=${DAG_BATCH:-$default_out}
out=${DAG_OUT:-evaluation/.artifacts/$batch}
oracle=${DAG_ORACLE:-$out/oracle}
target=${DAG_TARGET:-evaluation/.artifacts/$default_out/target.json}
rounds=${DAG_ROUNDS:-2}
python=(/usr/bin/python3 -B)
as_root=(sudo -n "${python[@]}")
if [[ $stage == ablation || ( $stage == report && -z ${DAG_OUT:-} && -z ${DAG_BATCH:-} ) ]]; then
    if [[ $stage == ablation ]]; then
        [[ $# -ge 2 ]] || usage
        shift
        stage=$1
    fi
    shift
    target=${DAG_TARGET:-evaluation/.artifacts/systems-20261214/target.json}
    if [[ $stage == prepare ]]; then
        for arg in "$@"; do
            if [[ $arg == --cases || $arg == --cases=* ]]; then
                exec "${as_root[@]}" \
                    -m evaluation.ablation.run "$stage" --target "$target" "$@"
            fi
        done
    fi
    case $stage in
        prepare)
            exec "${as_root[@]}" -m evaluation.rollout.prepare_images --ablation --target "$target" \
                --task hf-model-inference --task reshard-c4-data --task pydata__xarray-6992 "$@" ;;
        check|run)
            exec "${as_root[@]}" -m evaluation.ablation.run "$stage" --target "$target" "$@" ;;
        report)
            exec "${as_root[@]}" -m evaluation.ablation.report "$@" ;;
        *) usage ;;
    esac
fi
if [[ $stage == prepare || $stage == check ]]; then
    [[ $# == 1 ]] || usage
    options=()
    if [[ $stage == check ]]; then options+=(--check); fi
    exec "${as_root[@]}" -m evaluation.rollout.prepare_images --target "$target" \
        --task pydata__xarray-6992 --task hf-model-inference --task reshard-c4-data "${options[@]}"
fi
if [[ $stage == report ]]; then
    [[ $# == 1 ]] || usage
    exec "${as_root[@]}" -m evaluation.rollout.dag_report "$out" --sampling-root evaluation/.artifacts/sampling \
        --oracle-root "$oracle" --wait zero --csv "$out/metrics.csv"
fi
[[ $# == 3 ]] || usage
extra=()
case $short in
    xarray) task=pydata__xarray-6992
        extra=(--repo-guidance --reasoning-effort high) ;;
    hf) task=hf-model-inference ;;
    c4) task=reshard-c4-data ;;
    *) usage ;;
esac
base=evaluation/.artifacts/sampling/$task
cold=$short-$batch-g1
branch=$short-$batch-b1
case $strategy in
    grpo) id=$cold; shape=(--strategy cold-grpo --history-guide --max-snapshots 0) ;;
    bpo) id=$branch; shape=(--strategy bpo --dag-guide --branch-turn 2 --max-snapshots 1) ;;
    tvcache) id=$cold-oracle ;;
    *) usage ;;
esac
campaign=$base/$id/frozen/campaign.json
if [[ $strategy == tvcache ]]; then
    campaign=$oracle/$short/campaign.json
fi
case $stage in
    sample|plan)
        [[ $strategy != tvcache ]] || usage
        collect=(evaluation/workloads/tools/live_sample_rollouts.py --task "$task" --campaign-id "$id"
                 --provider-profile "evaluation/workloads/profiles/v2/$provider.json"
                 --group-size 4 "${shape[@]}" "${extra[@]}")
        # A fresh checkout can inspect defaults before configuring its first host.
        # Always validate an explicit target, including on the planning path.
        if [[ $stage == sample || -n ${DAG_TARGET:-} || -e $target ]]; then
            collect+=(--target "$target")
        fi
        if [[ $stage == plan ]]; then
            exec "${python[@]}" "${collect[@]}" --dry-run
        fi
        if [[ -z ${!key_name:-} ]]; then
            echo "Export $key_name in the current shell before sampling." >&2
            exit 2
        fi
        exec sudo -n --preserve-env="$key_name" "${python[@]}" "${collect[@]}" --online ;;
    inspect)
        [[ $strategy != tvcache ]] || usage
        exec "${as_root[@]}" -m evaluation.rollout.capture_report --capture "$base/$id" --summary ;;
    compile)
        [[ $strategy == tvcache ]] || usage
        exec "${as_root[@]}" -m evaluation.rollout.offline_prefix --campaign "$base/$cold/frozen/campaign.json" \
            --from-guide --output "$oracle/$short" ;;
    replay)
        [[ $rounds == 1 || $rounds == 2 ]] || usage
        order=agentenv-upstream,idax-full
        case $short-$strategy in
            xarray-bpo|hf-grpo|hf-tvcache|c4-bpo) order=idax-full,agentenv-upstream ;;
        esac
        exec "${as_root[@]}" evaluation/AgentSandboxBench/scripts/run_evaluation_matrix.py \
            --campaign "$campaign" --target "$target" --backends "$order" --rounds "$rounds" \
            --wait zero --checkpoint-pause-ms 100 --monitor-profile light --execute --output "$out/$short-$strategy" ;;
    *) usage ;;
esac
