# GrowAgent 单机云端 RAG 更新手册

仅用于已有部署，Linux amd64、单机 Compose、宿主机 Nginx。实际版本在归档 VERSION，文件校验在 SHA256SUMS。部署前另核验交付方给的外层 tar SHA256。首次安装见 README.md。禁止在公网主机拉包构建、开新端口、修改现有 HTTPS / Basic Auth / 可信身份、自动开通产品或批量外发历史资料。

## 已知边界

- 默认关闭。启用后，**新上传**文件将按配置发送检索文本到北京百炼及 Zilliz。新用户和共享 Basic Auth 站点的 owner 映射仍沿用旧逻辑。共享一个密码的人共用同一个知识库。开启前须告知使用者。每次聊天可单独关闭个人检索；不影响 Tavily。上传与当前回合是否检索是两个开关。
- [文本向量同步 API](https://help.aliyun.com/zh/model-studio/text-embedding-synchronous-api) 使用北京的 DASHSCOPE_API_KEY，模型 text-embedding-v4，1024 维，文档和查询使用不同 text_type。官方同步接口单行上限 8192 Token、每批最多 10 行；480 是本应用的业务分块目标，不是模型硬限制。分块用轻量 UTF-8 字节预算（目标 480 对应 1440 字节，最终序列化后另限 8000 字节，低于 8192 Token 上界），不加载本地 Tokenizer；`token_count`/`locator.token_count_unit` 表示 UTF-8 字节上界，不是模型 Token。实际费用只按接口 `usage.total_tokens` 统计。
- [Zilliz 中国站](https://cloud.zilliz.com.cn/) 的已授权集群连接页复制公网 HTTPS Endpoint，API Keys 配置独立最小权限凭据。首建需要创建集合、索引和加载权限，运行需读写删、元数据和加载权限。仅使用新 ga_v4_ 前缀集合。PyMilvus 3.0.5，强一致，chinese，AUTOINDEX，Dense COSINE、原生 BM25、RRF。没有静默向量降级。Free 连续 7 天无操作可能挂起，按[官方手册](https://docs.zilliz.com.cn/docs/free-and-serverless-clusters)恢复。故障不能当作无命中。
- [ParseX 鉴权](https://help.aliyun.com/zh/model-studio/parse/authentication)使用北京空间 ID 及同空间有权限的百炼 Key。正式实现优先使用已验证的 DashScope Files API（北京）：`POST /compatible-mode/v1/files`（`purpose=data`，`X-DashScope-Inner-Include-Url: true`）上传私有临时文件，取得 `oss://bailian/{file_id}`，再以 `X-DashScope-OssResourceResolve: enable` 提交 ParseX；不创建 OSS 桶、不生成公开链接、不引入其他云服务。直接提交 `oss://<upload_dir>` 会返回 FileUrlLegal，代码不会接受任意外部 URL 或未校验 OSS 路径。解析结束（成功、失败、超时）均尝试删除临时文件；删除失败写入 `por_app.rag_temp_files` 台账由 Worker 定期重试或 `worker retry-cleanup` 补偿。日志不输出凭据、签名 URL 或文档正文。
- [解析结果](https://help.aliyun.com/zh/model-studio/parse/parse-result)按 biz_id 轮询并分片读取 layouts。真实返回字段为 `text`、`type`、`pageNum`（0 基）、`pos`、`markdownContent`：代码把 pageNum 转为 1 基页码（0 正确映射为第 1 页），保留标题/章节路径、阅读顺序、`pos` 原始点与派生 bbox（坐标系标记 `parsex_layout_pos`，不编造缺失定位）；表格优先使用 `markdownContent` 保留结构，文本使用 `text`，同一 layout 不重复入库。提交遇到 5xx/超时不自动重试以避免重复计费；轮询 429/网络/服务端错误有限重试，总超时由 `POR_RAG_TASK_TIMEOUT` 限制，任务超时可用持久化 parse_id 续查而不重复提交。远程失败或缺失正文不会标记 ready。双栏排版仍可能存在阅读顺序交错，轻量规则仅记录 `multi_column_risk`，属于已记录限制。纯文字 PPTX 使用本地 OOXML，按幻灯片关系表还原页序和标题。没有安全来源时图片、扫描、复杂表格/图形幻灯片等明确失败并保留原件。不要把 workspace 设为静态目录，不读取用户填写的 source_url 作为解析入口。
- 私有预签名 HTTPS URL 适配仍保留但默认不要求。**只在单独获批且已有私有存储时**，由受信任的签名流程为同一份文件提供短时 HTTPS OSS GET 签名链接，以原件小写 SHA256 加 .url 命名，写到宿主 workspace 下独立的 .parsex-links/，目录 0700、文件 0600、属主 10001，绝不放在 users 或站点内。设置 POR_RAG_SIGNED_URL_DIR=/workspace/.parsex-links 和 POR_RAG_WORKSPACE_ID。链接是临时访问凭证，限定单对象、仅 GET、仅覆盖任务时间，事后清理，备份按密钥管理。若该 doc 无映射文件则回退到 Files API 私有上传；若映射存在但 URL 非 https/*.aliyuncs.com/*签名参数则直接拒绝，不静默降级。该适配器不签发 URL。无法验证的页号、源偏移保持空，字符区间针对存储的解析正文。ParseX [图文在线价格](https://help.aliyun.com/zh/model-studio/parse/pricing) ¥0.02/计费页，首次 3000 页赠额一次性，用完自动按量，OSS 和流量另算。

## 本版验收边界

- 已用杭州 Free 的独立临时集合验证 PyMilvus、chinese、BM25 Function、双 AUTOINDEX、RRF、用户与附件过滤、插入、删除、超时及重新连接。不得把测试集合名当作生产集合。新建 ga_v4_ 前缀集合，模型、解析版本或分块配置变更时另选名称。
- 本版已完成真实北京空间 ParseX Files API 私有上传、`oss://bailian/{file_id}` 提交、layout 字段映射、成功/失败/超时清理及合成专项样本验证；清理台账只在 Worker 及独立测试库使用，测试后删除。若新空间未开通 ParseX，提交仍会返回 401/403，图片、扫描件和复杂文档应保持明确 failed 并保留原件，不得静默入库不完整内容。首次启用前仍按[快速开始](https://help.aliyun.com/zh/model-studio/parse/quickstart)由账号负责人核实入口、权限、赠额与计费。控制台本地上传和 REST API 的 file_url 是不同入口。
- Files API 是百炼临时私有文件服务（非公开永久链接），不用于公开分发；代码用后删除并补偿重试。若改用预签名私有 OSS，必须先由负责人核准费用与权限，按上文校验规则人工提供映射，不自动创建桶或签发 URL。
- 本版解析路由：普通文本 PDF/简单 DOCX/PPTX/文本与标准 Markdown 表格走本地；PDF 中约 8% 以上且非装饰的图片、扫描/图形、栅格表格、乱码或极少有效文本（<8 个非空白字符）转 ParseX；小角标 Logo、单纯横线路径和单独空白页不触发远程；复杂 DOCX 表格/图片/合并单元格仍转 ParseX。双栏风险只标记 `multi_column_risk`，不保证顺序修复。明确空白/纯色图片在本地直接失败并保留原件，不会上传 ParseX，也不依赖特定虚构文本做硬编码过滤；稀疏文字、手写笔记、浅色扫描件与普通截图仍按正常图片路由远程。所有未获安全通道的复杂件明确失败，不标成已支持。

## 更新顺序

1. 复核旧版本、空间、可用内存、目录、端口和站点是否符合预期。确保在已有服务器维护窗口运行，保留现有 /srv/growagent/.env、OWNER、密钥、工作目录、数据库卷、证书、Basic Auth 和 Tavily 设置。以下用 root shell，不开启 xtrace，禁止在日志输出完整 env、docker inspect 或未脱敏 Compose 配置。若原路径不同，停止并按现场情况核对。

```bash
set -euo pipefail
umask 077
base=/srv/growagent
old=$(readlink -f "$base/current")
cd "$old"
cat VERSION
free -m
df -h "$base"
docker compose version
nginx -t
bash deploy/ops.sh compose ps
bash deploy/ops.sh backup
# 把刚生成的备份目录记录到变更单
backup=$(ls -td "$base"/backups/*/ | head -1)
(cd "$backup" && sha256sum -c SHA256SUMS)
cp -p "$base/.env" "$backup/server.env" # 仅审计留档，应用回滚不得用它覆盖生产 .env
cp -a /etc/nginx/sites-available/growagent "$backup/site"
printf '%s\n' "$old" > "$backup/previous"
```

旧版备份会短暂停 API，新版同时暂停运行中的 Worker。核对 db.dump、workspace.tgz、上一版本及凭据备份权限，保留旧离线镜像包。勿在生产库覆盖恢复。备份后直到验收完暂停外部写入。

2. 设置当前交付的完整 SHA、包路径和外层散列，使用全新目录。不要执行 init 初始化站点。

```bash
: "${sha:?set release SHA}" "${bundle:?set tar path}" "${sum:?set SHA256}"
[[ $sha =~ ^[0-9a-f]{40}$ ]]
printf '%s  %s\n' "$sum" "$bundle" | sha256sum -c -
mkdir -m 700 "$base/releases/$sha"
cd "$base/releases/$sha"
tar --no-same-owner -xf "$bundle"
test "$(cat VERSION)" = "$sha"
bash deploy/ops.sh verify
docker load -i images.tar
```

`ops.sh verify` 会拒绝 CRLF 的 `VERSION`/`SHA256SUMS`/`ops.sh` 并执行 `sha256sum -c SHA256SUMS`；校验失败时不得继续安装或跳过校验。

3. 只合并 deploy/env.example 新字段到 /srv/growagent/.env，用本地安全编辑器，root 0600，单项单行，勿 export 同名变量。不要用模板覆盖生产 env。测试前在服务器确认 DNS、443、集群白名单，禁止用 curl -k，禁止把密钥写进命令行。

|字段|用途|
|---|---|
|POR_ENABLE_RAG|使用小写 true 或 false，ops.sh 自动选择 rag profile|
|DASHSCOPE_API_KEY|沿用已有北京百炼 Key，授权 text-embedding-v4|
|POR_RAG_MILVUS_URI、POR_RAG_MILVUS_TOKEN|集群 HTTPS Endpoint 和 API Key，不能使用旧 BGE 库|
|POR_RAG_COLLECTION、POR_RAG_ANALYZER、POR_RAG_INDEX_TYPE|ga_v4_personal_v1、chinese、AUTOINDEX。版本配置改变先建新集合，保留旧集合|
|POR_RAG_WORKSPACE_ID、POR_RAG_SIGNED_URL_DIR|仅授权 ParseX 时填写北京空间 ID 即可使用 Files API 私有上传；POR_RAG_SIGNED_URL_DIR 仅在已有预签名映射时可选配置，缺少时保持空|
|POR_KNOWLEDGE_MAX_BYTES、POR_RAG_MAX_PAGES、POR_RAG_MAX_CHARS、POR_RAG_MAX_CHUNKS|默认 5242880、20、100000、300。DOCX 不保证可分页，另限制 ZIP 解压后 25 MiB、正文 XML 4 MiB 和图片 12 MP|
|POR_RAG_TIMEOUT、POR_RAG_TASK_TIMEOUT、POR_RAG_RETRIES|单次 RPC 15 秒、每文档/每远程任务总超时 180 秒、最多额外尝试 2 次。HTTP 超时不等于任务总超时；轮询超时只续查持久化 parse_id，不重复提交；清理失败进台账重试|
|POR_RAG_CHUNK_MAX_TOKENS、POR_RAG_EMBEDDING_BATCH_SIZE|默认业务目标 480（换算 1440 UTF-8 字节预算，最终序列化 8000 字节/输入保护，低于 v4 单行 8192 Token 上限）。默认每批 8 条，上限 10|
|POR_RAG_MODE、POR_RAG_DIMENSION、POR_RAG_CONCURRENCY|此镜像固定 cloud、1024、1。开发可用 local 和原 rag 依赖组。生产镜像无本地推理权重|

若 Zilliz 权限未确认，保持 false，可先部署只管理原件版本。准备启用时在 env 写 true，先检查，再安装。

```bash
getent hosts dashscope.aliyuncs.com
# zhost 仅填集群主机名，不含密钥、端口、路径
getent hosts "$zhost"
openssl s_client -connect "$zhost:443" -servername "$zhost" -verify_hostname "$zhost" -verify_return_error </dev/null >/dev/null
bash deploy/ops.sh compose config -q
bash deploy/ops.sh install
bash deploy/ops.sh compose ps
bash deploy/ops.sh compose logs --tail 40 worker
bash deploy/ops.sh compose exec -T worker python -m por.rag.worker status
```

install 校验包、保留已存在的站点文件、载入镜像、检查数据库。在 true 时先停止旧 Worker，执行一次性容器的 worker init，幂等创建/升级 por_app.knowledge_documents.indexed_version、por_app.rag_jobs，验证集合版本、索引和加载，再启动新服务。`compose up --wait` 会等待 API/DB 健康以及 Worker 本地心跳健康检查（`python -m por.rag.heartbeat`，仅标准库读取本地心跳，不访问 HTTP 端口、数据库或付费服务；探针 interval/timeout 15s、retries 3、start_period 30s）；空闲与长时间解析都不应被判失败，若等待超时先看 worker 日志与心跳文件。失败先停止发布；应用版本回滚按下方“降级和回滚”保留当前有效凭据，勿用旧 env 覆盖，勿绕过校验。默认 API_PORT=8000，脚本与已有 Nginx 上游一致时使用。确认原 HTTPS 域名、证书、Basic Auth、令牌注入、SSE 禁缓冲与联网开关未变。无需 Azure、Redis、额外宿主端口或服务器端构建。

4. 站点内先上传合成 Markdown，写入唯一编号及两个章节。观察 pending → processing → ready。重复上传返回相同 ID。分别验证无附件全库搜索、指定附件问答、关闭个人检索后普通 SSE、联网搜索、引用原文/章节/字符区间和 PDF 第二页。核对工具事件与引用 ID。删除后立即无法回查，等待清理完成再在云控制台按 owner 和 document_id 确认记录为零。只有不同可信身份才能验证多用户隔离，勿把共享站点密码当作多用户认证。若 ParseX 获批，再用合成表格与扫描图片验证，缺权限须显示 failed 并可重试。

5. 旧资料绝不自动扫描入库。按 owner 仅列出候选，先取得外发授权，再按单个 ID 执行。不要省去 --document，除非获得该 owner 全部资料的明确授权。已索引当前版本或已排队的任务会跳过。failed 在资料页手动重试。切模型/索引时换新集合并重新授权，不能混写。旧版本清理任务须在原版本配置下处理完再切换。

```bash
worker() { bash deploy/ops.sh compose exec -T worker python -m por.rag.worker "$@"; }
worker backfill --owner "$owner"
# 仅在明确授权后
worker backfill --owner "$owner" --document "$document_id" --approve-external
worker status
# 仅在修复远端故障后重试已耗尽的删除任务及未完成的 ParseX 临时文件清理
worker retry-cleanup
docker stats --no-stream
free -m
for service in api worker db; do
  bash deploy/ops.sh compose exec -T "$service" cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.events
done
```

API 512 MiB、PG 256 MiB、Worker 448 MiB/0.8 CPU，内存与 swap 合计上限相同。以实际 MemAvailable 和容器事件为准，禁止并行补索引。若低于 300 MiB、出现 OOM、普通对话明显变慢或反复 429，先停 worker，检查状态和版本。进程退出可恢复任务（孤儿 processing 会标记 failed 并允许手动重处理），已经 checkpoint 的向量批次复用；外部 API 已接受但尚未落库的请求仍可能重复计费。`worker status` 同时显示 `temp_files_pending`；确认凭据与网络后重跑 `worker retry-cleanup` 或让 Worker 周期补偿。

## 降级和回滚

- **快速关闭监控（不影响业务）**：在 `/srv/growagent/.env` 将 `OBSERVABILITY_ENABLED` 改为 `false`（root 0600 安全编辑器），执行 `bash deploy/ops.sh compose config -q` 后重建 API 与 Worker（`bash deploy/ops.sh compose up -d --force-recreate api`；启用 RAG 时同时重建 worker），无需回滚镜像、删除数据或改动 `DASHSCOPE_API_KEY`、Zilliz 等业务凭据。关闭后的请求不再创建 Trace；此前已入队但未发送的批次可能有限丢失，属预期。监控开启与关闭均不得阻塞 API/Worker 停止，停止宽限 API 120s、Worker 20s。
- **监控首次/灰度开启**：先以 OFF 完成部署和业务冒烟，再按 `deploy/env.example` 注入 Langfuse 凭据（US 区 `LANGFUSE_BASE_URL=https://us.cloud.langfuse.com`，`LANGFUSE_TRACING_ENVIRONMENT=production`），重建 API/Worker，触发一条合成对话与一条 TXT 入库并回读 Trace；确认无敏感内容、Worker 健康检查保持 healthy、内存无持续增长后再逐步放开。若上报异常或延迟升高，按上一条快速关闭监控。
- **快速降级（保留版本与数据）**：在当前版本执行 `bash deploy/ops.sh compose --profile rag stop worker`，把 env 中 `POR_ENABLE_RAG` 改为 `false`，执行 `bash deploy/ops.sh compose up -d --no-deps --force-recreate api`。确认 `personal=false`、`web` 保持原值、原件和普通对话正常。重启不会刷新 env；重新启用前先检查积压任务与 Worker 健康状态。
- **应用版本回滚（不改凭据）**：回滚应用只回退代码镜像与前端，不恢复旧环境文件。先停新 Worker，保留当前 `/srv/growagent/.env`（含当前有效的 `DASHSCOPE_API_KEY`、`POR_RAG_MILVUS_*`、`POR_RAG_WORKSPACE_ID` 及现有口令），进入 `previous` 指向的旧目录，核验 `SHA256SUMS` 后运行旧版 `bash deploy/ops.sh install`。新增表和列保留，禁止删除 PG 卷、旧集合或 workspace。旧代码可能不认识新增环境字段，Compose 会忽略未使用字段；若确实需要调整非密钥字段，只做单项合并，禁止整份覆盖 `.env`。核对 `current`、前端、Nginx、对话及原件。旧版关闭 RAG 时不会清理云向量，回滚期的删除需另行核对。备份中的 `server.env` 仅用于审计比对，不得拷回生产 `.env`，否则可能用已失效的旧 Key 覆盖当前有效 Key。
- **凭据轮换/凭据回滚与应用回滚分开**：`DASHSCOPE_API_KEY` 失效或轮换时，只用安全编辑器修改 `/srv/growagent/.env` 中该项（root 0600），再执行 `bash deploy/ops.sh compose config -q` 与 `bash deploy/ops.sh install` 重建 API/Worker；不要把凭据处理混入应用版本回滚，也不要从旧备份恢复 Key。失效 Key 写过的旧备份（含 `server.env`）标记作废，不用于恢复。
- **数据库与工作区恢复**：只有数据库损坏或确需时间点回退时另行授权恢复。冻结写入，先保留故障现场，再按 README.md 隔离恢复步骤将同一份 `db.dump` 与 `workspace.tgz` 恢复到新卷和新目录，核对哈希、行数、原件与属主，确认后切换。恢复旧快照可能复活已删除的数据或任务，首次启动保持 RAG 关闭，先做数据对账，禁止自动恢复外发。凭据始终沿用当前有效的服务器 `/srv/growagent/.env`，不随旧快照回退。

## 开发复核

`uv sync --locked --group cloud` 使用轻量依赖组（含 PDFium、defusedxml、markdown-it、docling-core、PyMilvus、pypdfium2，不装 Torch/Transformers/Docling 全量）。隔离本机 PostgreSQL 的 POR_TEST_DATABASE_URL 指向有建库权限的测试账户。运行 `uv run --locked --group cloud pytest -q`，`uv run --locked --group cloud ruff check src scripts tests experiments`。云验收需另配北京 Key、Zilliz URI/Token 及需要时 `POR_RAG_WORKSPACE_ID`（真实 ParseX Files API），仓库根目录执行 `uv run --locked --group cloud python -m scripts.evaluate_cloud_rag --allow-synthetic-cloud`。仅用仓库冻结合成集，会有少量真实费用，创建并清理随机 ga_v4_eval_ 集合和本机临时测试库。结果在 .tmp/cloud-rag/ga_v4_eval_*/summary.json。脚本不读取生产数据库，运行前检查目标 endpoint 和测试权限。只使用本机 Standalone 时显式设 POR_RAG_MILVUS_URI=http://127.0.0.1:19530 且清空 token，结果不得标注为 Zilliz 验收。
