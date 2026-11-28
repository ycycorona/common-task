#!/usr/bin/env bash
# free-arm 引导卷滚动备份（L2）：实例主体建 INCREMENTAL 卷备份 → 等 AVAILABLE → 只删该卷旧的 AVAILABLE 备份到 KEEP 份。
# 用法：oci/boot-backup.sh --compartment <ocid> --boot-volume <ocid> [--keep N] [--state-dir DIR]
#       oci/boot-backup.sh --self-test     # 不碰 OCI：校验参数与保留排序
# 配置：参数优先；也可用 OCI_BACKUP_COMPARTMENT / OCI_BACKUP_BOOT_VOLUME / KEEP（默认 2）/ OCI_BACKUP_STATE_DIR。
#       保护项（永不删，且不占 KEEP）：OCI_BACKUP_PROTECTED_IDS / OCI_BACKUP_PROTECTED_NAMES，逗号分隔，名称按 display-name 全等匹配。
#       tenancy(compartment) 与引导卷 OCID 一律不写进仓库；凭据只走 IMDS 实例主体（会话 token 1 h 就过期）。
# 退出码：0 成功 / 另一轮在跑 / 今天已成功；1 OCI 调用失败；2 参数或环境错误；3 免费槽位已满（5）；4 备份未 AVAILABLE。
# 依赖：oci CLI、jq。IAM 需 inspect volumes + manage boot-volume-backups（见 README）。
set -uo pipefail

KEEP=${KEEP:-2}
STATE=${OCI_BACKUP_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/free-arm-backup}
COMPARTMENT=${OCI_BACKUP_COMPARTMENT:-}
BOOT_VOLUME=${OCI_BACKUP_BOOT_VOLUME:-}
MAX_WAIT=${OCI_BACKUP_MAX_WAIT:-21600}   # 等 AVAILABLE 的上限（秒），6 h
PROTECTED_IDS=${OCI_BACKUP_PROTECTED_IDS:-}
PROTECTED_NAMES=${OCI_BACKUP_PROTECTED_NAMES:-}
FREE_SLOTS=5
RETRIES=3
MODE=run

usage() { sed -n '2,8p' "$0"; }
die() { local code=$1; shift; printf '错误：%s\n' "$*" >&2; exit "$code"; }
info() { printf '%s\n' "$*"; }

# 纯函数：把 `boot-volume-backup list --output json` 的 data 按 time-created 从新到旧排，
# 输出超出 KEEP 份的旧备份 id。只认 AVAILABLE —— CREATING/REQUEST_RECEIVED/FAULTY 永不进清单。
# 保护项（id 或 display-name 命中）先摘掉，再数 KEEP，所以 KEEP 只作用于非保护的 AVAILABLE。
plan_deletions() {
    jq -r --argjson keep "$KEEP" --arg ids "$PROTECTED_IDS" --arg names "$PROTECTED_NAMES" '
        def csv: split(",") | map(gsub("^\\s+|\\s+$"; "")) | map(select(. != ""));
        ($ids | csv) as $pids
        | ($names | csv) as $pnames
        | [ .data[] | select(."lifecycle-state" == "AVAILABLE")
            | select(.id as $i | ($pids | index($i)) == null)
            | select((."display-name" // "") as $n | ($pnames | index($n)) == null) ]
        | sort_by(."time-created") | reverse
        | .[$keep:]
        | .[].id
    '
}

# 纯函数：列出对不上任何备份（id 或 display-name）的保护项。对不上就停，避免拼错名字后基线被当成旧份删掉。
missing_protections() {
    jq -r --arg ids "$PROTECTED_IDS" --arg names "$PROTECTED_NAMES" '
        def csv: split(",") | map(gsub("^\\s+|\\s+$"; "")) | map(select(. != ""));
        .data as $d
        | ($ids | csv) as $pids
        | ($names | csv) as $pnames
        | [ $d[].id ] as $all_ids
        | [ $d[] | ."display-name" // "" ] as $all_names
        | ([ $pids[] | . as $p | select(($all_ids | index($p)) == null) | "id " + $p ]
           + [ $pnames[] | . as $p | select(($all_names | index($p)) == null) | "name " + $p ])
        | .[]
    '
}

fail() { printf 'FAIL %s\n' "$*" >&2; exit 1; }

# 今天（UTC）创建、还可能复用的备份 id；没有则输出空。用于重复运行时不重复建。
# TERMINATED/TERMINATING/FAULTY 不复用：删掉的旧份会在列表里留一阵，复用它只会空等一轮。
today_id() {
    jq -r --arg p "free-arm-boot-$TODAY" \
        '[ .data[] | select((."display-name" // "") | startswith($p))
                   | select(."lifecycle-state" | IN("AVAILABLE", "CREATING", "REQUEST_RECEIVED")) ]
         | sort_by(."time-created") | last | .id // empty' <<<"${1:-}"
}

self_test() {
    local fx got rc
    command -v jq >/dev/null || { echo '错误：缺 jq' >&2; exit 2; }
    fx='{"data":[
      {"id":"b-oldest","display-name":"baseline","time-created":"2026-11-01T00:00:00Z","lifecycle-state":"AVAILABLE"},
      {"id":"b-faulty","display-name":"f","time-created":"2026-11-09T00:00:00Z","lifecycle-state":"FAULTY"},
      {"id":"b-older","display-name":"free-arm-boot-older","time-created":"2026-11-08T00:00:00Z","lifecycle-state":"AVAILABLE"},
      {"id":"b-creating","display-name":"c","time-created":"2026-11-10T00:00:00Z","lifecycle-state":"CREATING"},
      {"id":"b-newest","display-name":"free-arm-boot-newest","time-created":"2026-11-15T00:00:00Z","lifecycle-state":"AVAILABLE"}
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
    # 保护项：不删、且不占 KEEP 名额（KEEP=2 时两个非保护 AVAILABLE 正好留下）
    got=$(printf '%s' "$fx" | { KEEP=2; PROTECTED_IDS=b-oldest; plan_deletions; })
    [[ -z $got ]] || fail "保护 id 时 KEEP=2 不该删任何（得到：$got）"
    got=$(printf '%s' "$fx" | { KEEP=1; PROTECTED_IDS=' b-oldest , '; plan_deletions; } | tr '\n' ' ')
    [[ $got == 'b-older ' ]] || fail "保护 id（带空格）时 KEEP=1 只该删 b-older（得到：$got）"
    got=$(printf '%s' "$fx" | { KEEP=1; PROTECTED_NAMES=free-arm-boot-older; plan_deletions; } | tr '\n' ' ')
    [[ $got == 'b-oldest ' ]] || fail "保护 display-name 时 KEEP=1 只该删 b-oldest（得到：$got）"
    got=$(printf '%s' "$fx" | { KEEP=1; PROTECTED_IDS=b-oldest; PROTECTED_NAMES=free-arm-boot-older; plan_deletions; })
    [[ -z $got ]] || fail "两个都保护时 KEEP=1 不该删任何（得到：$got）"
    got=$(printf '%s' "$fx" | { PROTECTED_IDS=b-oldest; PROTECTED_NAMES=free-arm-boot-older; missing_protections; })
    [[ -z $got ]] || fail "已存在的保护项不该报缺（得到：$got）"
    got=$(printf '%s' "$fx" | { PROTECTED_IDS='b-nope, b-oldest'; PROTECTED_NAMES=typo; missing_protections; } | tr '\n' ' ')
    [[ $got == 'id b-nope name typo ' ]] || fail "对不上的保护项应被列出（得到：$got）"
    # 今天已删掉的备份（TERMINATED）不能被当成“今天已有备份”复用，否则当天再也建不出新的
    fx_today='{"data":[
      {"id":"t-dead","display-name":"free-arm-boot-20261128-010000Z","time-created":"2026-11-28T01:00:00Z","lifecycle-state":"TERMINATED"},
      {"id":"t-live","display-name":"free-arm-boot-20261128-020000Z","time-created":"2026-11-28T02:00:00Z","lifecycle-state":"CREATING"},
      {"id":"t-faulty","display-name":"free-arm-boot-20261128-030000Z","time-created":"2026-11-28T03:00:00Z","lifecycle-state":"FAULTY"}
    ]}'
    got=$({ TODAY=20261128; today_id "$fx_today"; })
    [[ $got == t-live ]] || fail "today_id 应只复用未死的备份（得到：${got:-空}）"
    got=$({ TODAY=20261128; today_id '{"data":[{"id":"t-dead","display-name":"free-arm-boot-20261128-010000Z","time-created":"2026-11-28T01:00:00Z","lifecycle-state":"TERMINATED"}]}'; })
    [[ -z $got ]] || fail "只有 TERMINATED 时 today_id 应输出空（得到：$got）"
    # 参数校验必须在任何 OCI 调用之前（本机无凭据也要能跑）
    "$0" --keep 0 >/dev/null 2>&1; rc=$?
    [[ $rc == 2 ]] || fail "--keep 0 应退出 2（实际 $rc）"
    "$0" --compartment ocid1.compartment.oc1..example >/dev/null 2>&1; rc=$?
    [[ $rc == 2 ]] || fail "缺 --boot-volume 应退出 2（实际 $rc）"
    grep -q 'ocid1\.bootvolume\.' "$0" && fail '脚本里不该出现硬编码引导卷 OCID'
    info 'self-test ok：保留排序、AVAILABLE 过滤、保护项、当天复用、参数校验'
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
if [[ -n $PROTECTED_IDS$PROTECTED_NAMES ]]; then
    info "保护（永不删、不占 KEEP）：ids=[$PROTECTED_IDS] names=[$PROTECTED_NAMES]"
    missing=$(missing_protections <<<"$json")
    [[ -z $missing ]] || die 2 "保护项在本卷备份列表里对不上：$(tr '\n' ' ' <<<"$missing")（查 OCI_BACKUP_PROTECTED_IDS/NAMES 拼写；本轮不建不删）"
fi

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
