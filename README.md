# RAG 知识库服务

当前版本支持 DOCX、PDF、XLSX、PPTX 上传、异步解析、目录提取、统一 JSON、Markdown 导出、分块向量化、BM25 全文索引、双路混合检索和模型重排。段落、表格和内嵌图片共用同一元素协议，检索结果携带来源元素、目录路径、原文件链接和预览锚点。

服务采用 FastAPI、SQLite 和本地文件存储。默认使用可离线运行的文本特征向量，配置 OpenAI 兼容 Embedding 服务后可以使用语义向量。可选的回答生成通过兼容的 Chat Completions 服务调用。

## 启动

当前工作区已经创建 `.venv` 并安装依赖。Windows 上使用计划任务持续运行服务，登录时启动，异常退出后每分钟重试，最多重试 3 次。首次安装可执行下面的命令。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_service_task.ps1
```

任务使用项目虚拟环境中的 `pythonw.exe`，日志保存在 `data/logs/scheduled-service-*.log`。任务名称保存在 `data/logs/service-task.txt`，可以在 Windows 任务计划程序中查看状态和停止任务。

日常启动可以使用下面的脚本。脚本会检查服务是否已运行，并优先启动已注册的计划任务。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_service.ps1
```

需要在当前终端查看实时日志时，使用前台启动命令。

```powershell
.\.venv\Scripts\python.exe -m rag_service
```

启动后注册或登录账号，即可上传文档、查看处理状态、检索内容并打开原文。[知识库工作台](http://127.0.0.1:8000/docs) · [接口参考](http://127.0.0.1:8000/api-docs) · [健康检查](http://127.0.0.1:8000/health)

## Docker Compose 启动

启动 Docker 的 Linux 引擎后，在项目目录执行以下命令。

```powershell
docker compose up -d --build
docker compose ps
```

容器版默认监听本机 `18000` 端口，使用独立的命名卷保存 SQLite、原文和解析资产。镜像内置 LibreOffice 与中文字体。启动后可以注册账号，通过工作台上传文件并验证检索和原文预览。[容器工作台](http://localhost:18000/docs) · [健康检查](http://localhost:18000/health)

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| `RAG_DOCKER_PORT` | `18000` | 宿主机访问端口 |
| `RAG_IMPORT_DIR` | `./data/imports` | 只读挂载到 `/imports` 的宿主机资料目录 |
| `RAG_PYTHON_IMAGE` | `python:3.11-slim-bookworm` | 构建使用的 Python 基础镜像，可指定已拉取的兼容镜像 |
| `RAG_DOCKER_ENV_FILE` | `.env.docker` | 容器专用的可选环境变量文件 |

容器默认使用本地文本向量。需要接入云模型时，将对应的模型配置写入 `.env.docker`，再执行 `docker compose up -d` 应用配置。用 `docker compose logs rag` 查看运行日志，用 `docker compose stop` 停止服务并保留命名卷。

## 页面功能与使用

工作台提供五个入口。

| 页面 | 功能 | 使用方式 |
| --- | --- | --- |
| 文档入库与管理 | 上传、进度、文档名搜索、解析结果和删除 | 选择顶部知识库上传文件，在文档库按名称片段查找文档 |
| 知识检索 | 自然语言查询、类型过滤和来源预览 | 文档变为可检索后输入问题，打开结果的原文链接 |
| 知识库管理 | 列表、统计、创建、编辑和删除 | 创建知识库后从顶部下拉列表切换，按项目组织文档 |
| 使用指南 | 操作步骤、支持格式、定位方式和模型状态 | 查看首次使用说明及当前能力范围 |
| 接口参考 | 中文参数说明与 Swagger 在线调试 | 展开接口，点击 Try it out 后填写参数并执行 |

所有登录账号都能查看和检索全部知识库、向任意库上传文档，以及创建新的共享知识库。首次使用可选择默认知识库（标识 `default`）。顶部下拉列表展示服务器中实际存在的知识库及文档数量，选择后自动切换上传与检索范围。升级会为现有库和文档保留原标识和来源引用。新上传与检索必须使用已有知识库，未知标识返回 HTTP 404。

所有登录账号都可以编辑或删除共享知识库，也可以更新或删除库内文档。权限覆盖升级前入库的资料。删除知识库需要输入库名确认，删除范围包括库中所有共享文档及其历史版本、解析资产和向量。默认知识库及有未完成任务的知识库受到保护。删除当前库后自动切换到默认库。文件被其他程序占用时，`cleanup_pending=true` 表示待清理文件已记录，服务重启后会重试。

上传后页面会自动显示进度，处理完成后文档列表显示“可检索”。点击“查看解析”可切换原文预览、结构目录、JSON 和 Markdown，并下载原文件或复制文档 ID。

在知识检索页面输入问题，默认使用混合检索，返回 5 个片段。“检索详情 → 检索设置”支持混合、BM25 关键词、向量语义三种方式，以及返回数量、内容类型和每路候选数量。每个结果展示来源路径和排序分数，来源详情显示召回通道及通道内排名。点击“查看原文”定位对应区域。配置生成模型后，“结果形式”中可以选择带引用的回答。

检索命中图片时，回答下方显示“文档原图”，标注文档、章节和来源编号。点击图片在新标签页查看原图，也可下载图片或打开来源详情。图片通过带认证的资产请求加载，不依赖模型生成的网址。旧的最近检索记录也可根据已保存的来源元素展示原图；图片已删除或需要凭证时会提示并提供重新加载入口。

“最近检索”保存到服务端 SQLite。登录同一账号后可在不同浏览器查看自己的问题、回答和来源片段，也可改名或删除对话。每个知识库展示该账号最近 20 组对话，每组加载最近 20 次提问。升级前保存在浏览器的历史记录没有账号归属，账号模式从本账号的服务端记录开始展示。

更新已有文档时，在查看器中复制文档 ID，再展开上传区的“更新已有文档”并填入该 ID。任务处理失败时可以查看错误原因，文档列表会同时标识仍可检索的已发布版本。

文档列表每行提供“删除”。确认后会清理该文档的全部历史版本、解析批次、原文件、图片、JSON、Markdown、预览和向量，并刷新知识库统计；其他文档及知识库保留。有排队或处理中的任务时禁止删除，即使最新一次更新已经失败，也会检查此前尚未完成的任务。当前页面中引用该文档的检索结果会标记为需要重新检索。被其他程序占用的文件通过持久化清理任务在服务重启后重试。

默认启用账号登录。用户名可用中文、字母、数字、点、下划线和连字符，密码至少 8 个字符。注册成功后自动登录，右上角账号菜单可退出当前会话。会话有效期为 7 天。自动化客户端可使用服务密钥 `RAG_API_KEY`。模型 API Key 由服务器单独配置。

页面使用本地静态文件和随包提供的 Swagger UI 资源，交互式文档无需从浏览器加载外部 CDN。

新环境需要 Python 3.11 或更高版本。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m rag_service
```

Linux 服务器可以使用下面的命令。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/python -m rag_service
```

服务默认监听 `127.0.0.1:8000`。需要修改监听地址、数据目录或模型时，将 `.env.example` 复制为 `.env` 并修改对应项。远程部署账号模式时请通过 HTTPS 提供服务。自动化客户端可使用部署者配置的 `X-API-Key` 请求头，Swagger 页面可以通过 Authorize 设置。需要运行旧的单用户工作台时可设置 `RAG_REQUIRE_LOGIN=false`，此模式使用浏览器本地检索历史和可选的服务密钥。

## 跑通完整流程

保持服务运行，在另一个终端传入已注册的用户名。脚本会提示输入密码，也可使用已配置在 `.env` 的 `RAG_API_KEY` 执行。

```powershell
.\.venv\Scripts\python.exe scripts\smoke_test.py --username 你的用户名
```

脚本会生成 Word 样例，调用真实 HTTP 接口，等待索引完成，检查 JSON、检索结果、原文件和预览锚点。成功后输出 `PASS`、文档 ID、任务 ID 和可打开的预览地址。

验证全部四类格式时，安装测试样例生成依赖并运行下面的命令。

```powershell
.\.venv\Scripts\python.exe -m pip install -e .[test]
.\.venv\Scripts\python.exe scripts\smoke_test.py --all-formats --username 你的用户名
```

生成可手动上传的 PDF、扫描页、Excel 和 PPT 样例可运行 `python scripts/create_samples.py`，默认输出到 `data/samples/`。

也可以单独生成样例后在 Swagger 中上传。

```powershell
.\.venv\Scripts\python.exe scripts\create_sample.py
```

样例默认写入 `data/sample.docx`。

## 主要接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/v1/auth/register`、`/v1/auth/login` | 提交用户名和密码，获得账号会话 Cookie |
| GET / POST | `/v1/auth/me`、`/v1/auth/logout` | 查看当前账号、退出当前会话 |
| GET / POST | `/v1/conversations` | 读取当前账号最近对话、创建对话 |
| GET / PATCH / DELETE | `/v1/conversations/{id}` | 查看、改名和删除自己的对话 |
| POST | `/v1/conversations/{id}/turns/{turn_id}` | 执行检索并把提问与结果保存到该对话 |
| POST | `/v1/documents` | 上传 DOCX、PDF、XLSX、PPTX，返回文档 ID、任务 ID 和状态地址 |
| GET | `/v1/documents` | 按知识库查看文档、当前任务、统计和分页，`q` 按文档名筛选 |
| GET | `/v1/documents/{document_id}` | 查询最新任务，可通过 `task_id` 或 `version` 指定任务与版本 |
| DELETE | `/v1/documents/{document_id}` | 删除文档全部版本，必须填写 `knowledge_base_id` 和 `confirm=document_id` 查询参数 |
| GET | `/v1/documents/{document_id}/directory` | 读取解析目录，可传 `task_id` |
| GET | `/v1/documents/{document_id}/elements` | 读取标准元素数组，可传 `task_id` |
| POST | `/v1/search` | 按知识库检索，支持文档和元素类型过滤 |
| GET | `/v1/assets/{asset_id}` | 读取原文件、图片、JSON、Markdown 或预览 |
| GET | `/health` | 查看服务与 Worker 状态 |

文档和检索是两个核心业务入口。状态、标准输出和资产读取提供配套能力，完整协议可以通过 `/openapi.json` 获取。

知识库接口接受账号会话或服务密钥。使用 `GET /v1/knowledge-bases` 获取统计，使用 `POST /v1/knowledge-bases` 提交 `name` 及可选的 `description`、`id` 创建库。单个库可通过 `GET /v1/knowledge-bases/{id}` 查看，使用 `PATCH` 编辑名称与说明，使用 `DELETE` 并传入 `confirm={id}` 确认删除。对话接口使用本人账号会话校验归属。

上传采用 `multipart/form-data`。`file` 为必填项，`knowledge_base_id` 默认为 `default`，传入其他标识前需创建对应知识库。更新已有文档时额外传入 `document_id`，文件内容变化后建立新版本。相同知识库、文件内容和处理配置的重复上传复用已有任务，失败任务再次提交后重新执行。

`curl.exe` 客户端可使用配置在当前终端的服务密钥。

```powershell
curl.exe -X POST http://127.0.0.1:8000/v1/documents -H "X-API-Key: $env:RAG_API_KEY" -F "file=@data/sample.docx" -F "knowledge_base_id=default"
```

上传返回 HTTP 202。调用响应中的 `status_url`，等待 `status` 变为 `indexed`。`failed` 会返回失败阶段和原因，`is_active` 表示该批次是否供新查询使用。

检索请求示例如下。

```json
{
  "knowledge_base_id": "default",
  "query": "不锈钢板厚 2 毫米应该用多大功率",
  "top_k": 5,
  "retrieval_method": "hybrid",
  "candidate_k": 50,
  "rerank": true,
  "filters": {
    "document_ids": [],
    "types": ["paragraph", "table"]
  },
  "mode": "search"
}
```

每条结果包含 `chunk_id`、相关度分数、检索文本、元素数据、`source_spans`、`section_path`、`locations`、`source_uri` 和 `preview_uri`。将相对 URI 拼接到服务地址后即可访问。预览地址中的锚点对应原始元素，打开后高亮该内容。

响应根字段 `images` 返回当前命中、可展示且去重后的文档原图，包括 `asset_id`、`element_id`、`chunk_id`、`citation_number`、`image_uri`、图片文件名、来源文档与章节。链接由服务从已注册资产生成，校验所属解析批次，支持 PNG、JPEG、WebP 和 GIF；它们在生成失败时仍随检索结果返回。客户端读取图片时携带服务认证头，再生成临时 Blob URL 用于展示；这些临时 URL 不写入历史记录，切换对话时释放。

## BM25 与混合检索

检索方式与结果形式分别由 `retrieval_method` 和 `mode` 控制，可独立组合。

| `retrieval_method` | 召回与排序 | 适合场景 |
| --- | --- | --- |
| `hybrid`（默认） | 向量与 BM25 各取候选，按分块 ID 去重，使用 RRF 融合 | 同时包含模糊描述与具体型号、参数的问题 |
| `bm25` | SQLite FTS5 全文倒排索引，BM25 评分 | 中文关键词、设备型号、编号、数值与单位 |
| `vector` | 使用入库时相同的嵌入模型计算查询向量，以余弦相似度排序 | 同义表达、语义模糊描述 |

BM25 使用 Jieba 搜索分词、停用词过滤、全半角和大小写规范化，保留型号与小数，并为 `LASER-900` / `LASER900`、`2.5 kW` / `2.5kW` 建立匹配别名。查询词采用 OR 召回，最多保留 64 个去重词元；这是关键词相关性检索，不提供布尔查询语法或严格数值范围过滤。用户输入先编码为安全词元，不会作为 FTS 操作符执行。图像通过已入库的 OCR、图注和 VLM 描述参与匹配。

`candidate_k` 默认 50、最大 200，表示每路保留多少个候选，实际至少为 `top_k`；`top_k` 默认 5、最大 50，控制最终返回数量。每路都在知识库、文档和类型过滤后选取候选。两路读取同一批已发布版本，再执行模型调用和融合。

混合召回分数为 `Σ 1 / (60 + 通道内排名)`，不直接相加 BM25 和余弦原始分。响应根字段 `retrieval` 记录两路候选数量、实际候选上限、是否调用嵌入模型和 RRF 参数。每个命中提供 `retrieval_sources`、`retrieval_ranks`、`vector_score` 和 `bm25_score`。单路 BM25 分数将 SQLite 的负评分转为正数，越大越靠前；向量模式保留正余弦相似度。未重排时 `score` 为召回分，`score_method` 标记对应方法；重排成功时改为模型重排分。不同评分方法不宜直接比较，也不表示答案置信度。

`retrieval_method=bm25` 且 `mode=search` 不调用嵌入或生成模型，现有向量配置变化后仍能检索；开启重排时仍会调用重排模型。设置 `rerank=false` 可关闭该调用。`mode=answer` 另外调用已配置的生成模型。混合和向量模式校验入库与查询的嵌入配置，配置不同返回 409。

嵌入与回答生成请求遇到连接失败、超时、HTTP 429 或可重试的服务端错误时，最多尝试 3 次，重试等待计入同一阶段的时间预算。查询嵌入预算为 20 秒，回答生成预算为 55 秒；认证、余额、模型名称及输入格式等错误直接反馈原因。日志记录失败阶段、模型、尝试次数、状态码和上游请求 ID，不记录密钥、请求正文或图像。

混合检索的嵌入请求失败且已有 BM25 命中时，自动使用 BM25 返回原文并给出提示。`retrieval.requested_method` 记录请求方式，`retrieval.method` / `retrieval_method` 记录实际方式，`retrieval.degraded=true`、`retrieval.error` 和 `warnings` 解释原因；评分方法相应切换为 BM25。仅向量模式失败或没有关键词命中时返回 HTTP 502，`detail` 包含 `stage`、`code`、`message`、`retryable` 和上游状态码。

检索成功但回答生成失败时，接口仍返回 HTTP 200 和已检索的 `results`，`generation.status=failed`、`generation.error` 说明失败原因，不返回未经引用校验的回答。成功时 `generation.status=completed`，无来源时为 `no_sources`。页面显示提示、来源片段及“重试回答”；失败请求也可直接重试，沿用原问题和设置，保留当前输入草稿。调用方应检查 `generation.status`，不能只根据 HTTP 200 判断生成成功。

首次启动新版服务时，自动从当前活动分块的 `search_text` 回填全文索引，不重新解析、OCR 或向量化。分词版本变化或索引映射缺失时会重建。新版本发布时在同一事务内替换全文索引；更新失败保留旧版本，删除文档或知识库同步移除全文记录。历史解析资产继续按既有版本策略保留。

## 模型重排 Rerank

当前启用硅基流动 `Qwen/Qwen3-Reranker-4B`。默认流程为：每路召回至多 50 个候选 → RRF 融合去重 → 前 30 个候选调用重排模型 → 取最终 Top 5 → 按需生成回答。`candidate_k` 控制各召回通道的候选量，`RAG_RERANK_CANDIDATE_K` 控制融合后参与重排的数量，实际至少为 `top_k`；请求 `rerank=false` 可跳过重排。向量单路或 BM25 单路也可使用同一重排环节。

重排使用分块的 `search_text`，包括章节、正文、表格文字、图片 OCR 和描述，当前不发送图片像素。通过 `/v1/rerank` 提交 `query` 与 `documents`，按响应 `index` 找回原分块，严格校验索引、数量与有限数值分数。评分失败、超时或响应异常时保留原召回排序，并返回可见提示。

响应根字段 `rerank` 记录 `requested`、`enabled`、`applied`、`status`、`model`、`input_candidates`、`candidate_limit`、`elapsed_ms` 及错误信息。重排成功时，每条命中的 `score_method=rerank`、`score=rerank_score`；`retrieval_score`、`retrieval_score_method`、`retrieval_rank` 保留重排前信息，`rerank_rank` 记录重排位次。来源引用和文档原图编号根据最终结果顺序生成。

页面右侧“检索设置”提供“模型重排”开关，“模型状态”显示当前模型，来源详情展示重排分和前后位次。新查询默认启用；旧的历史记录保持原结果，不自动调用模型重排。配置方式及候选模型说明见 [模型配置指南](模型配置指南.md)。修改重排配置不需要重新上传或向量化现有文档。

启用 API Key 后，资产和预览请求同样需要认证请求头。调用方可以通过带认证的 HTTP 客户端读取资产，或通过自身经过认证的页面代理展示。

## 数据结构与来源定位

元素采用按 `type` 区分 payload 的 Pydantic 类型联合，OpenAPI 中包含对应的 Schema。

| 类型 | payload 内容 |
| --- | --- |
| paragraph | Markdown 与正文、标题或列表角色 |
| table | HTML、单元格行列与合并关系、带来源单元格的 KV |
| image | 提取图片的资产 URI、替代文字、OCR 与 VLM 描述字段 |

每个元素保存文档版本、解析批次、目录节点、阅读顺序和来源位置。表格 KV 保留文字值，重复参数使用数组表达。检索表格按行分块，附带第一行上下文，来源引用保留参与分块的单元格 ID。

各格式的来源定位如下。

| 格式 | 定位方式 | 当前解析范围 |
| --- | --- | --- |
| DOCX | 正文块序号与 XML 路径，`kind=docx_block` | 正文、标题、表格、DrawingML 内嵌图片 |
| PDF | `kind=page`、页码与归一化 BBox | 按栏合并正文段落、线框表格、列对齐的数值表、图片区域及扫描页渲染 |
| XLSX | `kind=sheet_region`、工作表与单元格范围 | 单元格值、公式、合并关系、数值格式和内嵌图片 |
| PPTX | `kind=slide`、幻灯片、形状 ID 与归一化 BBox | 文本框、表格、图片及常规分组中的内容 |

PDF 状态响应中的 `canvases` 返回页面画布元数据与渲染图链接，预览中可展开原文区域查看坐标框。PPT 文字 BBox 对应所属文本框。DOCX 元素采用正文结构位置，XLSX 元素采用工作表与单元格范围，两者的元素 BBox 为 `null`。

配置 LibreOffice 后，DOCX 和 PPTX 的「原文预览」会在首次打开时按保存的原文件版本生成逐页图片。图片缓存到该解析批次的资产目录，可切换到「提取内容」。PPT 保留可用的 BBox 高亮。Word 根据渲染期间临时添加的书签定位到段落、表格或图片所在正文块的起始位置。缺少页面定位的元素可以按正文结构查看。已入库的文档打开预览即可生成图片。服务会查找数据目录 `runtime/libreoffice/program` 和系统 `PATH` 中的 `soffice`（Windows 使用 `soffice.com`）。也可用 `RAG_SOFFICE_PATH` 指定可执行文件。渲染暂不可用时显示提取内容。

PDF 解析器升级后，新上传的 PDF 使用新的阅读顺序和表格规则。重新处理已有 PDF 时，在同一知识库的“更新已有文档”中填写原文档 ID 并上传原文件。文件内容相同会沿用文档版本，建立新的解析批次，成功发布后查询切换到新结果。复杂跨页表格按页保留来源，明确标记且表头、位置匹配的续表会在元素 JSON 中关联前后页。

## 模型配置

当前嵌入模型使用硅基流动的 `Qwen/Qwen3-Embedding-4B`，输出 2560 维向量，配置保存在 `.env`。`.env.siliconflow.example` 提供相同模型的无密钥模板。模型选择、调用地址与百炼备选配置见 [模型配置指南](模型配置指南.md)，`.env.cloud.example` 保留百炼的配置示例。

默认 `RAG_EMBEDDING_PROVIDER=local` 使用中文单字、双字及英文数字词元的哈希特征向量。它提供可重复的离线检索基线，匹配主要依赖字词重合。同义词和跨语言检索质量需要通过语义 Embedding 模型提高。

使用实际语义模型时配置下面的变量。

```dotenv
RAG_EMBEDDING_PROVIDER=openai-compatible
RAG_EMBEDDING_BASE_URL=https://your-model-server.example/v1
RAG_EMBEDDING_MODEL=your-embedding-model
RAG_EMBEDDING_API_KEY=your-key
RAG_EMBEDDING_BATCH_SIZE=10
RAG_EMBEDDING_OUTPUT_DIMENSIONS=0
```

服务调用 `/embeddings`，入库和查询使用同一模型。更换 provider、服务地址、模型或本地向量维度后，按当前配置重新上传原文件以生成新解析批次。原文件内容相同的批次沿用原文件版本。查询遇到配置不同的活动索引时返回 HTTP 409。

可选回答生成需要配置下面的变量，并在检索请求中使用 `mode=answer`。

```dotenv
RAG_CHAT_BASE_URL=https://your-model-server.example/v1
RAG_CHAT_MODEL=your-chat-model
RAG_CHAT_API_KEY=your-key
```

生成请求携带检索片段、相关表格单元格和来源编号。命中图片时，支持的 PNG、JPEG、WebP 或 GIF 以图像输入传递，当前最多附带 3 张且每张不超过 5 MB，所选模型需要具备视觉能力。输出包含回答和可解析的来源引用，引用的事实支持程度需要结合业务样本评估。

生成提示明确要求按资料编号引用原图，由应用展示图片。模型生成的 Markdown 图片链接会替换为原图区域提示，前端不会把模型编造的外部地址作为图片请求。图片属于哪个缺陷类别仍需依据来源章节和业务内容核对，显示原图不代表模型的描述已经通过业务验证。

入库时的图片 OCR 与 VLM 描述通过独立视觉配置启用。

```dotenv
RAG_VISION_BASE_URL=https://your-model-server.example/v1
RAG_VISION_MODEL=your-vision-model
RAG_VISION_API_KEY=your-key
RAG_VISION_MAX_IMAGES=20
```

服务读取图像后请求结构化的 OCR 文字与语义描述，保存到 `ocr_text` 和 `vlm_caption`，再参与分块和向量化。扫描 PDF 以页面图像进入同一流程，位置引用覆盖对应页面。未配置视觉模型时，这些字段为 `null`，状态中包含待增强说明。

## 持久化与任务处理

数据默认写入 `data/`。

```text
data/
  rag.sqlite3       文档 版本 解析任务 目录快照 分块 向量和全文索引
  originals/        各格式原始文件
  derived/          提取图片 JSON Markdown 和来源预览
  tmp/              上传临时文件
```

后台 Worker 从 SQLite 领取任务，任务状态随阶段持久化。服务重启后恢复处理中断的任务。解析、分块、向量及资产准备完成后，通过一个数据库事务发布索引和活动版本。新版本处理失败时，查询继续使用此前发布的版本。

当前采用一个 API 进程和一个内置 Worker 线程，使用数据目录锁防止多个进程同时恢复任务。通过 `python -m rag_service` 启动时会使用该配置。向量以 JSON 数组保存，向量召回时扫描当前知识库的活动分块；BM25 使用 SQLite FTS5 倒排索引，两者复用同一分块与来源引用。运行环境需要支持 FTS5 的 SQLite。扩大规模时可替换为独立向量索引、全文检索服务和任务队列。

## 验证与当前范围

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

测试覆盖上传、段落表格图片提取、原始资产、JSON 与 Markdown、来源预览、并发重复上传、版本发布、范围过滤、重启恢复、向量配置变化、认证及可选生成的模拟调用。

BM25 测试覆盖中文分词、型号别名、全半角、小数单位、词频与长度排序、双路 RRF、候选过滤、知识库隔离、无模型检索、图片 OCR 召回、历史索引回填、版本替换、删除同步和查询期间删除。界面逻辑检查可运行 `node data/qa/check-search-ui.cjs`。

新增测试覆盖 PDF 表格和坐标、Excel 公式与合并单元格、PPT 分组与坐标、跨格式版本更新、扫描页视觉增强及云端 Embedding 分批请求。测试样例生成使用 `test` 可选依赖。

旧版 DOC、XLS、PPT 先转换为对应的新格式后上传。Word 的页眉页脚、批注、脚注、文本框、公式、修订标记及页面排版还需要解析扩展。PDF 的无线框表格、多栏阅读顺序和复杂工程图需要使用真实样例评估。PPT 原生图表、SmartArt 和旋转分组的结构提取保留为后续增强项。整页预览显示静态幻灯片，排版受服务器字体和 LibreOffice 的格式兼容性影响。

Excel 保存读取到的缓存值与 `number_format`，缺少缓存结果的公式保留公式文本，计算与完整显示格式需要 Excel 或兼容引擎。PDF 和 PPT 默认最多处理 200 页或张，Excel 默认扫描最多 200000 个单元格，可以通过 `RAG_MAX_DOCUMENT_PAGES` 与 `RAG_MAX_SPREADSHEET_CELLS` 调整。

完整的多格式服务目标见 [实施计划](RAG知识库服务实施计划.md)。
