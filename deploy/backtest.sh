# =============================================================================
# backtest.sh — 一键跑完整回测矩阵（做多 / 做空 × 五种行情）
# =============================================================================
#
# 用法：
#     bash deploy/backtest.sh                       # 用合成行情
#     bash deploy/backtest.sh data/sol_1m.csv       # 用真实历史数据
#
# 输出：
#     results/<时间戳>/*.txt     每个场景的表格结果（人看）
#     results/<时间戳>/metrics.csv  所有场景汇总（Excel / pandas 用）
#     results/<时间戳>/trades_*.csv 逐笔成交明细（画资金曲线用）
#
# 为什么要一次跑完整矩阵而不是挑一个：
#     单向网格的收益完全由行情形态决定。只看震荡市会得出「稳赚」的错觉，
#     只看单边跌会得出「必爆仓」的错觉。五个形态一起看，才知道它到底
#     在什么环境下能用、什么环境下会死。
# =============================================================================

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

# 优先用虚拟环境里的解释器；没有就退回系统 python3
PY=".venv/bin/python"
[[ -x "${PY}" ]] || PY="python3"

STAMP=$(date +%Y%m%d-%H%M%S)
OUT="results/${STAMP}"
mkdir -p "${OUT}"

CSV="${1:-}"

echo "=============================================================="
echo "  回测批次: ${STAMP}"
echo "  解释器:   ${PY} ($(${PY} -V 2>&1))"
if [[ -n "${CSV}" ]]; then
    echo "  数据源:   CSV -> ${CSV}"
else
    echo "  数据源:   合成行情（五种形态）"
fi
echo "  输出目录: ${OUT}"
echo "=============================================================="

# ---------------------------------------------------------------- 合成行情
if [[ -z "${CSV}" ]]; then
    for sc in oscillate uptrend downtrend vshape random; do
        echo
        echo ">>> 场景 ${sc}（做多 vs 做空）"
        "${PY}" backtest.py \
            --scenario "${sc}" \
            --direction both \
            --grid-pct 0.004 --down 50 --up 50 \
            --notional 20 --max-levels 60 \
            --out "${OUT}" \
            | tee "${OUT}/${sc}.txt"
    done
else
    # ------------------------------------------------------------ 历史数据
    echo
    echo ">>> 历史数据：收盘价模式（保守估计）"
    "${PY}" backtest.py --csv "${CSV}" --direction both --out "${OUT}" \
        | tee "${OUT}/csv_close.txt"

    echo
    echo ">>> 历史数据：OHLC 展开模式（乐观估计，每根 K 线 low→high）"
    # 这两种模式的差值就是「结论对 K 线内部路径的敏感程度」。
    # 差得多说明策略依赖盘中波动，实盘表现会比回测差。
    if "${PY}" backtest.py --csv "${CSV}" --ohlc hl --direction both --out "${OUT}" \
            | tee "${OUT}/csv_hl.txt"; then
        echo "      ✓ 高低价模式完成"
    else
        echo "      ! CSV 里没有 high/low 列，跳过高低价模式"
    fi

    echo
    echo ">>> 格宽参数扫描"
    "${PY}" backtest.py --csv "${CSV}" --direction both \
        --sweep-grid 0.002,0.003,0.004,0.006,0.008 \
        --out "${OUT}" | tee "${OUT}/sweep.txt"
fi

echo
echo "=============================================================="
echo "  完成。查看结果："
echo "    cat ${OUT}/metrics.csv"
echo "    ls  ${OUT}/"
echo
echo "  提醒：回测没有建模滑点、资金费率和盘口深度。"
echo "        实盘结果通常比回测差，把回测数字先打个八折再看。"
echo "=============================================================="
