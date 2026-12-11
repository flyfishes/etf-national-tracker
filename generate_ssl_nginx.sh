#!/bin/bash
# generate_ssl_nginx.sh
# 用法: sudo ./generate_ssl_nginx.sh [server_name] [port]
# 示例: sudo ./generate_ssl_nginx.sh example.com 443
#       sudo ./generate_ssl_nginx.sh "" 8443
#
# 流程:
#   1) 定位 nginx 配置目录, 证书固定输出到 <nginx 目录>/ssl/selfsigned.{key,crt}
#   2) 若证书已存在、仍在有效期内、且已被 nginx 配置引用(视为已部署):
#      只重新生成证书文件并重启 nginx, 覆盖前需确认
#   3) 其它情况: 在 server_name/port 匹配的 server 块内注入 ssl 指令;
#      找不到匹配块则新建反向代理配置; nginx -t 通过后重启, 失败自动回滚
#
# 新建配置的反向代理目标可用环境变量覆盖: ETF_APP_ADDR (默认 127.0.0.1:5000)

set -e

SERVER_NAME="${1:-}"
PORT="${2:-443}"
APP_ADDR="${ETF_APP_ADDR:-127.0.0.1:5000}"
CERT_DAYS=3650
CERT_CN="${SERVER_NAME:-localhost}"

# ─── 1. 定位 nginx 配置 ───────────────────────────────────
NGINX_CONF=""
if command -v nginx >/dev/null 2>&1; then
    NGINX_CONF=$(nginx -V 2>&1 | sed -n 's/.*--conf-path=\([^ ]*\).*/\1/p' || true)
fi
if [ -z "$NGINX_CONF" ]; then
    for cand in /etc/nginx/nginx.conf /usr/local/nginx/conf/nginx.conf \
        /usr/local/openresty/nginx/conf/nginx.conf; do
        if [ -f "$cand" ]; then NGINX_CONF="$cand"; break; fi
    done
fi
if [ -z "$NGINX_CONF" ] || [ ! -f "$NGINX_CONF" ]; then
    echo "错误：未找到 nginx.conf" >&2
    exit 1
fi

NGINX_DIR=$(dirname "$NGINX_CONF")
SSL_DIR="${NGINX_DIR}/ssl"
KEY_FILE="${SSL_DIR}/selfsigned.key"
CRT_FILE="${SSL_DIR}/selfsigned.crt"

# ─── 工具函数 ─────────────────────────────────────────────

is_ip() {
    [[ "$1" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]
}

# 收集 nginx.conf 及其 include 的所有配置文件(每行一个)
collect_conf_files() {
    local inc f out=""
    while IFS= read -r inc; do
        inc="${inc%\"}"; inc="${inc#\"}"
        inc="${inc%\'}"; inc="${inc#\'}"
        [ -n "$inc" ] || continue
        [[ "$inc" != /* ]] && inc="${NGINX_DIR}/${inc}"
        for f in $inc; do
            if [ -f "$f" ]; then out="${out}${f}"$'\n'; fi
        done
    done <<EOF
$(sed -n 's/^[[:space:]]*include[[:space:]]\+\([^;]*\);.*/\1/p' "$NGINX_CONF")
EOF
    out="${out}${NGINX_CONF}"
    printf '%s' "$out" | sort -u
}

# 查找 listen 端口与 server_name 同时匹配的配置文件, 命中则输出其路径
find_server_conf() {
    local target_name="$1" target_port="$2" f
    for f in $CONF_FILES; do
        [ -f "$f" ] || continue
        if awk -v port="$target_port" -v name="$target_name" '
        BEGIN { in_server = 0; depth = 0; mp = 0; mn = 0; pending = 0 }
        {
            if (!in_server) {
                if ($0 ~ /^[[:space:]]*server[[:space:]]*\{/) {
                    in_server = 1; depth = 1; mp = 0; mn = 0; next
                }
                # 兼容 server 与 { 分行的写法
                if ($0 ~ /^[[:space:]]*server[[:space:]]*$/) { pending = 1; next }
                if (pending && $0 ~ /^[[:space:]]*\{/) {
                    pending = 0; in_server = 1; depth = 1; mp = 0; mn = 0; next
                }
                pending = 0
                next
            }
            o = gsub(/\{/, "{"); c = gsub(/\}/, "}")
            depth += o - c

            if ($0 ~ /^[[:space:]]*listen[[:space:]]/) {
                tmp = $0
                sub(/^[[:space:]]*listen[[:space:]]+/, "", tmp)
                split(tmp, p, /[[:space:];]+/)
                a = p[1]
                if (a ~ /:/) { split(a, x, ":"); a = x[length(x)] }
                if (a == port) mp = 1
            }
            if ($0 ~ /^[[:space:]]*server_name[[:space:]]/) {
                tmp = $0
                sub(/^[[:space:]]*server_name[[:space:]]+/, "", tmp)
                sub(/;.*/, "", tmp)
                k = split(tmp, nm, /[[:space:]]+/)
                for (i = 1; i <= k; i++) {
                    # server_name 为空时按默认 server 处理 (_ 也视为默认)
                    if (nm[i] == name || (name == "" && (nm[i] == "" || nm[i] == "_"))) {
                        mn = 1; break
                    }
                }
            }
            if (depth <= 0) {
                if (mp && mn) { print "1"; exit 0 }
                in_server = 0; mp = 0; mn = 0
            }
        }' "$f" | grep -q 1; then
            echo "$f"
            return 0
        fi
    done
    return 1
}

# 证书存在且剩余有效期大于 30 天
cert_valid() {
    if [ ! -f "$CRT_FILE" ] || [ ! -f "$KEY_FILE" ]; then return 1; fi
    if ! openssl x509 -noout -in "$CRT_FILE" >/dev/null 2>&1; then return 1; fi
    openssl x509 -checkend $((30 * 86400)) -noout -in "$CRT_FILE" >/dev/null 2>&1
}

# 证书是否已被某个 nginx 配置引用(视为已部署)
cert_deployed() {
    local f
    for f in $CONF_FILES; do
        [ -f "$f" ] || continue
        if grep -qsF "$CRT_FILE" "$f"; then return 0; fi
    done
    return 1
}

# 覆盖类操作前确认, 取不到终端时视为拒绝
confirm() {
    local msg="$1" ans=""
    if [ -t 0 ]; then
        printf '%s [y/N] ' "$msg"
        read -r ans || ans=""
    elif { exec 3</dev/tty; } 2>/dev/null; then
        printf '%s [y/N] ' "$msg" >&3
        read -r ans <&3 || ans=""
        exec 3<&-
    else
        echo "未检测到可用终端, 已跳过覆盖操作" >&2
        return 1
    fi
    case "$ans" in
        y|Y|yes|YES) return 0 ;;
        *) return 1 ;;
    esac
}

# 生成自签名证书(10 年, 含 SAN), 先写临时文件, 成功后再覆盖, 避免半成品
gen_cert() {
    local cnf tmp_key tmp_crt err san="" hn ip
    mkdir -p "$SSL_DIR"
    cnf=$(mktemp)
    tmp_key=$(mktemp)
    tmp_crt=$(mktemp)
    err=$(mktemp)

    san="DNS:localhost,IP:127.0.0.1"
    if [ -n "$SERVER_NAME" ]; then
        if is_ip "$SERVER_NAME"; then
            san="IP:${SERVER_NAME},${san}"
        else
            san="DNS:${SERVER_NAME},${san}"
        fi
    fi
    hn=$(hostname 2>/dev/null || true)
    if [ -n "$hn" ]; then san="${san},DNS:${hn}"; fi
    for ip in $(hostname -I 2>/dev/null || true); do
        case ",${san}," in
            *",IP:${ip},"*) ;;
            *) san="${san},IP:${ip}" ;;
        esac
    done

    cat > "$cnf" <<EOF
[req]
prompt = no
distinguished_name = dn
x509_extensions = v3_req
[dn]
CN = ${CERT_CN}
[v3_req]
subjectAltName = ${san}
basicConstraints = CA:FALSE
keyUsage = digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
EOF

    if ! openssl req -x509 -nodes -newkey rsa:2048 \
        -keyout "$tmp_key" -out "$tmp_crt" -days "$CERT_DAYS" \
        -config "$cnf" >/dev/null 2>"$err"; then
        echo "错误：生成自签名证书失败" >&2
        cat "$err" >&2
        rm -f "$cnf" "$tmp_key" "$tmp_crt" "$err"
        exit 1
    fi
    rm -f "$cnf" "$err"

    chmod 600 "$tmp_key"
    chmod 644 "$tmp_crt"
    mv -f "$tmp_key" "$KEY_FILE"
    mv -f "$tmp_crt" "$CRT_FILE"
    echo "证书已写入：$CRT_FILE（有效期 ${CERT_DAYS} 天，SAN: ${san}）"
}

restart_nginx() {
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet nginx 2>/dev/null; then
        systemctl restart nginx
    else
        nginx -s reload 2>/dev/null || nginx
    fi
}

# ─── 2. 已有有效证书且已部署: 只换证书并重启 ─────────────
CONF_FILES=$(collect_conf_files)

if cert_valid && cert_deployed; then
    end_date=$(openssl x509 -noout -enddate -in "$CRT_FILE" | sed 's/^notAfter=//')
    echo "检测到已部署且有效的证书：$CRT_FILE"
    echo "  到期时间：$end_date"
    echo "  该证书已被 nginx 配置引用，将只重新生成证书文件并重启 nginx。"
    if ! confirm "确认覆盖现有证书文件并重启 nginx?"; then
        echo "已取消，未做任何修改。"
        exit 0
    fi
    gen_cert
    restart_nginx
    echo "完成：证书已更新，nginx 已重启。"
    exit 0
fi

# 证书已存在但无效/未被引用: 走完整部署流程, 覆盖前同样确认
if [ -f "$CRT_FILE" ] || [ -f "$KEY_FILE" ]; then
    echo "已存在证书文件：$CRT_FILE"
    if ! cert_valid; then echo "  当前证书无效或剩余有效期不足 30 天。"; fi
    if ! cert_deployed; then echo "  该证书未被 nginx 配置引用。"; fi
    if ! confirm "将覆盖上述证书文件，确认继续?"; then
        echo "已取消，未做任何修改。"
        exit 0
    fi
fi

gen_cert

# ─── 3. 定位目标 server 块 ───────────────────────────────
TARGET_CONF=$(find_server_conf "$SERVER_NAME" "$PORT" || true)

if [ -z "$TARGET_CONF" ]; then
    echo "未找到 server_name='${SERVER_NAME}' port=${PORT} 对应的配置，将新建。"
    TARGET_CONF="${NGINX_DIR}/conf.d/selfsigned_${PORT}.conf"
    mkdir -p "$(dirname "$TARGET_CONF")"
    if ! grep -qE 'include[[:space:]]+.*conf\.d/\*\.conf' "$NGINX_CONF"; then
        echo "在 nginx.conf 的 http 块内追加 include conf.d/*.conf"
        sed -i "/^[[:space:]]*http[[:space:]]*{/a\\    include ${NGINX_DIR}/conf.d/*.conf;" "$NGINX_CONF"
    fi
    cat > "$TARGET_CONF" <<EOF
server {
    listen ${PORT} ssl;
    server_name ${SERVER_NAME:-_};

    location / {
        proxy_pass http://${APP_ADDR};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
EOF
    echo "已创建配置：$TARGET_CONF"
else
    echo "找到匹配配置：$TARGET_CONF"
fi

# ─── 4. 备份并注入 ssl 指令 ──────────────────────────────
# 备份与临时文件必须放在 nginx 不会 include 的目录:
# sites-enabled/* 这类无后缀过滤的通配符会把同目录下的 default.bak.xxx
# 也当作配置加载, 直接触发 "a duplicate default server for 0.0.0.0:443"
BACKUP_DIR="${NGINX_DIR}/backup"
mkdir -p "$BACKUP_DIR"
BACKUP="${BACKUP_DIR}/$(basename "$TARGET_CONF").bak.$(date +%Y%m%d%H%M%S)"
TMP_CONF="${BACKUP_DIR}/.$(basename "$TARGET_CONF").tmp.$$"
cp "$TARGET_CONF" "$BACKUP"
echo "原配置已备份：$BACKUP"

# 旧版本曾把备份留在配置目录, 已被 include 加载的必须移走, 否则 nginx -t 仍会报错
for old in "$(dirname "$TARGET_CONF")"/*.bak.*; do
    if [ -f "$old" ]; then
        echo "警告：发现遗留备份 $old" >&2
        echo "      它可能被 nginx 的 include 通配符加载并触发 server 冲突。" >&2
        if confirm "是否将其移动到 ${BACKUP_DIR}/ ?"; then
            mv "$old" "${BACKUP_DIR}/$(basename "$old")"
            echo "已移动：$old -> ${BACKUP_DIR}/"
        fi
    fi
done

# 仅在 端口+server_name 都匹配的 server 块内操作:
#   - 删除该块内已有的 ssl_certificate / ssl_certificate_key 行
#   - listen 缺 ssl 参数时补上
#   - 在块首插入证书指令
if ! awk -v port="$PORT" -v name="$SERVER_NAME" \
    -v crt="$CRT_FILE" -v key="$KEY_FILE" '
function flush_block(   i, l, tmp, a, x) {
    if (!(mp && mn)) {
        for (i = 1; i <= n; i++) print buf[i]
        n = 0
        return
    }
    for (i = 1; i <= n; i++) {
        l = buf[i]
        if (l !~ /^[[:space:]]*listen[[:space:]]/) continue
        if (l ~ /(^|[[:space:]])ssl([[:space:];]|$)/) continue
        tmp = l
        sub(/^[[:space:]]*listen[[:space:]]+/, "", tmp)
        split(tmp, p, /[[:space:];]+/)
        a = p[1]
        if (a ~ /:/) { split(a, x, ":"); a = x[length(x)] }
        if (a != port) continue
        if (l ~ /;[[:space:]]*$/) sub(/;[[:space:]]*$/, " ssl;", l)
        else l = l " ssl"
        buf[i] = l
    }
    for (i = 1; i <= n; i++) {
        if (i == open_ln + 1) {
            print "    ssl_certificate     " crt ";"
            print "    ssl_certificate_key " key ";"
            print "    ssl_protocols TLSv1.2 TLSv1.3;"
            print "    ssl_ciphers HIGH:!aNULL:!MD5;"
        }
        l = buf[i]
        if (i > open_ln && l ~ /^[[:space:]]*ssl_certificate[[:space:]]/) continue
        if (i > open_ln && l ~ /^[[:space:]]*ssl_certificate_key[[:space:]]/) continue
        print l
    }
    n = 0
}
BEGIN { in_server = 0; depth = 0; n = 0; mp = 0; mn = 0; pending = 0; open_ln = 1 }
{
    if (!in_server) {
        if ($0 ~ /^[[:space:]]*server[[:space:]]*\{/) {
            in_server = 1; depth = 1; n = 0; mp = 0; mn = 0; open_ln = 1
            buf[++n] = $0
            next
        }
        if ($0 ~ /^[[:space:]]*server[[:space:]]*$/) { pending = 1; print; next }
        if (pending && $0 ~ /^[[:space:]]*\{/) {
            pending = 0; in_server = 1; depth = 1; n = 0; mp = 0; mn = 0; open_ln = 2
            buf[++n] = $0
            next
        }
        pending = 0
        print
        next
    }

    buf[++n] = $0
    o = gsub(/\{/, "{"); c = gsub(/\}/, "}")
    depth += o - c

    if ($0 ~ /^[[:space:]]*listen[[:space:]]/) {
        tmp = $0
        sub(/^[[:space:]]*listen[[:space:]]+/, "", tmp)
        split(tmp, p, /[[:space:];]+/)
        a = p[1]
        if (a ~ /:/) { split(a, x, ":"); a = x[length(x)] }
        if (a == port) mp = 1
    }
    if ($0 ~ /^[[:space:]]*server_name[[:space:]]/) {
        tmp = $0
        sub(/^[[:space:]]*server_name[[:space:]]+/, "", tmp)
        sub(/;.*/, "", tmp)
        k = split(tmp, nm, /[[:space:]]+/)
        for (i = 1; i <= k; i++) {
            if (nm[i] == name || (name == "" && (nm[i] == "" || nm[i] == "_"))) {
                mn = 1; break
            }
        }
    }

    if (depth <= 0) {
        flush_block()
        in_server = 0; mp = 0; mn = 0
    }
}
END { if (in_server && n) flush_block() }
' "$TARGET_CONF" > "$TMP_CONF"; then
    echo "错误：处理配置失败，已回滚 $TARGET_CONF" >&2
    rm -f "$TMP_CONF"
    cp "$BACKUP" "$TARGET_CONF"
    exit 1
fi
mv "$TMP_CONF" "$TARGET_CONF"
echo "配置已更新：$TARGET_CONF"

# ─── 5. 校验并重启, 失败自动回滚 ─────────────────────────
if ! nginx -t; then
    echo "错误：nginx 配置校验失败，正在回滚 $TARGET_CONF" >&2
    cp "$BACKUP" "$TARGET_CONF"
    exit 1
fi

restart_nginx

echo "部署完成。访问 https://${SERVER_NAME:-<本机IP>}:${PORT}/ （自签名证书，浏览器需手动信任）"
