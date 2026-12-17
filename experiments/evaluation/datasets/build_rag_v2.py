"""Build the expanded RAG evaluation dataset (40 docs, 17 legacy + 43 new questions).

Legacy 18 documents and 17 questions are copied unchanged from ``data/growagent``.
New documents are fabricated synthetic study/career files with similar
distractors, version pairs, technical parameters, PDF pages, DOCX and OCR PNG.
Run with an environment that has pymupdf, python-docx and Pillow:

    .venv-rag/Scripts/python.exe experiments/evaluation/datasets/build_rag_v2.py
"""

from __future__ import annotations

import json
import shutil
from hashlib import sha256
from pathlib import Path

from _build import ROOT, common, freeze

HERE = Path(__file__).resolve().parent / "rag_v2"
DOCS = HERE / "documents"
LEGACY_DOCS = ROOT / "data" / "growagent" / "documents"
LEGACY_QA = ROOT / "data" / "growagent" / "qa.jsonl"


def _norm(text: str) -> str:
    import re

    return re.sub(r"\s+", "", text or "")


def write_text(user: str, name: str, text: str) -> tuple[Path, str]:
    path = DOCS / user / name
    path.parent.mkdir(parents=True, exist_ok=True)
    body = text.strip() + "\n"
    path.write_text(body, encoding="utf8")
    return path, body


def write_pdf(user: str, name: str, pages: list[str]) -> tuple[Path, str]:
    import pymupdf

    path = DOCS / user / name
    path.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    for body in pages:
        page = document.new_page()
        page.insert_textbox(
            pymupdf.Rect(64, 64, 531, 778),
            body.strip(),
            fontsize=11,
            fontname="china-s",
            lineheight=1.5,
        )
    document.save(path)
    document.close()
    return path, "\n".join(pages)


def write_docx(user: str, name: str, title: str, paragraphs: list[str]) -> tuple[Path, str]:
    from docx import Document

    path = DOCS / user / name
    path.parent.mkdir(parents=True, exist_ok=True)
    document = Document()
    document.add_heading(title, level=1)
    for text in paragraphs:
        document.add_paragraph(text)
    document.save(path)
    return path, "\n".join([title, *paragraphs])


def write_png(user: str, name: str, lines: list[str]) -> tuple[Path, str]:
    from PIL import Image, ImageDraw, ImageFont

    path = DOCS / user / name
    path.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGB", (1400, 900), "white")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/simhei.ttf", 42)
    except OSError:
        font = ImageFont.load_default()
    y = 90
    for line in lines:
        draw.text((80, y), line, fill="black", font=font)
        y += 90
    draw.rectangle((20, 20, 1380, 880), outline="black", width=4)
    image.save(path)
    return path, "\n".join(lines)


NEW_DOCS: list[tuple[str, str, str, str, object, str]] = [
    # (user, filename, title, kind, payload, source_text_for_validation)
    (
        "alice",
        "网关限流配置说明.md",
        "网关限流配置说明",
        "text",
        """# 网关限流配置说明

## 令牌桶参数
生产环境 API 网关采用令牌桶算法，稳态限流阈值为 800 QPS，突发容量为 1200 QPS。
令牌补充速率为每秒 800 个，桶容量 1200。

## 超限处理
超过阈值时网关返回 HTTP 429，并在响应头 X-RateLimit-Reset 给出重置时间。

## 性能
开启限流后网关自身 P99 延迟为 85 ms，压测持续 30 分钟。
""",
        "",
    ),
    (
        "alice",
        "模型推理服务性能报告.md",
        "模型推理服务性能报告",
        "text",
        """# 模型推理服务性能报告

## 测试配置
测试使用单卡 NVIDIA T4，批大小 batch=32，序列长度 512，权重使用 INT8 量化。

## 指标
单卡吞吐为 38 QPS，P99 首 Token 延迟为 420 ms，平均延迟 180 ms。
显存占用为 9.6 GB，连续压测 2 小时无 OOM。

## 优化
开启连续批处理（continuous batching）后吞吐提升 42%。
""",
        "",
    ),
    (
        "alice",
        "项目A架构方案_v1.md",
        "项目A架构方案 v1",
        "text",
        """# 项目A 任务编排方案（v1）

## 方案
2025 年初版采用 RabbitMQ 作为任务队列，失败任务最多重试 3 次，重试间隔 60 秒。
超过重试次数后写入失败日志表，由人工排查。
""",
        "",
    ),
    (
        "alice",
        "项目A架构方案_v2.md",
        "项目A架构方案 v2",
        "text",
        """# 项目A 任务编排方案（v2）

## 更新说明
2026 年 3 月评审后，原 RabbitMQ 方案替换为 Kafka 作为任务队列。

## 当前方案
失败任务最多重试 5 次，采用指数退避，重试仍失败进入死信队列。
死信队列由补偿任务每 10 分钟扫描一次。
""",
        "",
    ),
    (
        "alice",
        "A-B实验复盘.md",
        "A/B 实验复盘",
        "text",
        """# A/B 实验复盘

## 实验设计
针对首页推荐位做 A/B 实验，对照组为旧排序，实验组为新排序，样本量 12000 人，实验周期 14 天。

## 结果
实验组点击率从 4.2% 提升到 5.1%，转化率提升 0.6 个百分点，p 值为 0.03。

## 结论
新排序在点击率上显著优于旧排序，但人均停留时长下降 8 秒，需要继续观察。
""",
        "",
    ),
    (
        "alice",
        "数据库优化记录.pdf",
        "数据库优化记录",
        "pdf",
        [
            """数据库优化记录
第一章 慢查询背景
订单明细表数据量约 8000 万行，按创建时间查询近 7 天数据时出现明显慢查询，平均耗时 1.8 秒。""",
            """第二章 索引优化
为订单明细表建立联合索引 (user_id, created_at) 后，慢查询耗时从 1.8 秒降低到 120 ms。
同时将历史数据按月份归档，归档后单表行数控制在 1200 万行以内。""",
        ],
        "",
    ),
    (
        "alice",
        "分布式锁学习笔记.txt",
        "分布式锁学习笔记",
        "text",
        """分布式锁学习笔记

1. Redis 分布式锁通过 SET key value NX PX 设置租约，租约时间 30 秒。
2. 持有锁的线程需要每 10 秒续期一次，避免业务执行时间超过租约。
3. Redlock 要求多数派节点加锁成功，通常部署 5 个独立 Redis 节点。
4. 数据库唯一索引也可以实现分布式锁，但性能低于 Redis。
""",
        "",
    ),
    (
        "alice",
        "限流算法对比笔记.md",
        "限流算法对比笔记",
        "text",
        """# 限流算法对比笔记

## 固定窗口
固定窗口实现简单，但存在临界突发问题。

## 滑动窗口
滑动窗口按时间片统计请求数，精度高于固定窗口，内存开销更大。

## 令牌桶
令牌桶允许短时突发，适合 API 网关场景。

## 漏桶
漏桶以固定速率输出请求，适合保护下游服务。
""",
        "",
    ),
    (
        "bob",
        "优惠券系统方案_v1.md",
        "优惠券系统方案 v1",
        "text",
        """# 优惠券系统方案（v1）

## 领取
领取接口先查询库存，再直接扣减数据库库存字段，未做幂等控制。

## 过期
过期优惠券通过每小时一次的全量轮询扫描回收。
""",
        "",
    ),
    (
        "bob",
        "优惠券系统方案_v2.md",
        "优惠券系统方案 v2",
        "text",
        """# 优惠券系统方案（v2）

## 领取
领取接口使用 Redis 预扣减库存，并通过唯一键保证幂等，同一用户同一活动只能领取一次。

## 库存
数据库库存使用乐观锁兜底，防止超发。

## 过期
过期回收改为延迟消息，优惠券到期后由消费者回收并返还库存。
""",
        "",
    ),
    (
        "bob",
        "用户增长实验记录.md",
        "用户增长实验记录",
        "text",
        """# 用户增长实验记录

## 首页推荐实验
对首页推荐策略做灰度实验，实验组点击率从 5.2% 提升到 6.8%，样本覆盖 8000 名用户。

## 邀请裂变
邀请码裂变活动带来的新用户占比为 28%，次日留存从 32% 提升到 41%。

## 风险
活动高峰期风控规则拦截率上升 3 个百分点，需要提前评估容量。
""",
        "",
    ),
    (
        "bob",
        "竞品分析报告.md",
        "竞品分析报告",
        "text",
        """# 竞品分析报告

## 竞品对比
产品 A 提供邀请返现，产品 B 主推拼团，产品 C 提供校园认证优惠。
三家竞品都未提供按课程分类的优惠券。

## 结论
建议聚焦校园认证与高频品类推荐，避免直接补贴价格战。
""",
        "",
    ),
    (
        "bob",
        "面试复盘_二面.txt",
        "面试复盘（二面）",
        "text",
        """面试复盘（二面）

面试官问：如何设计一个秒杀系统？
我从四个方面回答：
1. 库存预热到 Redis，使用 Lua 脚本预扣减，防止超卖。
2. 下单请求写入 Kafka，异步创建订单。
3. 使用令牌桶对入口限流，保护数据库。
4. 订单接口使用唯一键保证幂等。
""",
        "",
    ),
    (
        "bob",
        "需求评审笔记.docx",
        "需求评审笔记",
        "docx",
        [
            "优惠券过期回收：采用延迟消息，到期后回收优惠券并返还库存。",
            "领取幂等：同一用户同一活动只能领取一张，使用唯一键约束。",
            "风控：黑名单用户领取时直接拦截并记录审计日志。",
        ],
        "",
    ),
    (
        "carol",
        "前端性能优化笔记.md",
        "前端性能优化笔记",
        "text",
        """# 前端性能优化笔记

## 首屏优化
通过路由懒加载与代码分割，首屏 JavaScript 体积从 1.8 MB 降低到 620 KB。
图片统一使用 WebP，并开启 CDN 缓存。

## 渲染优化
长列表使用虚拟滚动，只渲染可视区域内的 20 条数据。
""",
        "",
    ),
    (
        "carol",
        "React项目复盘.md",
        "React 项目复盘",
        "text",
        """# React 项目复盘

## 技术栈
项目使用 React 18、Vite 与 TypeScript 构建。

## 状态管理
2025 年初版使用 Redux Toolkit 管理全局状态，后迁移到 Zustand，状态代码体积减少 18%。

## 路由
页面路由使用 React Router 6，登录页做了路由守卫。
""",
        "",
    ),
    (
        "carol",
        "算法刷题计划.txt",
        "算法刷题计划",
        "text",
        """算法刷题计划

第 1 周：数组、链表与双指针。
第 2 周：二叉树与递归。
第 3 周：动态规划与背包问题。
第 4 周：图论与并查集。
""",
        "",
    ),
    (
        "carol",
        "简历_前端实习.md",
        "前端开发实习简历",
        "text",
        """# 林知夏（合成资料）前端开发实习简历

## 教育背景
计算机科学与技术专业，本科三年级。

## 技能
JavaScript、TypeScript、React、Vite、CSS、Git。

## 项目经历
校园课程表应用：使用 React 18 与 Zustand 实现课程冲突检测，首屏加载时间从 2.8 秒降低到 1.2 秒。
""",
        "",
    ),
    (
        "carol",
        "实习项目设计_v1.md",
        "实习项目设计 v1",
        "text",
        """# 实习项目设计（v1）

## 技术选型
列表页状态管理使用 Redux Toolkit，请求库使用 Axios，构建工具使用 Webpack。

## 部署
使用传统虚拟机部署，静态资源未接入 CDN。
""",
        "",
    ),
    (
        "carol",
        "实习项目设计_v2.md",
        "实习项目设计 v2",
        "text",
        """# 实习项目设计（v2）

## 技术选型
状态管理由 Redux Toolkit 迁移到 Zustand，构建工具由 Webpack 升级为 Vite。

## 性能
接入 CDN 后静态资源平均加载时间降低 35%，构建时间从 95 秒缩短到 18 秒。
""",
        "",
    ),
    (
        "carol",
        "手写面试笔记.png",
        "手写面试笔记（前端）",
        "png",
        [
            "前端面试复盘",
            "虚拟列表卡顿原因：一次性渲染全部节点",
            "解决方案：分片渲染 + 虚拟滚动",
            "待改进：图片懒加载阈值",
        ],
        "",
    ),
    (
        "carol",
        "性能测试报告.pdf",
        "性能测试报告",
        "pdf",
        [
            """前端性能测试报告
第一章 测试环境
测试设备为普通办公笔记本，浏览器 Chrome 120，网络模拟 4G 带宽。""",
            """第二章 测试结果
优化前首屏加载时间为 2.8 秒，优化后降低到 1.2 秒。
长列表滚动帧率从 38 FPS 提升到 58 FPS，内存占用下降 22%。""",
        ],
        "",
    ),
]

NEW_QA = [
    {
        "id": "N01",
        "user_id": "alice",
        "question": "API 网关的稳态限流阈值和突发容量分别是多少？",
        "answerable": True,
        "gold_doc_ids": ["alice/网关限流配置说明.md"],
        "gold_evidence": ["稳态限流阈值为 800 QPS", "突发容量为 1200 QPS"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "parameter"],
    },
    {
        "id": "N02",
        "user_id": "alice",
        "question": "网关遇到过载请求时会返回什么状态码？",
        "answerable": True,
        "gold_doc_ids": ["alice/网关限流配置说明.md"],
        "gold_evidence": ["返回 HTTP 429"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["semantic", "parameter"],
    },
    {
        "id": "N03",
        "user_id": "alice",
        "question": "网关开启限流后的自身 P99 延迟是多少？",
        "answerable": True,
        "gold_doc_ids": ["alice/网关限流配置说明.md"],
        "gold_evidence": ["P99 延迟为 85 ms"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["parameter"],
    },
    {
        "id": "N04",
        "user_id": "alice",
        "question": "模型推理服务的批大小、吞吐和 P99 首 Token 延迟分别是多少？",
        "answerable": True,
        "gold_doc_ids": ["alice/模型推理服务性能报告.md"],
        "gold_evidence": ["批大小 batch=32", "吞吐为 38 QPS", "P99 首 Token 延迟为 420 ms"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "parameter"],
    },
    {
        "id": "N05",
        "user_id": "alice",
        "question": "推理服务开启连续批处理后吞吐提升了多少？",
        "answerable": True,
        "gold_doc_ids": ["alice/模型推理服务性能报告.md"],
        "gold_evidence": ["吞吐提升 42%"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["semantic", "parameter"],
    },
    {
        "id": "N06",
        "user_id": "alice",
        "question": "项目A 目前的任务队列和失败重试策略是什么？",
        "answerable": True,
        "gold_doc_ids": ["alice/项目A架构方案_v2.md"],
        "gold_evidence": ["替换为 Kafka 作为任务队列", "失败任务最多重试 5 次", "进入死信队列"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["version_update", "keyword"],
    },
    {
        "id": "N07",
        "user_id": "alice",
        "question": "项目A 初版方案使用什么任务队列、最多重试几次？",
        "answerable": True,
        "gold_doc_ids": ["alice/项目A架构方案_v1.md"],
        "gold_evidence": ["RabbitMQ 作为任务队列", "最多重试 3 次"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["distractor", "keyword"],
    },
    {
        "id": "N08",
        "user_id": "alice",
        "question": "A/B 实验的点击率从多少提升到多少？",
        "answerable": True,
        "gold_doc_ids": ["alice/A-B实验复盘.md"],
        "gold_evidence": ["点击率从 4.2% 提升到 5.1%"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "metric"],
    },
    {
        "id": "N09",
        "user_id": "alice",
        "question": "A/B 实验对人均停留时长有什么影响？",
        "answerable": True,
        "gold_doc_ids": ["alice/A-B实验复盘.md"],
        "gold_evidence": ["人均停留时长下降 8 秒"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["semantic", "metric"],
    },
    {
        "id": "N10",
        "user_id": "alice",
        "question": "数据库优化记录中，建立联合索引后慢查询耗时降低到多少？",
        "answerable": True,
        "gold_doc_ids": ["alice/数据库优化记录.pdf"],
        "gold_evidence": ["慢查询耗时从 1.8 秒降低到 120 ms"],
        "expected_pages": [2],
        "isolation_doc_ids": [],
        "tags": ["pdf", "page", "metric"],
    },
    {
        "id": "N11",
        "user_id": "alice",
        "question": "数据库优化记录里对订单明细表建立的是什么联合索引？",
        "answerable": True,
        "gold_doc_ids": ["alice/数据库优化记录.pdf"],
        "gold_evidence": ["联合索引 (user_id, created_at)"],
        "expected_pages": [2],
        "isolation_doc_ids": [],
        "tags": ["pdf", "keyword", "page"],
    },
    {
        "id": "N12",
        "user_id": "alice",
        "question": "Redis 分布式锁的租约时间和续期间隔是多少？",
        "answerable": True,
        "gold_doc_ids": ["alice/分布式锁学习笔记.txt"],
        "gold_evidence": ["租约时间 30 秒", "每 10 秒续期一次"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "parameter"],
    },
    {
        "id": "N13",
        "user_id": "alice",
        "question": "Redlock 通常部署几个独立 Redis 节点？",
        "answerable": True,
        "gold_doc_ids": ["alice/分布式锁学习笔记.txt"],
        "gold_evidence": ["部署 5 个独立 Redis 节点"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["semantic", "parameter"],
    },
    {
        "id": "N14",
        "user_id": "alice",
        "question": "限流算法对比笔记里，哪种算法适合保护下游服务？",
        "answerable": True,
        "gold_doc_ids": ["alice/限流算法对比笔记.md"],
        "gold_evidence": ["漏桶以固定速率输出请求，适合保护下游服务"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["distractor", "semantic"],
    },
    {
        "id": "N15",
        "user_id": "alice",
        "question": "我上传的网关限流配置和限流算法对比笔记里，分别提到了哪种限流算法？",
        "answerable": True,
        "gold_doc_ids": ["alice/网关限流配置说明.md", "alice/限流算法对比笔记.md"],
        "gold_evidence": ["令牌桶算法", "漏桶"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["multi_evidence", "cross_doc"],
    },
    {
        "id": "N16",
        "user_id": "alice",
        "question": "结合数据分析实习简历和项目A架构方案，PulseFlow 的幂等方案与项目A 当前的任务队列分别是什么？",
        "answerable": True,
        "gold_doc_ids": ["alice/数据分析实习简历.pdf", "alice/项目A架构方案_v2.md"],
        "gold_evidence": ["MySQL 唯一键和本地事务实现事件幂等入库", "Kafka"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["multi_evidence", "cross_doc", "version_update"],
    },
    {
        "id": "N17",
        "user_id": "bob",
        "question": "优惠券系统 v2 的领取接口用什么保证幂等？",
        "answerable": True,
        "gold_doc_ids": ["bob/优惠券系统方案_v2.md"],
        "gold_evidence": ["唯一键保证幂等"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["version_update", "keyword"],
    },
    {
        "id": "N18",
        "user_id": "bob",
        "question": "优惠券过期回收现在采用什么方案？",
        "answerable": True,
        "gold_doc_ids": ["bob/优惠券系统方案_v2.md"],
        "gold_evidence": ["过期回收改为延迟消息"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["version_update", "semantic"],
    },
    {
        "id": "N19",
        "user_id": "bob",
        "question": "优惠券系统 v1 的过期回收是如何实现的？",
        "answerable": True,
        "gold_doc_ids": ["bob/优惠券系统方案_v1.md"],
        "gold_evidence": ["每小时一次的全量轮询扫描回收"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["distractor", "keyword"],
    },
    {
        "id": "N20",
        "user_id": "bob",
        "question": "首页推荐实验的点击率从多少提升到多少？",
        "answerable": True,
        "gold_doc_ids": ["bob/用户增长实验记录.md"],
        "gold_evidence": ["点击率从 5.2% 提升到 6.8%"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "metric"],
    },
    {
        "id": "N21",
        "user_id": "bob",
        "question": "结合用户增长项目复盘和竞品分析报告，项目用了什么增长动作、竞品策略分别是什么？",
        "answerable": True,
        "gold_doc_ids": ["bob/用户增长项目复盘.md", "bob/竞品分析报告.md"],
        "gold_evidence": ["邀请码裂变活动", "产品 A 提供邀请返现"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["multi_evidence", "cross_doc"],
    },
    {
        "id": "N22",
        "user_id": "bob",
        "question": "竞品分析报告里三家竞品分别提供什么策略？",
        "answerable": True,
        "gold_doc_ids": ["bob/竞品分析报告.md"],
        "gold_evidence": ["产品 A 提供邀请返现", "产品 B 主推拼团", "产品 C 提供校园认证优惠"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "multi_value"],
    },
    {
        "id": "N23",
        "user_id": "bob",
        "question": "秒杀系统面试题中，库存预扣减使用什么方式防止超卖？",
        "answerable": True,
        "gold_doc_ids": ["bob/面试复盘_二面.txt"],
        "gold_evidence": ["使用 Lua 脚本预扣减，防止超卖"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["semantic", "keyword"],
    },
    {
        "id": "N24",
        "user_id": "bob",
        "question": "秒杀系统面试题里下单请求写入哪个消息队列？",
        "answerable": True,
        "gold_doc_ids": ["bob/面试复盘_二面.txt"],
        "gold_evidence": ["下单请求写入 Kafka"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["semantic", "keyword"],
    },
    {
        "id": "N25",
        "user_id": "bob",
        "question": "需求评审笔记里优惠券过期回收采用什么方式？",
        "answerable": True,
        "gold_doc_ids": ["bob/需求评审笔记.docx"],
        "gold_evidence": ["采用延迟消息，到期后回收优惠券并返还库存"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["docx", "semantic"],
    },
    {
        "id": "N26",
        "user_id": "bob",
        "question": "结合优惠券系统方案 v2 和需求评审笔记，领取幂等和过期回收分别怎么实现？",
        "answerable": True,
        "gold_doc_ids": ["bob/优惠券系统方案_v2.md", "bob/需求评审笔记.docx"],
        "gold_evidence": ["唯一键保证幂等", "采用延迟消息"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["multi_evidence", "cross_doc"],
    },
    {
        "id": "N27",
        "user_id": "carol",
        "question": "前端性能优化笔记中，首屏 JavaScript 体积从多少降低到多少？",
        "answerable": True,
        "gold_doc_ids": ["carol/前端性能优化笔记.md"],
        "gold_evidence": ["体积从 1.8 MB 降低到 620 KB"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "metric"],
    },
    {
        "id": "N28",
        "user_id": "carol",
        "question": "长列表渲染优化采用了什么方案，只渲染多少条数据？",
        "answerable": True,
        "gold_doc_ids": ["carol/前端性能优化笔记.md"],
        "gold_evidence": ["长列表使用虚拟滚动", "可视区域内的 20 条数据"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["semantic", "parameter"],
    },
    {
        "id": "N29",
        "user_id": "carol",
        "question": "实习项目设计 v2 相比 v1，状态管理和构建工具分别有什么变化？",
        "answerable": True,
        "gold_doc_ids": ["carol/实习项目设计_v2.md"],
        "gold_evidence": ["迁移到 Zustand", "升级为 Vite"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["version_update", "keyword"],
    },
    {
        "id": "N30",
        "user_id": "carol",
        "question": "实习项目 v1 使用了什么状态管理和构建工具？",
        "answerable": True,
        "gold_doc_ids": ["carol/实习项目设计_v1.md"],
        "gold_evidence": ["Redux Toolkit", "Webpack"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["distractor", "keyword"],
    },
    {
        "id": "N31",
        "user_id": "carol",
        "question": "手写面试笔记里虚拟列表卡顿的解决方案是什么？",
        "answerable": True,
        "gold_doc_ids": ["carol/手写面试笔记.png"],
        "gold_evidence": ["分片渲染", "虚拟滚动"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["ocr", "semantic"],
    },
    {
        "id": "N32",
        "user_id": "carol",
        "question": "性能测试报告显示优化后首屏加载时间降低到多少？",
        "answerable": True,
        "gold_doc_ids": ["carol/性能测试报告.pdf"],
        "gold_evidence": ["优化后降低到 1.2 秒"],
        "expected_pages": [2],
        "isolation_doc_ids": [],
        "tags": ["pdf", "page", "metric"],
    },
    {
        "id": "N33",
        "user_id": "carol",
        "question": "性能测试报告中长列表滚动帧率和内存占用有什么变化？",
        "answerable": True,
        "gold_doc_ids": ["carol/性能测试报告.pdf"],
        "gold_evidence": ["帧率从 38 FPS 提升到 58 FPS", "内存占用下降 22%"],
        "expected_pages": [2],
        "isolation_doc_ids": [],
        "tags": ["pdf", "page", "metric"],
    },
    {
        "id": "N34",
        "user_id": "carol",
        "question": "算法刷题计划第 3 周安排什么内容？",
        "answerable": True,
        "gold_doc_ids": ["carol/算法刷题计划.txt"],
        "gold_evidence": ["第 3 周：动态规划与背包问题"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["keyword", "distractor"],
    },
    {
        "id": "N35",
        "user_id": "carol",
        "question": "结合简历和 React 项目复盘，我的技能栈与项目状态管理方案是什么？",
        "answerable": True,
        "gold_doc_ids": ["carol/简历_前端实习.md", "carol/React项目复盘.md"],
        "gold_evidence": ["React、Vite、CSS、Git", "迁移到 Zustand"],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["multi_evidence", "cross_doc"],
    },
    {
        "id": "N36",
        "user_id": "alice",
        "question": "我的托福成绩是多少？",
        "answerable": False,
        "gold_doc_ids": [],
        "gold_evidence": [],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["no_answer"],
    },
    {
        "id": "N37",
        "user_id": "bob",
        "question": "我的驾照考试什么时候通过的？",
        "answerable": False,
        "gold_doc_ids": [],
        "gold_evidence": [],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["no_answer"],
    },
    {
        "id": "N38",
        "user_id": "alice",
        "question": "我的学习计划里第 5 周安排了 Kubernetes 吗？",
        "answerable": False,
        "gold_doc_ids": [],
        "gold_evidence": [],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["wrong_premise", "no_answer"],
    },
    {
        "id": "N39",
        "user_id": "bob",
        "question": "我在优惠券系统方案 v2 中使用了 RocketMQ 做延迟消息吗？",
        "answerable": False,
        "gold_doc_ids": [],
        "gold_evidence": [],
        "expected_pages": [],
        "isolation_doc_ids": [],
        "tags": ["wrong_premise", "no_answer"],
    },
    {
        "id": "N40",
        "user_id": "carol",
        "question": "PulseFlow 项目如何保证事件幂等入库？",
        "answerable": False,
        "gold_doc_ids": [],
        "gold_evidence": [],
        "expected_pages": [],
        "isolation_doc_ids": ["alice/PulseFlow项目设计.md", "alice/数据分析实习简历.pdf"],
        "tags": ["cross_user", "no_answer"],
    },
    {
        "id": "N41",
        "user_id": "alice",
        "question": "React 项目复盘里状态管理用了什么？",
        "answerable": False,
        "gold_doc_ids": [],
        "gold_evidence": [],
        "expected_pages": [],
        "isolation_doc_ids": ["carol/React项目复盘.md", "carol/实习项目设计_v2.md"],
        "tags": ["cross_user", "no_answer"],
    },
    {
        "id": "N42",
        "user_id": "bob",
        "question": "网关限流配置的突发容量是多少？",
        "answerable": False,
        "gold_doc_ids": [],
        "gold_evidence": [],
        "expected_pages": [],
        "isolation_doc_ids": ["alice/网关限流配置说明.md"],
        "tags": ["cross_user", "no_answer"],
    },
    {
        "id": "N43",
        "user_id": "alice",
        "question": "结合项目A架构方案 v2 和数据库优化记录，分别提到了哪些可靠性或性能优化？",
        "answerable": True,
        "gold_doc_ids": ["alice/项目A架构方案_v2.md", "alice/数据库优化记录.pdf"],
        "gold_evidence": ["死信队列", "联合索引 (user_id, created_at)"],
        "expected_pages": [2],
        "isolation_doc_ids": [],
        "tags": ["multi_evidence", "cross_doc", "version_update"],
    },
]


def main() -> None:
    if HERE.exists():
        shutil.rmtree(HERE)
    DOCS.mkdir(parents=True)
    docs_manifest = []
    source_text: dict[str, str] = {}
    for line in (ROOT / "data" / "growagent" / "manifest.jsonl").read_text(encoding="utf8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        relative = row["path"]
        target = DOCS / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(LEGACY_DOCS / relative, target)
        docs_manifest.append({**row, "split": "legacy"})
    for user, name, title, kind, payload, _ in NEW_DOCS:
        if kind == "text":
            path, text = write_text(user, name, str(payload))
        elif kind == "pdf":
            path, text = write_pdf(user, name, list(payload))
        elif kind == "docx":
            path, text = write_docx(user, name, title, list(payload))
        elif kind == "png":
            path, text = write_png(user, name, list(payload))
        else:
            raise ValueError(kind)
        relative = path.relative_to(DOCS).as_posix()
        content = path.read_bytes()
        source_text[relative] = text
        docs_manifest.append(
            {
                "user_id": user,
                "path": relative,
                "title": title,
                "file_type": path.suffix.lower().lstrip("."),
                "sha256": sha256(content).hexdigest(),
                "bytes": len(content),
                "split": "v2",
            }
        )
    # Index legacy source text for gold-evidence preflight.
    for row in docs_manifest:
        if row["split"] == "legacy" and row["file_type"] in ("md", "txt"):
            relative = row["path"]
            source_text[relative] = (DOCS / relative).read_text(encoding="utf8")
    missing = []
    split_by_path = {row["path"]: row["split"] for row in docs_manifest}
    for question in NEW_QA:
        for evidence in question["gold_evidence"]:
            insecure = [
                doc
                for doc in question["gold_doc_ids"]
                if doc not in source_text and split_by_path.get(doc) != "legacy"
            ]
            legacy_binary = any(
                doc not in source_text and split_by_path.get(doc) == "legacy"
                for doc in question["gold_doc_ids"]
            )
            if insecure or legacy_binary:
                continue
            matches = any(
                _norm(evidence) in _norm(source_text.get(doc, ""))
                for doc in question["gold_doc_ids"]
                if doc in source_text
            )
            if not matches:
                missing.append((question["id"], evidence))
    if missing:
        raise SystemExit(f"Gold evidence not found in plain source text: {missing}")
    common.write_jsonl(HERE / "documents_manifest.jsonl", docs_manifest)
    legacy_rows = []
    for line in LEGACY_QA.read_text(encoding="utf8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        legacy_rows.append({**row, "split": "legacy", "dataset": "growagent-personal-qa-v1"})
    new_rows = [
        {
            "version": "growagent-personal-qa-v2",
            "dataset": "growagent-personal-qa-v2",
            "split": "v2",
            **question,
        }
        for question in NEW_QA
    ]
    common.write_jsonl(HERE / "qa_legacy_v1.jsonl", legacy_rows)
    common.write_jsonl(HERE / "qa_v2.jsonl", new_rows)
    common.write_jsonl(HERE / "qa.jsonl", legacy_rows + new_rows)
    manifest = freeze(
        HERE,
        name="rag-v2-expanded",
        version="growagent-rag-v2-expanded",
        description="Expanded personal RAG dataset: 40 synthetic documents across alice/bob/carol, 17 frozen Phase 03 legacy questions + 43 new questions.",
        records="qa.jsonl",
        extra={
            "documents_manifest": "documents_manifest.jsonl",
            "documents_total": len(docs_manifest),
            "legacy_questions": len(legacy_rows),
            "v2_questions": len(new_rows),
            "users": sorted({row["user_id"] for row in docs_manifest}),
            "splits": ["legacy", "v2"],
        },
    )
    print(
        f"rag_v2: {len(docs_manifest)} docs, {len(legacy_rows)} legacy + {len(new_rows)} new questions, "
        f"fingerprint={manifest['fingerprint'][:12]}"
    )


if __name__ == "__main__":
    main()
