# 历史 Codex CLI 批次复核

[当前 EPCC 运行指南](../../evaluation/workloads/SAMPLING.md#采样入口与范围) · [历史验收与复算](results/codex/ACCEPTANCE.md#离线复算)

该批使用 ChatGPT 登录、`codex-cli 0.177.4`、`gpt-6.1-sol` 和 `high`。原采样规则可用 `git show 4ebf9e49:improvements/current/ADJUSTMENTS.md` 查阅。Maven TVCache 出现 CLI 内部重连，无法核实底层请求次数。两路已完成终验，六路中断，整批完整轨迹 0/24。保留登记、失败回执和清理证据，不续采，不纳入 Flash 批次。

旧登记只用于离线复算。统一入口的 `register`、`probe` 和 `sample` 已切换到 EPCC。以下命令不读取登录文件、不调用模型。缺图时预期返回 1，五张表均须与原验收一致。

~~~bash
set -eu
B=/var/tmp/idax-codex-apU1pA5Z
out="$B/recheck-$(date +%s%N)"
rc=0
evaluation/run.sh rollout "$B" audit "$out" || rc=$?
test "$rc" -eq 1
test ! -e "$B/frozen" && test ! -e "$B/audit"
for name in manifest failures failed_paths queue_errors probe; do
    sudo -n cmp "$out/$name.csv" "improvements/rollouts/results/codex/$name.csv"
done
~~~
