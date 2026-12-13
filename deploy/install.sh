#!/usr/bin/env bash
# =============================================================================
# install.sh — SOL 网格策略 Ubuntu 部署脚本
# =============================================================================
#
# 用途：把当前目录的代码装到 APP_DIR，建虚拟环境、装依赖、建好目录结构，
#       最后打印 systemd 的启用步骤（不自动 enable，避免你不知情就被拉起来）。
#
# 用法：
#     sudo bash deploy/install.sh                       # 默认装到 /home/winer/solgrid
#     sudo bash deploy/install.sh /home/winer/solgrid   # 显式指定（等价于默认）
#     bash deploy/install.sh ~/solgrid                  # 装到自己家目录（不需要 sudo）
#
# 默认安装目录是 /home/winer/solgrid。/opt/solgrid 已被脚本硬性拒绝（见下方安全阀）。
# 为什么放家目录：
#   1) /opt 需要 sudo 才能写，每次改配置、看日志都要提权，日常维护很烦；
#   2) 这台机器是个人服务器，没有多用户隔离需求；
#   3) 备份时只要打包 /home/winer/solgrid 一个目录，不会漏掉。
#   4) 只保留一处安装： /opt 版本和家目录版本并存会出现两套代码两套 state，
#      改完配置发现没生效，排查成本极高。
# 代价是：家目录一旦被谁误删就全没了，所以 state/ 和 grid.env 要另外备份。
#
# 设计取舍：
#   1) 用 venv 而不是全局 pip：Ubuntu 23+ 的 pip 默认拒绝装到系统环境
#      （PEP 668 externally-managed-environment），硬装要加 --break-system-packages，
#      那是给自己埋雷。venv 是唯一干净的做法。
#   2) 用专用系统用户，不用 root 跑交易进程：万一策略有漏洞，
#      损失被限制在一个没有 sudo 权限的账号里。
#   3) set -euo pipefail：任何一步失败立刻停，不带着半成品继续往下走。
#      部署脚本最怕的就是「中间失败了但没报错」，最后跑起来行为莫名其妙。
# =============================================================================

set -euo pipefail

# 以 root 运行但系统里没有 sudo 时（精简镜像、容器里常见），
# 后面每一处 sudo 都会报 "sudo: command not found" 并因为 set -e 直接退出。
# 这里补一个透明转发，让脚本在「本来就是 root」的环境下也能跑完。
# 注意只在 root 且确实没有 sudo 时才替换，普通用户缺 sudo 就应该报错——
# 那种情况下静默降级会变成「权限不足但看不出原因」。
if ! command -v sudo >/dev/null 2>&1 && [[ "$(id -u)" -eq 0 ]]; then
    sudo() { "$@"; }
fi

APP_DIR="${1:-/home/winer/solgrid}"
# 留空表示「按安装目录自动推断」——写死 winer 会让别的用户在别的机器上装出
# 「文件属主是 winer、实际运行的人是别人」这种别扭组合。
APP_USER="${APP_USER:-}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# 路径做两条底线校验，都是在后面才炸、炸了很难看懂的东西：
#   空格：systemd 的 ExecStart 按空格切参数，含空格的路径必须加引号转义，
#         而单元模板里到处都是裸路径，干脆禁止，省得埋雷。
#   相对路径：脚本会 cd 到别处，相对路径会解析成两个不同位置。
if [[ "${APP_DIR}" != /* ]]; then
    echo "[错误] 安装目录必须是绝对路径，当前: ${APP_DIR}"
    exit 1
fi
if [[ "${APP_DIR}" == *" "* ]]; then
    echo "[错误] 安装目录不能包含空格（systemd 单元里会被切成两个参数）: ${APP_DIR}"
    exit 1
fi

# 去掉结尾的 /（可能有好几个），否则 "solgrid//grid_single.py" 这种双斜杠会进单元文件。
# 单独判断 != "/" 是为了避免把根目录变成空字符串。
while [[ "${APP_DIR}" == */ && "${APP_DIR}" != "/" ]]; do
    APP_DIR="${APP_DIR%/}"
done

# 【安全阀】第 4 步用的是 `rsync -a --delete`，它会把目标目录里
# 「源目录没有的东西」全部删掉。所以 APP_DIR 一旦指到家目录本身，
# 就是把 ~/Documents、~/.ssh、~/.bashrc 全部清空——一条命令毁掉整台机器。
# 这里做四件事：
#   1) 指向家目录本身 -> 自动补上 /solgrid（用户说「放到 /home/winer 下」就是这个意思）；
#   2) 明确拒绝 / /home /root 这类过浅的目录；
#   3) 深度不足的通用兜底；
#   4) /opt 下任何路径一律不装（老版本默认装这儿，见下一段）。
case "${APP_DIR}" in
    /|/root|/home|/usr|/etc|/var|/opt|/srv|/tmp|/boot)
        echo "[错误] 拒绝把 ${APP_DIR} 作为安装目录（rsync --delete 会清空它）"
        exit 1
        ;;
esac

# 【硬性禁止 /opt】整个项目只装一处，就是 /home/<用户>/solgrid。
# 老版本的脚本和文档默认 /opt/solgrid，导致机器上可能存在两份代码：
# /opt 那份被 systemd 引着跑，你改的却是家目录那份，日志看不出任何异常，
# 但策略参数就是"没生效"。与其在文档里提醒，不如直接拒绝。
if [[ "${APP_DIR}" == /opt || "${APP_DIR}" == /opt/* ]]; then
    echo "[错误] 不允许安装到 ${APP_DIR}"
    echo "        本项目的安装目录固定为 /home/<你的用户>/solgrid"
    echo "        例如: sudo bash deploy/install.sh /home/winer/solgrid"
    echo "        如果这台机器上已经有 /opt/solgrid（旧版本装的），先停服务再删："
    echo "          sudo systemctl stop 'sol-grid@*' sol-dash 2>/dev/null"
    echo "          sudo rm -rf /opt/solgrid /etc/systemd/system/sol-grid@.service /etc/systemd/system/sol-dash.service"
    exit 1
fi
if [[ "${APP_DIR}" =~ ^/home/[^/]+$ || "${APP_DIR}" == "/root" ]]; then
    echo "[提示] ${APP_DIR} 是家目录本身，安装目录自动改为 ${APP_DIR}/solgrid"
    echo "       （在家目录根下直接装会被 rsync --delete 清掉整个家目录）"
    APP_DIR="${APP_DIR}/solgrid"
fi
if (( $(printf '%s' "${APP_DIR}" | tr -cd '/' | wc -c) < 2 )); then
    echo "[错误] 安装目录层级太浅: ${APP_DIR}（至少要两级，如 /home/winer/solgrid）"
    exit 1
fi

# ---------------------------------------------------------------- 权限模式
# 头部写着「装到自己家目录不需要 sudo」，那就必须真的不需要。
# 家目录下所有路径本来就有写权限，再套一层 sudo 只会把文件 chown 给 root，
# 之后 systemd 以普通用户身份启动时反而读不了，还得再来一遍 chown。
# 三种情况：
#   root          -> 不加前缀
#   自己家目录下  -> 不加前缀（目录不存在，或属主就是当前用户）
#   其他路径      -> 必须 sudo；非交互执行时提前说清楚，别跑到第 4 步才莫名失败
SUDO=""
if [[ "$(id -u)" -eq 0 ]]; then
    PRIV="root"
elif [[ "${APP_DIR}" == "${HOME%/}"/* ]] && { [[ ! -e "${APP_DIR}" ]] || [[ -O "${APP_DIR}" ]]; }; then
    PRIV="user"
else
    PRIV="sudo"
    SUDO="sudo"
    if ! sudo -n true 2>/dev/null; then
        echo "[提示] ${APP_DIR} 需要 root 权限，过程中可能提示输入 sudo 密码"
        echo "       （用非交互方式跑本脚本会因为拿不到密码而失败）"
    fi
fi

# 需要特权时带 sudo，否则裸跑。所有写操作都走这里，
# 免得某一行忘了替换、在某台机器上莫名其妙地卡住等密码。
run() {
    if [[ -n "${SUDO}" ]]; then sudo "$@"; else "$@"; fi
}

# 以 APP_USER 身份执行。已经就是这个用户时直接跑，不多此一举。
as_user() {
    if [[ "$(id -un)" == "${APP_USER}" ]]; then "$@"; else sudo -u "${APP_USER}" "$@"; fi
}

echo "=============================================================="
echo "  源码目录: ${SRC_DIR}"
echo "  安装目录: ${APP_DIR}"
echo "  运行用户: ${APP_USER:-（按目录自动推断）}"
echo "  权限模式: ${PRIV}"
echo "=============================================================="

# ---------------------------------------------------------------- 1. Python
# 为什么要求 3.9+：代码里用了 dataclass + dict[int, str] 风格的类型标注，
# 3.8 也能跑但部分语法会报错，统一到 3.9 省事。
if ! command -v python3 >/dev/null 2>&1; then
    echo "[错误] 找不到 python3，请先执行: sudo apt install -y python3 python3-venv"
    exit 1
fi

PY_VER=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
echo "[1/6] Python 版本: ${PY_VER}"
if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then
    echo "      ✓ 版本满足要求 (>=3.9)"
else
    echo "[错误] 需要 Python 3.9 及以上，当前 ${PY_VER}"
    exit 1
fi

# ---------------------------------------------------------------- 2. 系统依赖
# 这里必须做「真建一个 venv」的验证，不能只 import venv。
# 踩过的坑：Debian/Ubuntu 上 python3-venv 没装时，`import venv` 是成功的
# （模块在标准库里），但 `python3 -m venv` 会在 ensurepip 阶段失败：
#     The virtual environment was not created successfully because
#     ensurepip is not available.
# 只 import 的检查会放行，然后到第 5 步才炸，报错还离真正原因很远。
venv_works() {
    local probe
    probe=$(mktemp -d) || return 1
    # --without-setuptools 只是省时间；关键是能建出 bin/python 和 bin/pip
    if python3 -m venv "${probe}/v" >/dev/null 2>&1 \
       && [[ -x "${probe}/v/bin/pip" ]]; then
        rm -rf "${probe}"
        return 0
    fi
    rm -rf "${probe}"
    return 1
}

apt_install_venv() {
    command -v apt-get >/dev/null 2>&1 || return 1
    # 两种包名都试：python3-venv 是元包，python3.10-venv 才是实际内容。
    # 某些精简镜像 / 第三方源里只有后者，只装前者会「已经是最新版本」但缺文件。
    run apt-get update -qq || true
    run apt-get install -y python3-venv && return 0
    run apt-get install -y "python3.${PY_VER#*.}-venv" && return 0
    return 1
}

if venv_works; then
    echo "[2/6] venv + ensurepip 可用"
else
    echo "[2/6] venv 不可用（缺 ensurepip），尝试安装 python3-venv ..."
    if apt_install_venv && venv_works; then
        echo "      ✓ 已安装 python3-venv"
    else
        # 不在这里直接退出：第 5 步还有 get-pip 兜底。
        # 早退会让用户以为「装不上就没救了」，其实 --without-pip 照样能跑。
        echo "      ! 无法通过 apt 修复，第 5 步将用 get-pip 兜底"
    fi
fi

# ---------------------------------------------------------------- 3. 用户
# 两种情况分开处理，因为「谁来运行这个进程」完全不同：
#   装到 /srv（很少有人用，但保留）：建一个 nologin 的专用账号，
#       万一策略被利用，损失被关在一个登录不了的账号里。
#   装到家目录（/home/xxx，默认）：就用目录的主人，不能新建账号。
#       如果这里错手把 User 设成 root，等于把这个保护整个作废。
# 注意 /opt 在第 0 步就被拒绝了，走不到这里。
if [[ "${APP_DIR}" == /srv/* ]]; then
    APP_USER="${APP_USER:-solgrid}"
    if ! id -u "${APP_USER}" >/dev/null 2>&1; then
        echo "[3/6] 创建系统用户 ${APP_USER}（无登录权限）"
        run useradd --system --create-home --shell /usr/sbin/nologin "${APP_USER}"
    else
        echo "[3/6] 用户 ${APP_USER} 已存在"
    fi
else
    # 从 /home/<name>/... 里推断目录主人。
    # 不能用 $(id -un) 直接当答案：脚本常常是 sudo 跑的，那会得到 root，
    # 结果所有文件都 chown 给 root，systemd 以普通用户身份启动时读不了。
    if [[ "${APP_DIR}" == /home/*/* ]]; then
        inferred="$(printf '%s' "${APP_DIR}" | cut -d/ -f3)"
    elif [[ "${APP_DIR}" == "${HOME%/}"/* ]]; then
        inferred="$(id -un)"
    else
        inferred="${APP_USER:-$(id -un)}"
    fi
    if [[ -n "${APP_USER}" && "${APP_USER}" != "${inferred}" ]]; then
        echo "[3/6] 安装目录属于 ${inferred}，运行用户以目录为准（APP_USER=${APP_USER} 被忽略）"
    fi
    APP_USER="${inferred}"

    if ! id -u "${APP_USER}" >/dev/null 2>&1; then
        echo "[错误] 用户 ${APP_USER} 不存在，无法把 ${APP_DIR} 交给它运行"
        echo "        要么先建用户：sudo useradd -m ${APP_USER}"
        echo "        要么换个目录：sudo bash deploy/install.sh /home/<已有用户>/solgrid"
        exit 1
    fi
    echo "[3/6] 安装到用户目录，运行用户 = ${APP_USER}（不新建系统账号）"
fi

# ---------------------------------------------------------------- 4. 复制代码
# rsync 只是「重复部署时能顺手清掉旧文件」，不是必需品。
# 没有 rsync 又没权限装（比如在自己家目录下以普通用户跑）时，
# 用 tar 管道复制：排除规则一样，只是不会删目标目录里的多余文件。
HAS_RSYNC=0
if command -v rsync >/dev/null 2>&1; then
    HAS_RSYNC=1
elif command -v apt-get >/dev/null 2>&1; then
    echo "[4/6] 缺少 rsync，尝试安装 ..."
    run apt-get install -y rsync >/dev/null 2>&1 || true
    command -v rsync >/dev/null 2>&1 && HAS_RSYNC=1
fi
if [[ "${HAS_RSYNC}" -eq 0 ]]; then
    echo "[4/6] 没有 rsync，改用 tar 复制（重复安装不会自动清理旧文件）"
fi
echo "[4/6] 复制代码到 ${APP_DIR}"
run mkdir -p "${APP_DIR}"
# 就地安装：源码目录就是安装目录（压缩包直接解到目标位置再跑脚本，
# 是很常见的一种用法）。这时不能 rsync，同一个目录 rsync 到自己会报错，
# 更糟的是 --delete 的语义在 src==dst 时无从判断该删什么。
if [[ "$(cd "${SRC_DIR}" && pwd -P)" == "$(cd "${APP_DIR}" && pwd -P)" ]]; then
    echo "      源码就在安装目录，跳过复制（就地安装）"
elif [[ "${HAS_RSYNC}" -eq 1 ]]; then
    # 只复制运行需要的文件。用 rsync 是为了重复执行本脚本时不会残留旧文件，
    # 也不能把 logs/ results/ 里的历史数据一起搬过去。
    run rsync -a --delete \
        --exclude '.venv' --exclude '__pycache__' --exclude 'logs' \
        --exclude 'results' --exclude 'state' --exclude '*.json' \
        --exclude '.git' \
        "${SRC_DIR}/" "${APP_DIR}/"
else
    tar -C "${SRC_DIR}" -cf - \
        --exclude='./.venv' --exclude='./__pycache__' --exclude='./logs' \
        --exclude='./results' --exclude='./state' --exclude='*.json' \
        --exclude='./.git' . | tar -C "${APP_DIR}" -xf -
fi

# 目录结构：日志、结果、状态分开，备份和清理时能单独处理
run mkdir -p "${APP_DIR}"/{logs,results,state,data}

# ---------------------------------------------------------------- 4.5 渲染单元
# deploy/*.service 是「模板」：里面的 __APP_DIR__ / __APP_USER__ 必须换成实际值，
# 否则 systemd 会报 "WorkingDirectory=__APP_DIR__ 不存在"，看着像路径写错，
# 其实是占位符没渲染。这里就地渲染到安装目录，之后 cp 就是可用的真文件。
#
# 为什么在安装时渲染，而不是直接改仓库里的 .service 文件写死路径：
#   同一个仓库要能装到 /home/winer/solgrid、/home/其他用户/solgrid、/srv/solgrid……
#   写死就把「换目录」变成「改 6 个地方还得记得都改」。（/opt 已被第 0 步禁止）
for unit in sol-grid@.service sol-dash.service; do
    src_unit="${APP_DIR}/deploy/${unit}"
    if [[ -f "${src_unit}" ]]; then
        run sed -i \
            -e "s|__APP_DIR__|${APP_DIR}|g" \
            -e "s|__APP_USER__|${APP_USER}|g" \
            "${src_unit}"
        # 渲染后自查：还残留占位符说明模板和脚本对不上，宁可现在失败
        if grep -q '__APP_\(DIR\|USER\)__' "${src_unit}"; then
            echo "[错误] ${unit} 渲染后仍有未替换的占位符，请检查 install.sh 与模板"
            exit 1
        fi
        echo "      已渲染 ${unit}（路径=${APP_DIR}，用户=${APP_USER}）"
    fi
done

# 只有「文件属主不是运行用户」时才需要 chown。以普通用户装进自己家目录时，
# 文件本来就是这个用户的，再 chown 会因为没权限而失败（chown 是 root 专属操作）。
if [[ "$(id -un)" != "${APP_USER}" ]]; then
    run chown -R "${APP_USER}":"${APP_USER}" "${APP_DIR}"
fi

# ---------------------------------------------------------------- 5. 虚拟环境
echo "[5/6] 创建虚拟环境并安装依赖"

# 判断「存在但坏掉」的情况：上次 venv 建到一半失败会留下目录，
# 但里面没有 bin/pip。只判断 -d 的话，重跑脚本会跳过创建，
# 然后用一个没有 pip 的 venv 去装依赖，报错更难懂。
if [[ -d "${APP_DIR}/.venv" && ! -x "${APP_DIR}/.venv/bin/pip" ]]; then
    echo "      发现不完整的 .venv（无 pip），删除后重建"
    run rm -rf "${APP_DIR}/.venv"
fi

if [[ ! -d "${APP_DIR}/.venv" ]]; then
    if as_user python3 -m venv "${APP_DIR}/.venv" 2>/dev/null \
       && [[ -x "${APP_DIR}/.venv/bin/pip" ]]; then
        echo "      ✓ venv 创建成功"
    else
        # 兜底一：--without-pip 建 venv，再用 get-pip.py 装 pip。
        # 这条路能绕过 ensurepip 缺失，代价是多下一个小脚本。
        echo "      标准 venv 失败，改用 --without-pip + get-pip.py ..."
        run rm -rf "${APP_DIR}/.venv"
        as_user python3 -m venv --without-pip "${APP_DIR}/.venv" \
            || { echo "[错误] 连 --without-pip 都建不出来，请检查 python3 是否完整"; exit 1; }
        GETPIP=$(mktemp)
        if command -v curl >/dev/null 2>&1; then
            curl -fsSL --max-time 30 https://bootstrap.pypa.io/get-pip.py -o "${GETPIP}" || true
        else
            as_user python3 -c "import urllib.request;urllib.request.urlretrieve('https://bootstrap.pypa.io/get-pip.py','${GETPIP}')" || true
        fi
        if [[ -s "${GETPIP}" ]]; then
            as_user "${APP_DIR}/.venv/bin/python" "${GETPIP}" -q \
                && echo "      ✓ 已用 get-pip.py 装上 pip"
            rm -f "${GETPIP}"
        else
            rm -f "${GETPIP}"
            echo "[错误] 下载 get-pip.py 失败（网络不通 bootstrap.pypa.io）"
            echo "        两条出路："
            echo "        1) 先手动装 venv 支持：sudo apt install -y python3.${PY_VER#*.}-venv"
            echo "        2) 跳过虚拟环境，用系统 python3："
            echo "           sudo apt install -y python3-pip"
            echo "           pip3 install -r ${APP_DIR}/requirements.txt"
            echo "           然后用 python3 代替 .venv/bin/python 运行"
            exit 1
        fi
    fi
fi

PIP="${APP_DIR}/.venv/bin/pip"
if [[ ! -x "${PIP}" ]]; then
    echo "[错误] ${PIP} 不存在，虚拟环境不完整。"
    echo "        请执行: sudo rm -rf ${APP_DIR}/.venv 然后重跑本脚本"
    exit 1
fi

# 升级 pip 失败不算致命：老版本 pip 一样能装 ccxt，
# 而「升级 pip 超时」在国内网络下非常常见，没必要因此中断整个部署。
as_user "${PIP}" install --upgrade pip -q \
    || echo "      ! pip 自升级失败，继续用现有版本"

# 安装依赖。三级回退：显式 PIP_INDEX > 官方 PyPI > 清华镜像。
# 为什么要这个回退：阿里云 / 腾讯云访问 pypi.org 经常几十秒才超时，
# set -e 会让脚本直接退出，用户看到的就是「装到一半失败了」。
# 换成镜像通常几秒就完成，而且 ccxt 是纯 Python 包，镜像源内容完全一致。
install_deps() {
    # 参数透传给 pip，用来指定镜像源
    as_user "${PIP}" install -r "${APP_DIR}/requirements.txt" \
        -q --timeout 30 --retries 2 "$@"
}

if [[ -n "${PIP_INDEX:-}" ]]; then
    echo "      使用 PIP_INDEX=${PIP_INDEX}"
    install_deps -i "${PIP_INDEX}" \
        || { echo "[错误] 从 ${PIP_INDEX} 安装失败，请检查该源是否可用"; exit 1; }
elif install_deps; then
    echo "      ✓ 官方 PyPI 安装成功"
else
    echo "      官方 PyPI 失败（国内网络常见），改用清华镜像重试 ..."
    if install_deps -i https://pypi.tuna.tsinghua.edu.cn/simple; then
        echo "      ✓ 镜像源安装成功"
    else
        echo "[错误] 依赖安装失败。"
        echo "        回测本身不依赖 ccxt（只有下载数据和实盘需要），"
        echo "        可以直接用系统 python3 跑 backtest.py，先跳过这一步。"
        exit 1
    fi
fi
echo "      ✓ 已安装: $(as_user "${PIP}" list --format=freeze | tr '\n' ' ')"

# ---------------------------------------------------------------- 6. 自检
echo "[6/6] 冒烟测试（离线跑一遍回测，不联网、不下单）"
as_user bash -c "cd ${APP_DIR} && .venv/bin/python backtest.py --scenario oscillate --direction both --out results/smoke >/dev/null" \
    && echo "      ✓ 回测通过，代码可用" \
    || { echo "[错误] 冒烟测试失败，请检查上面的报错"; exit 1; }

cat <<EOF

==============================================================
  安装完成
==============================================================

下一步（手动执行，确认没问题再启用）：

  1) 配置 API 密钥（只放环境变量，不要写进代码）
     ${SUDO:+sudo }cp ${APP_DIR}/deploy/grid.env.example ${APP_DIR}/grid.env
     ${SUDO:+sudo }nano ${APP_DIR}/grid.env
     ${SUDO:+sudo }chmod 600 ${APP_DIR}/grid.env
     ${SUDO:+sudo }chown ${APP_USER}:${APP_USER} ${APP_DIR}/grid.env

  2) 安装 systemd 单元（模板，%i 替换成 long / short）
     注意：这两个文件已经被本脚本渲染过（路径/用户已填好），可以直接装。
     不要拿仓库原始文件来 cp，里面是 __APP_DIR__ 占位符。
     sudo cp ${APP_DIR}/deploy/sol-grid@.service /etc/systemd/system/
     sudo cp ${APP_DIR}/deploy/sol-dash.service   /etc/systemd/system/   # 网页控制台
     sudo systemctl daemon-reload

  3) 先跑模拟盘（dry_run，不真实下单），观察 10 分钟日志
     sudo systemctl start sol-grid@long
     sudo journalctl -u sol-grid@long -f
     tail -f ${APP_DIR}/logs/single-long.log

  4) 确认日志里价格在动、没有异常后，改 ${APP_DIR}/grid.env 或单元文件加 --live
     再执行 systemctl restart

  5) 网页控制台（可选，和上面的 sol-grid@ 二选一，不要同时开）
     ${SUDO:+sudo }cp ${APP_DIR}/deploy/dash.env.example ${APP_DIR}/dash.env
     ${SUDO:+sudo }nano ${APP_DIR}/dash.env        # 填 DASH_PASSWORD，至少 10 位
     ${SUDO:+sudo }chmod 600 ${APP_DIR}/dash.env
     ${SUDO:+sudo }chown ${APP_USER}:${APP_USER} ${APP_DIR}/dash.env
     sudo systemctl enable --now sol-dash
     # 本机开隧道后访问：ssh -N -L 8787:127.0.0.1:8787 ${APP_USER}@<服务器IP>

  6) 设置开机自启（确认可用之后再开）
     sudo systemctl enable sol-grid@long sol-grid@short

  安装位置速查：
     代码/配置 : ${APP_DIR}
     状态/账本 : ${APP_DIR}/state/
     日志      : ${APP_DIR}/logs/
     密钥      : ${APP_DIR}/grid.env（600，不要提交到 git）
     备份      : tar -czf solgrid-backup.tgz ${APP_DIR}/state ${APP_DIR}/grid.env

  查看状态 / 停止 / 改参数：
     systemctl status sol-grid@long
     systemctl stop sol-grid@long
     sudo nano ${APP_DIR}/deploy/sol-grid@.service && sudo systemctl daemon-reload

  注意：单方向策略不要同时用同一个账户跑 long 和 short，
        两者会互相抵消仓位，且都以为自己独占账户。
==============================================================
EOF
