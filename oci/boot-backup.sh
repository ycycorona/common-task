#!/usr/bin/env bash
# free-arm 引导卷滚动备份（L2）：实例主体建 INCREMENTAL 卷备份 → 等 AVAILABLE → 只删该卷旧的 AVAILABLE 备份到 KEEP 份。
# 用法：oci/boot-backup.sh --compartment <ocid> --boot-volume <ocid> [--keep N] [--state-dir DIR]
#       oci/boot-backup.sh --self-test     # 不碰 OCI：校验参数与保留排序
# 配置：参数优先；也可用 OCI_BACKUP_COMPARTMENT / OCI_BACKUP_BOOT_VOLUME / KEEP（默认 2）/ OCI_BACKUP_STATE_DIR。
#       tenancy(compartment) 与引导卷 OCID 一律不写进仓库；凭据只走 IMDS 实例主体（会话 token 1 h 就过期）。
# 退出码：0 成功 / 另一轮在跑 / 今天已成功；1 OCI 调用失败；2 参数或环境错误；3 免费槽位已满（5）；4 备份未 AVAILABLE。
# 依赖：oci CLI、jq。IAM 需 inspect volumes + manage boot-volume-backups（见 README）。
set -uo pipefail

KEEP=${KEEP:-2}
STATE=${OCI_BACKUP_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/free-arm-backup}
COMPARTMENT=${OCI_BACKUP_COMPARTMENT:-}
BOOT_VOLUME=${OCI_BACKUP_BOOT_VOLUME:-}
MAX_WAIT=${OCI_BACKUP_MAX_WAIT:-21600}   # 等 AVAILABLE 的上限（秒），6 h
FREE_SLOTS=5
RETRIES=3
MODE=run

usage() { sed -n '2,8p' "$0"; }
die() { local code=$1; shift; printf '错误：%s\n' "$*" >&2; exit "$code"; }
info() { printf '%s\n' "$*"; }

# 纯函数：把 `boot-volume-backup list --output json` 的 data 按 time-created 从新到旧排，
# 输出超出 KEEP 份的旧备份 id。只认 AVAILABLE —— CREATING/REQUEST_RECEIVED/FAULTY 永不进清单。
plan_deletions() {
    jq -r --argjson keep "$KEEP" '
        [ .data[] | select(."lifecycle-state" == "AVAILABLE") ]
        | sort_by(."time-created") | reverse
        | .[$keep:]
        | .[].id
    '
}

fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }

self_test() {
    local fx got rc
    command -v jq >/dev/null || { echo '错误：缺 jq' >&2; exit 2; }
    fx='{"data":[
      {"id":"b-oldest","time-created":"2026-11-01T00:00:00Z","lifecycle-state":"AVAILABLE"},
      {"id":"b-faulty","time-created":"2026-11-09T00:00:00Z","lifecycle-state":"FAULTY"},
      {"id":"b-older","time-created":"2026-11-08T00:00:00Z","lifecycle-state":"AVAILABLE"},
      {"id":"b-creating","time-created":"2026-11-10T00:00:00Z","lifecycle-state":"CREATING"},
      {"id":"b-newest","time-created":"2026-11-15T00:00:00Z","lifecycle-state":"AVAILABLE"}
    ]}'
    # 每个用例在管道的子 shell 里改 KEEP，避免泄漏到后面的用例
    got=$(printf '%s' "$fx" | { KEEP=2; plan_deletions; })
    [[ $got == b-oldest ]] || fail "KEEP=2 应只删最旧的 AVAILABLE b-oldest（得到：${got:-空}）"
    got=$(printf '%s' "$fx" | { KEEP=3; plan_deletions; })
    [[ -z $got ]] || fail "KEEP=3 不该删任何（得到：$got）"
    got=$(printf '%s' "$fx" | { KEEP=1; plan_deletions; } | tr '\n' ' ')
    [[ $got == 'b-older b-oldest ' ]] || fail "KEEP=1 应按创建时间删 b-older、b-oldest（得到：$got）"
    got=$(printf '%s' "$fx" | { KEEP=2; plan_deletions; } | grep -cE 'faulty|creating')
    [[ $got == 0 ]] || fail '非 AVAILABLE 的备份进了删除清单'
    # 参数校验必须在任何 OCI 调用之前（本机无凭据也要能跑）
    "$0" --keep 0 >/dev/null 2>&1; rc=$?
    [[ $rc == 2 ]] || fail "--keep 0 应退出 2（实际 $rc）"
    "$0" --compartment ocid1.compartment.oc1..example >/dev/null 2>&1; rc=$?
    [[ $rc == 2 ]] || fail "缺 --boot-volume 应退出 2（实际 $rc）"
    grep -q 'ocid1\.bootvolume\.' "$0" && fail '脚本里不该出现硬编码引导卷 OCID'
    info 'self-test ok：保留排序、AVAILABLE 过滤、参数校验'
}

while [[ $# -gt 0 ]]; do
    case $1 in
        --compartment) COMPARTMENT=${2:?--compartment 需要一个 OCID}; shift 2 ;;
        --boot-volume) BOOT_VOLUME=${2:?--boot-volume 需要一个 OCID}; shift 2 ;;
        --keep) KEEP=${2:?--keep 需要一个数字}; shift 2 ;;
        --state-dir) STATE=${2:?--state-dir 需要一个目录}; shift 2 ;;
        --self-test) MODE=self_test; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die 2 "未知参数：$1（--help 看用法）" ;;
    esac
done

[[ $KEEP =~ ^[0-9]+$ ]] && (( KEEP >= 1 )) || die 2 "--keep 必须是 >=1 的整数（当前：$KEEP）"
[[ $MAX_WAIT =~ ^[0-9]+$ ]] && (( MAX_WAIT >= 60 )) || die 2 "OCI_BACKUP_MAX_WAIT 必须是 >=60 的秒数"
[[ $MODE == self_test ]] && { self_test; exit 0; }
[[ -n $COMPARTMENT ]] || die 2 '缺 --compartment（或 OCI_BACKUP_COMPARTMENT）；OCID 不从仓库里读'
[[ -n $BOOT_VOLUME ]] || die 2 '缺 --boot-volume（或 OCI_BACKUP_BOOT_VOLUME）；OCID 不从仓库里读'
command -v jq >/dev/null || die 2 '缺 jq'
command -v oci >/dev/null || die 2 '缺 oci CLI'

export OCI_CLI_AUTH=instance_principal
mkdir -p "$STATE" || die 2 "建不了状态目录：$STATE"
exec 9>"$STATE/lock" || die 2 "打不开锁文件：$STATE/lock"
flock -n 9 || { info "另一轮正在跑（$STATE/lock），本轮跳过"; exit 0; }

TODAY=$(date -u +%Y%m%d)
if [[ -f $STATE/last-success ]] && [[ $(date -u -r "$STATE/last-success" +%Y%m%d) == "$TODAY" ]]; then
    info "今天（UTC $TODAY）已成功备份过，跳过；上次：$(cat "$STATE/last-success")"
    exit 0
fi

list_backups() {
    oci bv boot-volume-backup list --compartment-id "$COMPARTMENT" --boot-volume-id "$BOOT_VOLUME" \
        --all --output json
}

# 今天（UTC）创建的备份 id；没有则输出空。用于重复运行时不重复建。
today_id() {
    jq -r --arg p "free-arm-boot-$TODAY" \
        '[ .data[] | select((."display-name" // "") | startswith($p)) ]
         | sort_by(."time-created") | last | .id // empty' <<<"${1:-}"
}

create_backup() {  # stdout: 新备份 id；失败非 0，stderr 落 $STATE/last-error
    oci bv boot-volume-backup create --boot-volume-id "$BOOT_VOLUME" --type INCREMENTAL \
        --display-name "$1" --wait-for-state AVAILABLE \
        --max-wait-seconds "$MAX_WAIT" --wait-interval-seconds 30 \
        --output json 2>"$STATE/last-error" | jq -r '.data.id // empty'
}

# 1) 现状：查询失败（权限/网络）就明确退出，绝不猜
json=$(list_backups 2>"$STATE/last-error")
if (( $? != 0 )) || [[ -z $json ]]; then
    die 1 "查询卷备份失败（查 IAM：inspect volumes + boot-volume-backups）：
$(tail -3 "$STATE/last-error")"
fi

avail=$(jq -r '[ .data[] | select(."lifecycle-state" == "AVAILABLE") ] | length' <<<"$json")
inflight=$(jq -r '[ .data[] | select(."lifecycle-state" == "CREATING" or ."lifecycle-state" == "REQUEST_RECEIVED") ] | length' <<<"$json")
[[ $avail =~ ^[0-9]+$ && $inflight =~ ^[0-9]+$ ]] || die 1 '解析卷备份列表失败'
info "现状：AVAILABLE $avail 份，进行中 $inflight 份（KEEP=$KEEP，免费槽位 $FREE_SLOTS）"

# 2) 免费槽位（按个数，boot+block 合计）满了就停：不建、也不删别人的备份
if (( avail + inflight >= FREE_SLOTS )); then
    die 3 "免费卷备份槽位已满：AVAILABLE $avail + 进行中 $inflight ≥ $FREE_SLOTS，需人工删一份后重跑；本轮不创建也不删除"
fi

# 3) 创建并等 AVAILABLE：失败重试 3 次（30s/120s/300s），每次重试前先查今天是否已经有备份，避免重复建
attempt=0
id=
while :; do
    attempt=$((attempt + 1))
    id=$(today_id "$json")
    if [[ -n $id ]]; then
        info "今天已有备份 $id，复用（不重复创建）"
        break
    fi
    name="free-arm-boot-$TODAY-$(date -u +%H%M%SZ)"
    if id=$(create_backup "$name"); [[ -n $id ]]; then
        info "已创建：$id（已到 AVAILABLE）"
        break
    fi
    id=
    json=$(list_backups 2>/dev/null) || json='{"data":[]}'
    if [[ -n $(today_id "$json") ]]; then
        info '创建返回非零，但今天已有备份；按复用处理'
        continue
    fi
    (( attempt >= RETRIES )) && die 1 "创建卷备份失败（$RETRIES 次，最后错误见 $STATE/last-error）：
$(tail -3 "$STATE/last-error" 2>/dev/null)"
    back=$(( 30 * 4 ** (attempt - 1) ))
    info "第 $attempt 次创建失败，${back}s 后重试：$(tail -1 "$STATE/last-error" 2>/dev/null)"
    sleep "$back"
done

# 4) 只有新份确实 AVAILABLE 才动旧份
json=$(list_backups 2>"$STATE/last-error") || die 1 "复查失败：$(tail -3 "$STATE/last-error")"
state=$(jq -r --arg i "$id" '.data[] | select(.id == $i) | ."lifecycle-state"' <<<"$json")
if [[ $state != AVAILABLE ]]; then
    die 4 "备份 $id 当前状态 ${state:-未知}，不是 AVAILABLE；本轮不删旧份，下一轮再看"
fi

# 5) 清旧：按 time-created 从旧到新，只删本卷 AVAILABLE 的，删到剩 KEEP 份
deleted=0
plan_deletions <<<"$json" >"$STATE/last-plan" || die 1 '解析待删除清单失败'
mapfile -t doomed_arr <"$STATE/last-plan"
for old in "${doomed_arr[@]}"; do
    [[ -n $old ]] || continue
    if oci bv boot-volume-backup delete --boot-volume-backup-id "$old" --force 2>"$STATE/last-error"; then
        info "已删除旧备份：$old"
        deleted=$((deleted + 1))
    else
        die 1 "删除旧备份 $old 失败（新备份 $id 已 AVAILABLE，可安全重跑）：
$(tail -3 "$STATE/last-error")"
    fi
done

# 6) 成功 marker：只在真正成功后写；失败路径不写、也不删旧份
date -u +%FT%TZ >"$STATE/last-success" || die 1 "写 marker 失败：$STATE/last-success"
info "成功：新备份 $id AVAILABLE，清理 $deleted 份旧备份，保留 $KEEP 份；marker $STATE/last-success"
