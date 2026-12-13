#!/usr/bin/env bash
# =============================================================================
# install_mysql.sh — 无 sudo 安装「用户目录版」MySQL 8.0 并接上 solgrid 落库
# =============================================================================
#
# 为什么不用 apt install：
#   这台机器的 sudo 需要密码，且代码只需要一个本机 127.0.0.1:3306 的库。
#   `apt download` 不需要 root，`dpkg-deb -x` 解包到家目录后，
#   mysqld 用 --defaults-file 指自己的配置即可完整运行（已实测 8.0.46）。
#
# 用法（在服务器本机跑，可重复执行，幂等）：
#     bash deploy/install_mysql.sh [APP_DIR] [MYSQL_HOME]
#     APP_DIR     默认 /home/winer/solgrid
#     MYSQL_HOME  默认 $HOME/mysql-local
#
# 做八件事：
#   1. apt download 三个 deb 并解包（mysqld / mysql 客户端 / protobuf 依赖库）
#   2. 写 my.cnf（utf8mb4 / +08:00 / 只绑本机 / secure-file-priv 落在家目录）
#   3. initialize-insecure（root 仅经 unix socket 可连，不暴露到 TCP）
#   4. 用 tmux 会话 mysql 前台跑 mysqld（ssh 断开不影响，日志在 tmux 里）
#   5. 建 solgrid 库 + solgrid@'%' 账号，密码是 32 位十六进制（无特殊字符，
#      所以 DSN 不需要 percent-encode，避开 parse_dsn 的转义坑）
#   6. 导入 schema.sql（跳过 CREATE DATABASE / USE，程序启动时还会幂等跑一次）
#   7. 把 SOLGRID_MYSQL_DSN 写进 dash.env（600），重启 tmux dash
#   8. 自检：SHOW TABLES + 控制台接口探针
# =============================================================================
set -euo pipefail

APP_DIR="${1:-/home/winer/solgrid}"
MYSQL_HOME="${2:-$HOME/mysql-local}"
PORT=3306
DB=solgrid
DB_USER=solgrid

MYSQLD="$MYSQL_HOME/usr/sbin/mysqld"
MYSQL="$MYSQL_HOME/usr/bin/mysql"
MYSQLADMIN="$MYSQL_HOME/usr/bin/mysqladmin"
SOCK="$MYSQL_HOME/run/mysqld.sock"
CNF="$MYSQL_HOME/my.cnf"
DSN_FILE="$MYSQL_HOME/dsn.txt"
LIBDIR="$MYSQL_HOME/usr/lib/x86_64-linux-gnu"

log() { printf '\n>>> %s\n' "$*"; }

# ---------------------------------------------------------------- 0. 前置
log "0) 前置检查"
for bin in apt dpkg-deb tmux openssl; do
    command -v "$bin" >/dev/null || { echo "缺少命令：$bin"; exit 1; }
done
[ -f "$APP_DIR/schema.sql" ] || { echo "找不到 $APP_DIR/schema.sql"; exit 1; }
mkdir -p "$MYSQL_HOME"/{dl,data,run,logs}
export LD_LIBRARY_PATH="$LIBDIR${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# ---------------------------------------------------------------- 1. 解包
if [ -x "$MYSQLD" ]; then
    log "1) 已解包，跳过下载"
else
    log "1) apt download + dpkg-deb -x"
    (cd "$MYSQL_HOME/dl" && apt download mysql-server-core-8.0 \
        mysql-client-core-8.0 libprotobuf-lite23) 2>&1 | tail -6
    for f in "$MYSQL_HOME"/dl/*.deb; do dpkg-deb -x "$f" "$MYSQL_HOME/"; done
fi
[ -x "$MYSQLD" ] || { echo "mysqld 解包失败"; exit 1; }
[ -f "$LIBDIR/libprotobuf-lite.so.23" ] || { echo "缺 libprotobuf-lite.so.23"; exit 1; }
"$MYSQLD" --version

# ---------------------------------------------------------------- 2. my.cnf
log "2) 写 $CNF"
cat > "$CNF" <<EOF
[mysqld]
basedir=$MYSQL_HOME/usr
datadir=$MYSQL_HOME/data
socket=$SOCK
pid-file=$MYSQL_HOME/run/mysqld.pid
log-error=$MYSQL_HOME/logs/error.log
port=$PORT
bind-address=127.0.0.1
# Ubuntu 包默认 secure_file_priv=/var/lib/mysql-files，无 sudo 建不了，必须改
secure-file-priv=$MYSQL_HOME/run
# mysqlx 插件默认监听 *:33060（X 协议）。代码只用 3306，把它收口到本机
mysqlx-bind-address=127.0.0.1
character-set-server=utf8mb4
collation-server=utf8mb4_general_ci
default-time-zone=+08:00
max_connections=100
innodb_buffer_pool_size=256M

[client]
port=$PORT
host=127.0.0.1
default-character-set=utf8mb4
EOF

# ---------------------------------------------------------------- 3. 初始化
if [ -d "$MYSQL_HOME/data/mysql" ]; then
    log "3) datadir 已初始化，跳过"
else
    log "3) initialize-insecure"
    "$MYSQLD" --defaults-file="$CNF" --initialize-insecure
fi

# ---------------------------------------------------------------- 4. 启动
if "$MYSQLADMIN" --protocol=SOCKET --socket="$SOCK" -uroot ping >/dev/null 2>&1; then
    log "4) mysqld 已在跑，跳过"
else
    log "4) 启动 tmux 会话 mysql"
    # tmux kill-session 不保证杀掉会话里的 mysqld（它可能忽略 SIGHUP）。
    # 若 pid-file 里的进程还活着，先优雅关闭，否则新实例会卡在
    # "Unable to lock ./ibdata1 error: 11" 无限重试，端口仍是旧进程的。
    if [ -f "$MYSQL_HOME/run/mysqld.pid" ]; then
        OLD=$(cat "$MYSQL_HOME/run/mysqld.pid" 2>/dev/null || true)
        if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
            echo "发现僵留 mysqld pid=$OLD，先关闭"
            "$MYSQLADMIN" --protocol=SOCKET --socket="$SOCK" -uroot shutdown 2>/dev/null || kill "$OLD" || true
            sleep 2
        fi
    fi
    tmux kill-session -t mysql 2>/dev/null || true
    tmux new-session -d -s mysql -c "$MYSQL_HOME" \
        "export LD_LIBRARY_PATH=$LIBDIR; exec \"$MYSQLD\" --defaults-file=\"$CNF\""
    ok=0
    for i in $(seq 1 30); do
        if "$MYSQLADMIN" --protocol=SOCKET --socket="$SOCK" -uroot ping >/dev/null 2>&1; then
            ok=1; break
        fi
        sleep 1
    done
    [ "$ok" = 1 ] || { echo "mysqld 30s 未就绪，看 $MYSQL_HOME/logs/error.log"; tail -20 "$MYSQL_HOME/logs/error.log"; exit 1; }
fi
"$MYSQL" --protocol=SOCKET --socket="$SOCK" -uroot -N -e \
    "SELECT VERSION(), @@character_set_server, @@collation_server, @@time_zone, @@default_authentication_plugin;"

# ---------------------------------------------------------------- 5. 库与账号
log "5) 建库 / 账号 / 授权"
if [ -f "$DSN_FILE" ]; then
    PASS=$(sed -n 's/.*mysql:\/\/solgrid:\([^@]*\)@.*/\1/p' "$DSN_FILE")
else
    PASS=$(openssl rand -hex 16)
    printf 'SOLGRID_MYSQL_DSN=mysql://solgrid:%s@127.0.0.1:%s/%s\n' \
        "$PASS" "$PORT" "$DB" > "$DSN_FILE"
    chmod 600 "$DSN_FILE"
fi
[ -n "$PASS" ] || { echo "密码解析失败：$DSN_FILE"; exit 1; }

"$MYSQL" --protocol=SOCKET --socket="$SOCK" -uroot <<SQL
CREATE DATABASE IF NOT EXISTS $DB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;
CREATE USER IF NOT EXISTS '$DB_USER'@'%' IDENTIFIED BY '$PASS';
ALTER USER '$DB_USER'@'%' IDENTIFIED BY '$PASS';
GRANT ALL PRIVILEGES ON $DB.* TO '$DB_USER'@'%';
FLUSH PRIVILEGES;
SQL
echo "TCP 连通性："
MYSQL_PWD="$PASS" "$MYSQL" -h127.0.0.1 -P"$PORT" -u"$DB_USER" -N -e \
    "SELECT CURRENT_USER(), DATABASE(), @@port;" "$DB"

# ---------------------------------------------------------------- 6. 导入表
log "6) 导入 schema.sql（跳过 CREATE DATABASE / USE）"
sed -e '/^CREATE DATABASE/,/;$/d' -e '/^USE /d' "$APP_DIR/schema.sql" \
    | MYSQL_PWD="$PASS" "$MYSQL" -h127.0.0.1 -P"$PORT" -u"$DB_USER" "$DB"
echo "表清单："
MYSQL_PWD="$PASS" "$MYSQL" -h127.0.0.1 -P"$PORT" -u"$DB_USER" -N -e \
    "SHOW FULL TABLES;" "$DB"

# ---------------------------------------------------------------- 7. DSN + 重启控制台
log "7) 写 dash.env 并重启 tmux dash"
touch "$APP_DIR/dash.env"
chmod 600 "$APP_DIR/dash.env"
sed -i '/^SOLGRID_MYSQL_DSN=/d' "$APP_DIR/dash.env"
cat "$DSN_FILE" >> "$APP_DIR/dash.env"
chmod 600 "$APP_DIR/dash.env"
tmux kill-session -t dash 2>/dev/null || true
sleep 1
tmux new-session -d -s dash -c "$APP_DIR" \
    "set -a && . ./dash.env && set +a && exec $APP_DIR/.venv/bin/python $APP_DIR/dashboard.py >> $APP_DIR/logs/dash.log 2>&1"
sleep 4

# ---------------------------------------------------------------- 8. 自检
log "8) 控制台接口自检（db.enabled 应为 True）"
(cd "$APP_DIR" && set -a && . ./dash.env && set +a && \
    .venv/bin/python scripts/probe_api.py) || true

echo
echo "=== 完成 ==="
echo "MySQL:   127.0.0.1:$PORT  (tmux 会话 mysql，datadir=$MYSQL_HOME/data)"
echo "DSN:     $(sed "s/:.*@/:***@/" "$DSN_FILE")"
echo "密码:    存在 $DSN_FILE (600)，已同步到 dash.env (600)"
echo "停止:    tmux kill-session -t mysql   （或 $MYSQLADMIN --protocol=SOCKET --socket=$SOCK -uroot shutdown）"
