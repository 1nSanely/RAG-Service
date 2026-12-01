# 我的 RAG 应用工程学习图谱

实习汇报请看 [RAG 个人技术图谱](RAG个人技术图谱.md)。本文保留学习计划与练习。

**第一个目标**　同事说“这份手册里明明有这个型号，为什么搜不到？”我能复现问题，沿着代码找到原因，用测试证明判断。

## 从一次检索开始

在项目根目录打开 PowerShell。下面的测试会在临时目录创建资料库，用代码生成一份 Word 设备手册，上传、等待入库、查询并检查原文预览。使用本地测试配置，无需启动常驻服务或填写模型密钥。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_retrieval.py -k test_chinese_model_numbers_decimal_parameters_and_source_links -v
```

看到 `OK` 后，在 [测试文件](../tests/test_retrieval.py#L100) 找到同名方法。先猜每个断言在保护什么行为，再读这三处。

1. [word_bytes](../tests/test_service.py#L33) 在表格里写入了什么型号和功率？
2. [upload 和 search](../tests/test_retrieval.py#L77) 为什么上传返回 202 还要继续查状态？这里的查询默认用哪条检索路径？
3. [SearchRequest](../rag_service/models.py#L140) 如果请求省略检索方式，API 默认值和测试辅助方法的默认值一样吗？

**自查**　原文写的是 `LASER-900` 和 `2.5 kW`。202 代表任务已受理，测试等到 `indexed` 才检索。测试辅助方法指定 `bm25`，API 默认 `hybrid`。复现同事的问题前先对齐请求参数。

## 一张图看懂数据怎么走

箭头读作动作。每学会一个概念，就给它加一条能用代码或测试证明的关系。支持 Mermaid 的 Markdown 阅读器可以直接显示下图。

```mermaid
flowchart TD
    A["上传文件"] -->|FastAPI 接收| B["解析任务"]
    B -->|Worker 领取并解析| C["段落、表格、图片"]
    C -->|build_chunks 分块| D["Chunk 检索片段"]
    D -->|分词并写入| E["SQLite FTS5 全文索引"]
    D -->|Embedding 编码| F["向量 · SQLite 或 Milvus"]
    D -->|保留定位信息| G["SourceSpan 原文位置"]
    Q["用户问题"] -->|Pydantic 校验| R["SearchRequest"]
    R -->|关键词查询| K["BM25 排名"]
    R -->|向量查询| V["余弦相似度排名"]
    E -->|提供匹配片段| K
    F -->|提供近邻片段| V
    K -->|混合模式| H["RRF 按名次合并"]
    V -->|混合模式| H
    H -->|可选模型重排| T["取前 top_k 条"]
    T -->|组装结果| S["检索结果与原文预览"]
    G -->|定位证据| S
    S -->|answer 模式| L["生成、引用与核验"]
```

图中展示混合检索。单独用 `bm25` 或 `vector` 时，只有一路排名。分块是入库和检索的连接点，建议先学会追踪一个分块从哪里来、为什么命中、能否回到原文。

## 四周练习计划

按每天约 45 分钟安排。每周只看跟当前问题有关的函数，能交付右栏的成果就可以往下走。

| 阶段 | 技术与问题 | 读代码的顺序 | 自己做出的成果 |
| --- | --- | --- | --- |
| 第 1 周 · 读懂请求 | Python 函数、字典、列表、类型标注、异常、断点，HTTP、JSON、FastAPI、Pydantic、unittest | [测试请求](../tests/test_retrieval.py#L91) → [接口](../rag_service/api.py#L417) → [请求模型](../rag_service/models.py#L140) → [业务逻辑](../rag_service/service.py#L540) | 用测试客户端分别发送合法查询和 `top_k=0`，解释 200 和 422。用 Git 查看自己加的测试，确认差异里没有配置或公司资料。 |
| 第 2 周 · 追踪入库 | 后台任务、文件解析、数据结构、SQLite、SQL 的筛选与连接、事务 | [上传](../rag_service/api.py#L207) → [后台处理](../rag_service/service.py#L285) → [解析分发](../rag_service/parsers.py#L41) → [分块](../rag_service/chunking.py#L6) → [发布](../rag_service/storage.py#L783) | 画出表格某一行怎样变成可搜索片段。找到 `source_spans` 里的单元格标识，解释表头为什么随数据行保留。 |
| 第 3 周 · 判断搜得准不准 | jieba 中文分词、FTS5 全文索引、BM25、Embedding、余弦相似度、RRF、重排 | [选择候选](../rag_service/storage.py#L1107) → [关键词分词](../rag_service/retrieval.py#L20) / [本地向量](../rag_service/embeddings.py#L103) → [排名融合](../rag_service/retrieval.py#L61) → [来源组装](../rag_service/service.py#L650) | 做下面的对比实验。再自拟 10 个有明确答案的问题，提前写下正确原文，统计每种方法有几题在前三条找到了正确片段。 |
| 第 4 周 · 处理失败 | async/await、HTTPX、超时、重试、降级、日志、Docker Compose | [模型调用](../rag_service/model_gateway.py) → [异常测试](../tests/test_model_failures.py#L192) → [并发测试](../tests/test_concurrent_search.py#L294) → [部署配置](../compose.yaml) | 模拟一次向量服务超时，说明何时还能返回关键词结果。画出 API、Worker、SQLite、MinIO 和 Milvus 各负责什么。 |

**按岗位补充**　做页面联调时，追踪 [工作台发请求的位置](../rag_service/static/workbench.js#L1788)，用浏览器网络面板核对请求体。登录后的对话可能走会话接口，两条路径都进入 [execute_search](../rag_service/api.py#L395)。做问答时，读 [生成](../rag_service/service.py#L778) 和 [复核](../rag_service/service.py#L900)，检查回答中的数值是否和引用一致。做性能优化时，先读 [压测脚本](../scripts/benchmark_search.py) 和 [缓存测试](../tests/test_concurrent_search.py#L108)，记录数据规模、并发数、错误率和 P95 延迟，再决定改哪里。

## 可复现实验 · 同一个型号为什么有时搜不到

把以下整段粘贴到项目根目录的 PowerShell。它复用项目的测试环境，结束时清理临时测试数据。每轮固定文档、问题、返回上限和重排开关，只改变检索方式。

```powershell
@'
import sys
sys.path.insert(0, "tests")
from test_retrieval import RetrievalTests, word_bytes

case = RetrievalTests()
case.setUp()
try:
    case.upload(word_bytes(image=True))
    for query in ("LASER900", "2.5kW", "25"):
        for method in ("bm25", "vector", "hybrid"):
            result = case.search(query, retrieval_method=method, top_k=3, rerank=False)
            rows = [hit["search_text"].splitlines()[-1] for hit in result["results"]]
            print(query, method, result["total"], rows)
finally:
    case.tearDown()
'@ | .\.venv\Scripts\python.exe -X utf8 -
```

本项目默认测试配置下的实测结果。数字表示本次返回的片段数，最多 3 条。

| 查询 | BM25 | 本地向量 | 混合 | 核对原文 |
| --- | ---: | ---: | ---: | --- |
| LASER900 | 1 | 0 | 1 | 型号为 LASER-900 |
| 2.5kW | 1 | 1 | 1 | 功率为 2.5 kW |
| 25 | 0 | 0 | 0 | 不应把小数 2.5 当作 25 |

这里的本地向量用词元哈希生成。外部语义模型的结果需要单独验证。一份样例只适合验证行为，不能据此选出普遍最优的检索方法。

### 第一张知识卡 · 型号检索

- **现象**　表里有 `LASER-900`，用 `LASER900` 查询时两种检索结果不同。
- **关系 1**　[lexical_terms](../rag_service/retrieval.py#L20) → 给带连字符的型号增加别名 → `laser900` → BM25 可以命中。
- **关系 2**　[terms](../rag_service/embeddings.py#L13) → 把原型号拆成 `laser` 和 `900` → 查询只得到 `laser900` → [本地向量路径](../rag_service/service.py#L467) 要求有共同词元，故跳过该片段。
- **关系 3**　混合检索 → 合并两路候选 → 保留关键词命中。向量没有命中和向量服务报错是两种情况，可查 `retrieval.degraded` 区分是否发生降级。
- **证据**　上面的三组查询和 [型号及原文链接测试](../tests/test_retrieval.py#L100)。
- **下一步**　改查 `LASER-900`，先预测结果，再运行。把猜错的原因补到这张卡。

## 自己扩展图谱

用 Markdown 即可。每周挑一个工作中遇到的问题，把下列模板复制一份。保存代码相对路径、函数名和脱敏样例，方便同事复核。每次用带动词的箭头连到至少一个已有节点。

```markdown
### 问题　用户看到了什么？
- 复现条件　哪份样例、哪条请求、哪些配置？
- 输入和输出　关键字段分别是什么？
- 技术关系　A 通过什么动作影响 B？什么条件下成立？
- 代码入口　文件、函数、断点位置
- 验证证据　预期、实测、能证明结论的测试
- 适用边界　换一种输入或配置，结论还成立吗？
- 关联问题　链接到另一张卡片
```

**下一张卡可以写**　“上传成功后马上搜不到，应该先查什么？”先看 `status_url` 和任务状态，再核对知识库、文档版本与过滤条件，然后查两路候选数量，最后检查排序与返回上限。若能找到原文却回答有误，再看生成与核验。每次只改变一个条件。
