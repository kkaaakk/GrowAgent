# GrowAgent 单机云端 RAG 更新手册

仅用于已有部署，Linux amd64、单机 Compose、宿主机 Nginx。实际版本在归档 VERSION，文件校验在 SHA256SUMS。部署前另核验交付方给的外层 tar SHA256。首次安装见 README.md。禁止在公网主机拉包构建、开新端口、修改现有 HTTPS / Basic Auth / 可信身份、自动开通产品或批量外发历史资料。

## 已知边界

- 默认关闭。启用后，**新上传**文件将按配置发送检索文本到北京百炼及 Zilliz。新用户和共享 Basic Auth 站点的 owner 映射仍沿用旧逻辑。共享一个密码的人共用同一个知识库。开启前须告知使用者。每次聊天可单独关闭个人检索；不影响 Tavily。上传与当前回合是否检索是两个开关。
- [文本向量同步 API](https://help.aliyun.com/zh/model-studio/text-embedding-synchronous-api) 使用北京的 DASHSCOPE_API_KEY，模型 text-embedding-v4，1024 维，文档和查询使用不同 text_type。应用按 UTF-8 字节保守分块，实际费用看 usage.total_tokens。不要把 PG token_count 的上界当作实际用量。
- [Zilliz 中国站](https://cloud.zilliz.com.cn/) 的已授权集群连接页复制公网 HTTPS Endpoint，API Keys 配置独立最小权限凭据。首建需要创建集合、索引和加载权限，运行需读写删、元数据和加载权限。仅使用新 ga_v4_ 前缀集合。PyMilvus 3.0.5，强一致，chinese，AUTOINDEX，Dense COSINE、原生 BM25、RRF。没有静默向量降级。Free 连续 7 天无操作可能挂起，按[官方手册](https://docs.zilliz.com.cn/docs/free-and-serverless-clusters)恢复。故障不能当作无命中。
- [ParseX 鉴权](https://help.aliyun.com/zh/model-studio/parse/authentication)使用北京空间 ID 及同空间有权限的百炼 Key。[提交](https://help.aliyun.com/zh/model-studio/parse/parse-submit) 要求服务可访问的 file_url，未提供本地流参数。[结果](https://help.aliyun.com/zh/model-studio/parse/parse-result)按 biz_id 轮询并分片读取 layouts。临时多模态 oss:// 与模型绑定，未证实适用于 ParseX。纯文字 PPTX 使用本地 OOXML，按幻灯片关系表还原页序和标题。没有安全来源时图片、扫描、含图形表格的复杂幻灯片等明确失败并保留原件。不要把 workspace 设为静态目录，不读取用户填写的 source_url 作为解析入口。
- 私有 OSS 对接默认关闭。**只在单独获批且已有私有存储时**，由受信任的签名流程提供同一份文件的短时 HTTPS OSS GET 签名链接，以原件小写 SHA256 加 .url 命名，写到宿主 workspace 下独立的 .parsex-links/，目录 0700、文件 0600、属主 10001，绝不放在 users 或站点内。设置 POR_RAG_SIGNED_URL_DIR=/workspace/.parsex-links 和 POR_RAG_WORKSPACE_ID。链接是临时访问凭证，限定单对象、仅 GET、仅覆盖任务时间，事后清理，备份按密钥管理。该适配器不上传 OSS、不签发 URL。真实账号须用合成件核对 layout 正文/表格字段、页码基数、坐标单位与有效期，未通过不启用复杂件。无法验证的页号、源偏移保持空，字符区间针对存储的解析正文。ParseX [图文在线价格](https://help.aliyun.com/zh/model-studio/parse/pricing) ¥0.02/计费页，首次 3000 页赠额一次性，用完自动按量，OSS 和流量另算。

## 本版验收边界

- 已用杭州 Free 的独立临时集合验证 PyMilvus、chinese、BM25 Function、双 AUTOINDEX、RRF、用户与附件过滤、插入、删除、超时及重新连接。不得把测试集合名当作生产集合。新建 ga_v4_ 前缀集合，模型、解析版本或分块配置变更时另选名称。
- 北京空间的 ParseX 提交曾返回未开通。已有百炼 Key 和 Workspace ID 不代表已开通。首次启用前到[百炼控制台](https://bailian.console.aliyun.com/)选择对应北京空间，按[快速开始](https://help.aliyun.com/zh/model-studio/parse/quickstart)核实入口、RAM 权限、赠额及计费；由账号负责人自行决定开通。控制台本地体验上传和 REST API 的 file_url 是不同入口。
- [百炼临时上传](https://help.aliyun.com/zh/model-studio/get-temporary-file-url)能接收私有合成 PNG，但官方将其限定于匹配的模型，且提示不要用于生产。解析端未实证可拉取该 URL。不要据此自动创建 OSS。若需私有 OSS，先由负责人核准费用，再选择中国内地地域、私有读写、阻止公共访问、最小权限、短生命周期；仅为测试对象生成[限时签名下载链接](https://help.aliyun.com/zh/oss/user-guide/how-to-obtain-the-url-of-a-single-object-or-the-urls-of-multiple-objects/)，按上文单文件映射验证。当前没有自动上传/自动签名功能。
- 本版可先对已获同意的纯文本、Markdown、普通文本 PDF、简易 DOCX 与纯文字 PPTX 开放。要求图片和扫描件可检索时须另行通过 ParseX 真机验收，禁止将其标成已支持。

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
cp -p "$base/.env" "$backup/server.env"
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
sha256sum -c SHA256SUMS
docker load -i images.tar
```

3. 只合并 deploy/env.example 新字段到 /srv/growagent/.env，用本地安全编辑器，root 0600，单项单行，勿 export 同名变量。不要用模板覆盖生产 env。测试前在服务器确认 DNS、443、集群白名单，禁止用 curl -k，禁止把密钥写进命令行。

|字段|用途|
|---|---|
|POR_ENABLE_RAG|使用小写 true 或 false，ops.sh 自动选择 rag profile|
|DASHSCOPE_API_KEY|沿用已有北京百炼 Key，授权 text-embedding-v4|
|POR_RAG_MILVUS_URI、POR_RAG_MILVUS_TOKEN|集群 HTTPS Endpoint 和 API Key，不能使用旧 BGE 库|
|POR_RAG_COLLECTION、POR_RAG_ANALYZER、POR_RAG_INDEX_TYPE|ga_v4_personal_v1、chinese、AUTOINDEX。版本配置改变先建新集合，保留旧集合|
|POR_RAG_WORKSPACE_ID、POR_RAG_SIGNED_URL_DIR|仅授权 ParseX 时配置，缺少时保持空|
|POR_KNOWLEDGE_MAX_BYTES、POR_RAG_MAX_PAGES、POR_RAG_MAX_CHARS、POR_RAG_MAX_CHUNKS|默认 5242880、20、100000、300。DOCX 不保证可分页，另限制 ZIP 解压后 25 MiB、正文 XML 4 MiB 和图片 12 MP|
|POR_RAG_TIMEOUT、POR_RAG_TASK_TIMEOUT、POR_RAG_RETRIES|单次 RPC 15 秒、每文档进程 180 秒、最多额外尝试 2 次。HTTP 超时不等于任务总超时|
|POR_RAG_CHUNK_MAX_TOKENS、POR_RAG_EMBEDDING_BATCH_SIZE|默认目标 480，轻量分块换算 1440 字节预算，最终 8000 字节保护。默认每批 8 条，上限 10|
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

install 校验包、保留已存在的站点文件、载入镜像、检查数据库。在 true 时先停止旧 Worker，执行一次性容器的 worker init，幂等创建/升级 por_app.knowledge_documents.indexed_version、por_app.rag_jobs，验证集合版本、索引和加载，再启动新服务。失败先停止发布、恢复旧 env 与服务，勿绕过校验。默认 API_PORT=8000，脚本与已有 Nginx 上游一致时使用。确认原 HTTPS 域名、证书、Basic Auth、令牌注入、SSE 禁缓冲与联网开关未变。无需 Azure、Redis、额外宿主端口或服务器端构建。

4. 站点内先上传合成 Markdown，写入唯一编号及两个章节。观察 pending → processing → ready。重复上传返回相同 ID。分别验证无附件全库搜索、指定附件问答、关闭个人检索后普通 SSE、联网搜索、引用原文/章节/字符区间和 PDF 第二页。核对工具事件与引用 ID。删除后立即无法回查，等待清理完成再在云控制台按 owner 和 document_id 确认记录为零。只有不同可信身份才能验证多用户隔离，勿把共享站点密码当作多用户认证。若 ParseX 获批，再用合成表格与扫描图片验证，缺权限须显示 failed 并可重试。

5. 旧资料绝不自动扫描入库。按 owner 仅列出候选，先取得外发授权，再按单个 ID 执行。不要省去 --document，除非获得该 owner 全部资料的明确授权。已索引当前版本或已排队的任务会跳过。failed 在资料页手动重试。切模型/索引时换新集合并重新授权，不能混写。旧版本清理任务须在原版本配置下处理完再切换。

```bash
worker() { bash deploy/ops.sh compose exec -T worker python -m por.rag.worker "$@"; }
worker backfill --owner "$owner"
# 仅在明确授权后
worker backfill --owner "$owner" --document "$document_id" --approve-external
worker status
# 仅在修复远端故障后重试已耗尽的删除任务
worker retry-cleanup
docker stats --no-stream
free -m
for service in api worker db; do
  bash deploy/ops.sh compose exec -T "$service" cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.events
done
```

API 512 MiB、PG 256 MiB、Worker 320 MiB/0.8 CPU，内存与 swap 合计上限相同。以实际 MemAvailable 和容器事件为准，禁止并行补索引。若低于 300 MiB、出现 OOM、普通对话明显变慢或反复 429，先停 worker，检查状态和版本。进程退出可恢复任务，已经 checkpoint 的向量批次复用，外部 API 已接受但尚未落库的请求仍可能重复计费。

## 降级和回滚

- 在当前版本执行 `bash deploy/ops.sh compose --profile rag stop worker`，把 env 中 POR_ENABLE_RAG 改为 false，执行 `bash deploy/ops.sh compose up -d --no-deps --force-recreate api`。确认 personal=false、web 保持原值、原件和普通对话正常。重启不会刷新 env。重新启用前先检查积压任务。
- 应用回滚时先停新 Worker，恢复备份中的 server.env 到 /srv/growagent/.env 并保持 0600，进入 previous 指向的旧目录，核验 SHA256SUMS 后运行旧版 bash deploy/ops.sh install。新增表和列保留，禁止删除 PG 卷、旧集合或 workspace。核对 current、前端、Nginx、对话及原件。旧版关闭 RAG 时不会清理云向量，回滚期的删除需另行核对。
- 只有数据库损坏或确需时间点回退时另行授权恢复。冻结写入，先保留故障现场，再按 README.md 隔离恢复步骤将同一份 db.dump 与 workspace.tgz 恢复到新卷和新目录，核对哈希、行数、原件与属主，确认后切换。恢复旧快照可能复活已删除的数据或任务，首次启动保持 RAG 关闭，先做数据对账，禁止自动恢复外发。

## 开发复核

`uv sync --locked --group cloud` 使用轻量依赖组。隔离本机 PostgreSQL 的 POR_TEST_DATABASE_URL 指向有建库权限的测试账户。运行 `uv run --locked --group cloud pytest -q`。云验收需另配北京 Key、Zilliz URI/Token，仓库根目录执行 `uv run --locked --group cloud python -m scripts.evaluate_cloud_rag --allow-synthetic-cloud`。仅用仓库冻结合成集，会有少量真实费用，创建并清理随机 ga_v4_eval_ 集合和本机临时测试库。结果在 .tmp/cloud-rag/ga_v4_eval_*/summary.json。脚本不读取生产数据库，运行前检查目标 endpoint 和测试权限。只使用本机 Standalone 时显式设 POR_RAG_MILVUS_URI=http://127.0.0.1:19530 且清空 token，结果不得标注为 Zilliz 验收。
