# GrowAgent 单机部署与值守

在现有公网实例上更新 RAG 前请先阅读 [云端部署交接](CLOUD_RAG.md)。以下首次安装说明仅适用于空实例。

适用 Ubuntu 24.04 amd64、宿主机 Nginx 1.24、Docker 29 和 Compose v2.40。所有服务器命令用 root shell 执行，先核对 SSH 主机指纹。默认仅通过 SSH 隧道使用。无需外部镜像仓库、常驻开发机、Node、宿主机 Python、Milvus 或额外端口。

## 制作与传输

从干净的 GrowAgent 提交根目录用 Windows 自带脚本宿主 5.1+ 或 7+ 运行 `deploy/package.ps1`（Node 22+、npm、tar、Docker Linux amd64，需要可访问 Docker Hub 和 PyPI 的构建机）。脚本先把 `VERSION`、`SHA256SUMS` 与 `deploy/` 文本规范化为 LF + UTF-8 无 BOM，再计算并自检 SHA256，避免 Windows CRLF 导致 Linux 校验失败。脚本使用 npm ci 和 Vite 正式构建，固定同源 /api、VITE_USE_MOCKS=false、VITE_PROXY_AUTH=true。Docker 多阶段构建使用 Python 3.11 slim、uv 0.11.24 和 uv.lock，同步基础和 cloud 轻量组 wheel，直接从 /app/src 导入 por。基础镜像标签会更新，复用已校验的同一份归档才能保证镜像完全一致。不要在生产主机上构建。

输出 `.tmp/releases/<完整 SHA>.tar` 和同名目录，包含 VERSION、SHA256SUMS、images.tar（growagent:SHA 和 postgres:17-alpine）、dist、deploy。保留外层 SHA256，独立安全传递给操作者。不要上传工作目录、.env、个人资料、开发库或本地测试数据。归档中无生产凭据。打包脚本兼容 Windows 自带脚本宿主 5.1 与 7+，可直接在仓库根目录执行 `deploy/package.ps1`。上传示例：

```powershell
$sha = git rev-parse HEAD
scp ".tmp/releases/$sha.tar" "user@host:growagent-$sha.tar"
```

## 首次部署

检查 `ss -lntp` 中 8080 和 8000 未占用，确认无同名站点、Compose 项目或旧数据卷。检查 free -m、df -h、docker compose version、curl、openssl、www-data 组。只需受限 SSH 入站。以下替换 SHA、校验值和上传路径。先验外层包再执行其中脚本。

```bash
sudo -i
set -e
sha=<40位提交>
sum=<64位外层SHA256>
bundle=/home/user/growagent-$sha.tar
echo "$sum  $bundle" | sha256sum -c -
install -d -m 700 /srv/growagent/releases
mkdir -m 700 "/srv/growagent/releases/$sha"
cd "/srv/growagent/releases/$sha"
tar --no-same-owner -xf "$bundle"
test "$(cat VERSION)" = "$sha"
bash deploy/ops.sh verify
systemctl enable --now docker
bash deploy/ops.sh init
bash deploy/ops.sh install
```

init 仅运行一次，交互隐藏输入中国大陆百炼 Key 和 demo 的独立高强度密码（至少 16 位，建议密码管理器生成），用 OpenSSL 分别生成三个 256 位随机数。禁止在聊天、命令行参数或工单中传真实密钥。/srv/growagent/.env 为 root:root 0600，/etc/nginx/growagent.htpasswd 为 root:www-data 0640。环境字段见 env.example，可在 install 前用安全编辑器调整。勿把模板直接当成已填配置。不要在部署 shell 中另行 export 同名变量，Compose 优先使用 shell 变量。

| 设置 | 用途 |
| --- | --- |
| PG_ADMIN_PASSWORD、DB_PASSWORD | PostgreSQL postgres 管理员及 growagent 普通角色的独立十六进制口令，首次建卷生效。后续改密需先在 psql 用 `\password` 同步修改角色并重建容器 |
| OWNER、API_TOKEN | 唯一稳定用户（默认 demo）和 64 位小写十六进制后端令牌。Compose 组装 POR_API_TOKENS，安装脚本写入 root 0600 的 /etc/nginx/growagent-token.inc。轮换后重跑 install |
| DASHSCOPE_API_KEY、POR_MODEL、POR_ROUTER_MODEL、POR_SUMMARY_MODEL、POR_MEMORY_MODEL | 百炼业务 qwen-plus，路由、摘要、记忆合并用 qwen-flash。供应商默认 dashscope，超时 90 秒，Memory 也需要百炼 |
| POR_MAX_MODEL_CALLS、POR_MAX_TOOL_CALLS、POR_MAX_SEARCH_CALLS、POR_TOKEN_LIMIT | 同一 Run 的业务模型、工具、搜索次数与已结算 Token 准入阈值。默认 16、16、4、80000。包括路由、摘要及委派。提交后的 Memory 单列用量，在途调用可能超阈值。另在供应商处设可用额度和费用提醒 |
| POR_ENABLE_TAVILY、TAVILY_API_KEY | 默认禁用。启用需独立搜索密钥并接受查询外发 |
| 固定配置 | RELEASE 取 VERSION。API_PORT 默认 8000，WORKSPACE 默认 /srv/growagent/workspace，生产保持原值以匹配站点、备份。POR_DATABASE_URL 由 DB_PASSWORD 组装，POR_DB_POOL_SIZE=2、POR_DB_MAX_OVERFLOW=3 限制同步池，异步会话继续 NullPool。POR_ENABLE_MEMORY=true、POR_ENABLE_RAG 默认 false、POR_WORKSPACE_DIR=/workspace。禁用 SDK tracing，限制数值库线程 |

### 可观测性（可选，默认关闭）

- Phase 05.3 起默认 `OBSERVABILITY_ENABLED=false`，未配置 Langfuse 凭据或 SDK 初始化失败时业务仍可正常启动；关闭时不导入 SDK、不创建后台导出线程，Worker 任务子进程无额外初始化。
- 仅需开启时，用 root 在 `/srv/growagent/.env`（0600）中以安全编辑器加入 `OBSERVABILITY_ENABLED=true`、`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_BASE_URL`（US 区 `https://us.cloud.langfuse.com`）、`LANGFUSE_TRACING_ENVIRONMENT=production`；`LANGFUSE_TIMEOUT` 默认 5 秒、`OBSERVABILITY_SHUTDOWN_TIMEOUT_SECONDS` 默认 5 秒。禁止把真实密钥写入命令行、工单、日志或归档；环境变量由 Compose 透传给 API 与 Worker。
- 首次升级先以监控关闭启动并完成对话、RAG 入库/检索、Memory/Wiki 冒烟；再启用监控并通过 `bash deploy/ops.sh compose config -q` 与 `up -d` 重建 API/Worker，在 Langfuse 控制台回读测试 Trace，确认 `input/output` 为空且无个人资料。
- 监控为旁路：OTLP 导出在 SDK 后台线程异步批量执行，队列有界（默认 2048，满时丢弃）、失败批次按 `LANGFUSE_TIMEOUT` 有限重试后丢弃、日志限频；任何上报异常或网络中断不影响业务正确性。Worker 监督进程持有唯一客户端，任务子进程仅发送白名单元数据，仍按任务隔离退出释放内存。
- 需要立即关闭监控时，将 `OBSERVABILITY_ENABLED=false` 写回 env 并重建 API/Worker（`bash deploy/ops.sh compose up -d --force-recreate api`，RAG 开启时包含 `--profile rag` 的 worker）；无需回滚镜像或删除数据。资源上限维持 API 512 MiB、Worker 448 MiB/0.8 CPU、PostgreSQL 256 MiB，健康检查 `python -m por.rag.heartbeat` 不依赖监控、网络或 SDK。

install 校验（含 `ops.sh verify` 换行与 SHA256 检查）、docker load、创建 10001:10001 模式 0700 的工作区，执行 `docker compose --env-file /srv/growagent/.env -f compose.yaml up -d --wait --wait-timeout 150`（包装器导出 RELEASE），等待 API 与 Worker 健康检查通过，用已认证 /sessions 预热建表。Worker 健康检查由进程内每 5 秒刷新的本地心跳驱动，探针 `python -m por.rag.heartbeat` 仅用标准库读取心跳文件（timeout 15s、interval 15s、retries 3、start_period 30s），不导入数据库或 SDK，不访问 HTTP 端口或付费云服务，空闲和长时间解析任务都不会被误判；心跳过期、缺失或非 Cloud RAG 模式时返回失败。空卷先由官方入口创建 growagent 数据库，init.sql 创建非超级用户并授予库所有权。健康检查实际以应用角色登录。Store.prepare 使用 PostgreSQL 锁、create_all、ensure_columns 和 SDK 初始化，知识表在首个资料请求创建。已有卷不会重跑 init.sql。

脚本首装复制 nginx.conf 到 /etc/nginx/sites-available/growagent，链接到 sites-enabled，nginx -t 后切换 /var/www/growagent/current 和 /srv/growagent/current，启动并重载 Nginx。更新保留现有站点以免覆盖域名和 TLS，需对比新模板，合入安全变更后再 nginx -t 并 reload。API 仅映射 127.0.0.1:8000，数据库无宿主机端口。API 单进程非 root，退出宽限 120 秒。两个容器均自动重启，每个最多 3 份 10 MiB 日志。

## 访问和验收

在客户端运行 `ssh -N -L 127.0.0.1:18080:127.0.0.1:8080 user@host`，浏览器访问 http://127.0.0.1:18080 。Basic 用户 demo。服务器运行以下命令，curl -u demo 时交互输入 Basic 密码。

```bash
cd /srv/growagent/current
bash deploy/ops.sh compose ps
curl -i http://127.0.0.1:8080/api/sessions -H 'X-User-Id: demo'   # 401
curl -i http://127.0.0.1:8000/sessions -H 'X-Owner: demo'          # 401
curl -fsS -u demo http://127.0.0.1:8080/api/health
curl -fsS -u demo http://127.0.0.1:8080/api/capabilities
curl -fsS -u demo -H 'X-GrowAgent: 1' -X POST http://127.0.0.1:8080/api/sessions
bash deploy/ops.sh compose logs --tail 60 api db
docker stats --no-stream
free -m
df -h
```

检查 personal=false。新建会话，用合成问题测试学习、求职、SSE 增量、执行详情、停止、重试和历史；会产生少量费用。编辑 Memory、Wiki 后刷新，再重启验证。原件可上传、查看、下载和删除，不解析，重新启用完整 RAG 后可重新索引。勿公开真实个人数据。浏览器关闭时 Basic 凭据可能仍被缓存，演示建议用独立无痕窗口并关闭全部窗口。所有拿到密码的人共享一个可读写身份，勿向陌生人分发。

站点统一 Basic Auth，/api/ 去前缀，代理覆盖 Authorization，trusted_owner 只按令牌取身份。非只读请求要求 X-GrowAgent: 1 且拒绝跨站浏览器请求，不开放 CORS。每 IP 10 请求/秒允许短突发，对话全站 6 次/分钟、突发 2、同时最多 2 条。SSE 关闭代理缓冲和缓存，读超时 300 秒，客户端断开会传到后端。静态 assets 私有缓存 7 天，入口和 API 不存储；SPA 深链回退 index.html。参考 [Nginx Basic Auth](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) 与 [代理指令](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。

公网仅用 HTTPS。先绑定域名并完成 DNS 验证取得证书（可用 certbot certonly --manual --preferred-challenges dns -d 域名，手动 DNS 需安排续期）。确认实际证书文件存在后，给同一受保护 server 增加 listen 443 ssl、真实 server_name 和 certbot certificates 列出的 fullchain、privkey 路径对应的 ssl_certificate、ssl_certificate_key 指令，保留回环监听。nginx -t、systemctl reload nginx，安全组仅按需开放 443，测试证书链及匿名 401。没有证书时仅使用 SSH 隧道。不要对公网开放 8080、8000、5432 或明文登录。避免对外粘贴 nginx -T、docker inspect、compose config 的完整输出。

## 数据、更新、恢复

- 固定项目 growagent 的 growagent_pgdata 卷存 por_app 下会话、标题、滚动摘要、Run/预算/trace、growth_messages、growth_evidence 工具原文、growth_wiki_changes、知识元数据和 public 下 SDK 原始消息。工具证据按 owner、会话、Run 回查，无独立工具文件卷。
- /srv/growagent/workspace/users/demo/ 存 memory/{profile,progress}.md、wiki/ 页面和 index.md、settings.json、documents/。两类存储必须一起保留。密钥、Basic 凭据和站点配置另做受控加密备份。应用代码、静态资源、镜像均可重建。构建缓存、校验过的重复上传 tar 可清理，至少保留当前和上一完整解包版本。禁止 down -v 或带卷清理。
- 日常在 /srv/growagent/current 下使用 `bash deploy/ops.sh compose stop`、`bash deploy/ops.sh compose up -d --wait`、`bash deploy/ops.sh compose restart api`、`bash deploy/ops.sh compose logs --tail 100 -f api`。更改环境后重新 install，restart 不刷新环境。
- 更新前暂停访问、等待 Run 结束。运行 `bash /srv/growagent/current/deploy/ops.sh backup`，API 短暂停止后自动启动。确认 /srv/growagent/backups/UTC时间/ 下 SHA256SUMS、db.dump、workspace.tgz、VERSION 完整，异地加密保存。新包按首次流程校验解压，跳过 init，运行新目录的 `bash deploy/ops.sh install`。安装中途失败也要核对 compose ps 和实际镜像。切换非零停机，旧页面需刷新。
- 结构向后兼容时用 `bash /srv/growagent/releases/旧SHA/deploy/ops.sh install` 回滚前后端，保持当前 `/srv/growagent/.env`（特别是有效的 `DASHSCOPE_API_KEY`）不变；备份中的 `server.env` 仅审计留档，不用来覆盖生产 env。先核对新旧站点和 PG 小版本，禁止直接跨 PG 大版本换卷。凭据轮换与应用回滚分开处理；删列、语义变化、不可逆升级需匹配旧包和升级前全套备份，切回备份会失去之后的写入。不能以恢复旧环境文件的方式回退已失效 Key。
- 恢复演练在隔离空环境，生产恢复前保留现有卷与工作区并停止流量。用对应 VERSION 的发布目录及已恢复凭据，加载 images.tar。以下仅在全新空卷、无 workspace 时执行，禁止覆盖现有库。若在同机恢复，先备份、停原栈、迁出旧 workspace，另选新项目名并在后续运维持续使用该项目名，避免连错卷。

```bash
set -e
b=/srv/growagent/backups/替换时间
(cd "$b" && sha256sum -c SHA256SUMS)
cd "/srv/growagent/releases/$(cat "$b/VERSION")"
test ! -e /srv/growagent/workspace
docker load -i images.tar
chmod 644 deploy/init.sql
bash deploy/ops.sh compose up -d --wait db
bash deploy/ops.sh compose exec -T db pg_restore --exit-on-error -U postgres -d growagent < "$b/db.dump"
tar -C /srv/growagent -xzf "$b/workspace.tgz"
chown -R 10001:10001 /srv/growagent/workspace
bash deploy/ops.sh install
```

## 排障

401 检查密码、www-data 读权限及令牌一致性。403 检查是否使用配套 dist 与同源请求头。429 检查限流与 Run 回执，等待后再试。502 检查 API 健康、DB 登录、百炼模型授权和出网，避免盲目重试。SSE 卡住检查上层代理缓冲、超时及浏览器断开。文件失败核对 UID/GID、挂载及磁盘空间。OOM 检查 docker stats、内核日志和容器 OOMKilled，先减少并发和上传负载。Worker 一直 starting/unhealthy 时先看 worker 日志与心跳（`compose ps`、`compose logs worker`），不要跳过健康检查；空白/纯色图片会明确失败并保留原件，可确认内容后重新处理。硬退出可能留下 running 记录，先核对真实执行状态，避免重复计费。密钥泄露立即在供应商及站点轮换。
