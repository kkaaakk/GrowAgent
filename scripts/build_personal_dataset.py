"""Build the synthetic GrowAgent personal document dataset.

All content is fabricated for engineering evaluation. Run with the RAG
experiment environment because it provides python-docx, python-pptx, Pillow and
PyMuPDF:

    .venv-rag/Scripts/python.exe scripts/build_personal_dataset.py

The generator writes ``data/growagent/documents/<user>/...`` and a manifest
with SHA-256 digests. Questions and gold evidence are maintained in
``data/growagent/qa.jsonl``.
"""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pymupdf
from docx import Document
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation
from pptx.util import Pt

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "growagent"
DOCS = OUT / "documents"


def write_text(user: str, name: str, text: str) -> Path:
    path = DOCS / user / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.strip() + "\n", encoding="utf8")
    return path


def write_pdf(user: str, name: str, pages: list[str]) -> Path:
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
    return path


def write_docx(user: str, name: str, title: str, paragraphs: list[str]) -> Path:
    path = DOCS / user / name
    path.parent.mkdir(parents=True, exist_ok=True)
    document = Document()
    document.add_heading(title, level=1)
    for text in paragraphs:
        document.add_paragraph(text)
    document.save(path)
    return path


def write_pptx(user: str, name: str, slides: list[tuple[str, list[str]]]) -> Path:
    path = DOCS / user / name
    path.parent.mkdir(parents=True, exist_ok=True)
    presentation = Presentation()
    for title, lines in slides:
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = title
        frame = slide.placeholders[1].text_frame
        frame.text = lines[0]
        for line in lines[1:]:
            paragraph = frame.add_paragraph()
            paragraph.text = line
            paragraph.font.size = Pt(20)
    presentation.save(path)
    return path


def write_png(user: str, name: str, lines: list[str]) -> Path:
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
    return path


def build() -> list[dict]:
    rows = []

    def add(user: str, path: Path, title: str) -> None:
        content = path.read_bytes()
        rows.append(
            {
                "user_id": user,
                "path": path.relative_to(DOCS).as_posix(),
                "title": title,
                "file_type": path.suffix.lower().lstrip("."),
                "sha256": sha256(content).hexdigest(),
                "bytes": len(content),
            }
        )

    add(
        "alice",
        write_text(
            "alice",
            "机器学习课程笔记.md",
            """
# 机器学习课程笔记

## 监督学习
监督学习使用带标签数据训练模型，常见任务包括分类和回归。

## 偏差与方差
高偏差表现为欠拟合，高方差表现为过拟合。增加训练数据通常有助于降低方差。

## 正则化
L2 正则化通过惩罚权重平方抑制过拟合，L1 正则化更容易产生稀疏权重。

## 学习率
学习率过大会导致损失震荡甚至发散，学习率过小则收敛缓慢。
""",
        ),
        "机器学习课程笔记",
    )
    add(
        "alice",
        write_text(
            "alice",
            "概率论复习提纲.txt",
            """
概率论复习提纲

1. 条件概率：P(A|B) = P(A∩B) / P(B)。
2. 全概率公式：把复杂事件拆分到一组互斥完备事件上求和。
3. 贝叶斯公式：P(A|B) = P(B|A)P(A) / P(B)，用于根据新证据更新先验概率。
4. 随机变量独立性：联合分布等于边缘分布乘积。
5. 大数定律说明样本均值依概率收敛到期望。
""",
        ),
        "概率论复习提纲",
    )
    add(
        "alice",
        write_pdf(
            "alice",
            "数据分析实习简历.pdf",
            [
                """
张小雨（合成资料）
数据分析实习生简历

教育背景
统计学专业，本科三年级。主修课程：概率论、数理统计、数据库原理。

技能
Python、SQL、Pandas、Tableau、Excel。
""",
                """
项目经历
PulseFlow 用户行为采集与营销系统
- 使用 Kafka、Redis、MySQL 构建事件采集与指标聚合链路。
- 使用 MySQL 唯一键和本地事务实现事件幂等入库。
- 将核心报表生成时间从 15 分钟降低到 40 秒。

数据仓库课程项目
- 使用 ODS、DWD、DWS、ADS 分层组织数据。
- 编写窗口函数计算用户次日留存率。
""",
            ],
        ),
        "数据分析实习简历",
    )
    add(
        "alice",
        write_text(
            "alice",
            "PulseFlow项目设计.md",
            """
# PulseFlow 核心设计

## 已确认方案

使用 MySQL 唯一键和本地事务实现事件幂等入库。

## 设计原因

避免 Kafka 重复消费造成指标重复累加。消费者先写事件明细表，再在本地事务中更新聚合表。

## 缓存一致性

采用 Cache Aside，先更新数据库再删除缓存，并对热点键使用延迟双删。

## 待验证事项

进一步验证异常重投场景，以及 Redis 删除失败时的补偿策略。
""",
        ),
        "PulseFlow 核心设计",
    )
    add(
        "alice",
        write_text(
            "alice",
            "Agent项目设计.md",
            """
# 学习助手 Agent 项目设计

## 协作方式

采用 OpenAI Agents SDK 的 Handoff 与 Agent-as-Tool 协作。Manager 负责综合任务分解，Learning 与
Career 分别处理专业子任务。

## 工具与证据

工具完整结果写入 PostgreSQL，模型只看到预览，需要时通过 read_evidence 分页回查。

## 成本控制

Run 级共享预算限制模型调用、工具调用和搜索调用次数。

## 待验证事项

长上下文压缩阈值仍需要在真实对话中校准。
""",
        ),
        "学习助手 Agent 项目设计",
    )
    add(
        "alice",
        write_text(
            "alice",
            "缓存一致性学习总结.md",
            """
# 缓存一致性学习总结

## Cache Aside

读请求先查缓存，未命中再查数据库并回填。写请求先更新数据库，再删除缓存。

## 延迟双删

更新数据库后删除一次缓存，延迟一段时间再删除一次，降低并发读写造成的脏数据窗口。

## 版本号

对强一致要求较高的数据，可以在缓存值中携带版本号，读取时校验版本。
""",
        ),
        "缓存一致性学习总结",
    )
    add(
        "alice",
        write_text(
            "alice",
            "面试题整理.md",
            """
# 后端面试题整理

## Kafka 如何保证消息不丢失
生产者使用 acks=all，Broker 开启副本同步，消费者关闭自动提交并手动提交位点。

## MySQL 索引失效场景
对索引列使用函数、隐式类型转换、前导通配符 LIKE、范围条件后继续使用后续联合索引列。

## 幂等设计
使用唯一键、去重表或状态机保证同一请求只生效一次。
""",
        ),
        "后端面试题整理",
    )
    add(
        "alice",
        write_pdf(
            "alice",
            "数据仓库课件.pdf",
            [
                """
数据仓库课件

第一章 数据仓库分层
ODS 保存原始数据，DWD 做明细清洗，DWS 做主题汇总，ADS 面向应用输出指标。
""",
                """
第二章 维度建模

星型模型由一个事实表和多个维度表组成，结构简单、查询性能好。
雪花模型对维度表继续规范化，减少冗余但增加连接复杂度。
""",
                """
第三章 缓慢变化维

SCD1 直接覆盖旧值，不保留历史。
SCD2 通过版本行、生效时间和失效时间保存历史变化。
""",
            ],
        ),
        "数据仓库课件",
    )
    add(
        "alice",
        write_pptx(
            "alice",
            "系统设计课程讲义.pptx",
            [
                ("系统设计课程讲义", ["缓存、消息队列与限流"]),
                (
                    "缓存一致性",
                    [
                        "先更新数据库，再删除缓存",
                        "延迟双删降低并发脏数据窗口",
                    ],
                ),
                (
                    "消息队列",
                    [
                        "Kafka 分区内有序",
                        "消费者需要处理重复消息",
                    ],
                ),
                (
                    "限流",
                    [
                        "令牌桶算法允许短时突发流量",
                        "漏桶算法输出速率更平滑",
                    ],
                ),
            ],
        ),
        "系统设计课程讲义",
    )
    add(
        "alice",
        write_png(
            "alice",
            "手写面试笔记.png",
            [
                "面试复盘",
                "项目最难的问题：Kafka 重复消费",
                "解决方式：MySQL 唯一键 + 本地事务",
                "待改进：补偿任务监控",
            ],
        ),
        "手写面试笔记",
    )
    add(
        "alice",
        write_docx(
            "alice",
            "模拟笔试题.docx",
            "模拟笔试题",
            [
                "算法题：给定一个整数数组和目标值，返回两数之和的下标。",
                "SQL 题：使用窗口函数计算每个用户第二次下单时间。",
                "设计题：设计一个支持过期时间的短链接服务。",
            ],
        ),
        "模拟笔试题",
    )
    add(
        "alice",
        write_text(
            "alice",
            "学习计划.txt",
            """
学习计划

第 1 周：SQL 窗口函数与执行计划。
第 2 周：数据仓库建模与维度设计。
第 3 周：PulseFlow 项目复盘与面试表达。
第 4 周：Agent 项目总结与模拟面试。
""",
        ),
        "学习计划",
    )

    add(
        "bob",
        write_text(
            "bob",
            "产品经理求职笔记.md",
            """
# 产品经理求职笔记

## 用户增长

AARRR 模型包括获取、激活、留存、收入、推荐五个阶段。

## 北极星指标

北极星指标应能反映用户获得的核心价值，而不是单纯注册量。

## 需求分析

先区分用户诉求与解决方案，再用访谈和数据分析验证假设。
""",
        ),
        "产品经理求职笔记",
    )
    add(
        "bob",
        write_pdf(
            "bob",
            "模拟简历_产品实习.pdf",
            [
                """
李一帆（合成资料）
产品实习生简历

教育背景
信息管理与信息系统专业，本科四年级。

经历
校园二手交易平台增长项目
- 负责邀请码裂变活动与渠道归因。
- 将次日留存从 32% 提升到 41%。
""",
                """
技能
SQL、Axure、Tableau、用户访谈、A/B 测试。

项目
优惠券系统需求设计
- 覆盖库存扣减、幂等领取和过期回收。
""",
            ],
        ),
        "模拟简历_产品实习",
    )
    add(
        "bob",
        write_text(
            "bob",
            "用户增长项目复盘.md",
            """
# 用户增长项目复盘

## 背景

校园二手交易平台冷启动阶段，新增用户多但次日留存低。

## 动作

设计邀请码裂变活动，按渠道拆分归因，针对高频品类做首页推荐。

## 结果

次日留存从 32% 提升到 41%，邀请带来的新用户占比达到 28%。

## 反思

活动期间库存与风控压力较大，下次需要提前做容量评估。
""",
        ),
        "用户增长项目复盘",
    )
    add(
        "bob",
        write_docx(
            "bob",
            "数据分析课程作业.docx",
            "数据分析课程作业",
            [
                "作业目标：使用 SQL 计算用户次日留存率。",
                "方法：用窗口函数标记首次登录日期，再按注册日期分组计算。",
                "结论：留存率在活动上线后提升约 9 个百分点。",
            ],
        ),
        "数据分析课程作业",
    )
    add(
        "bob",
        write_text(
            "bob",
            "面试复盘.txt",
            """
面试复盘

面试官问：如何设计一个优惠券系统？
我从库存、幂等、过期三个方面回答：
1. 库存使用预扣减和事务保证不超发。
2. 领取接口使用唯一键保证幂等。
3. 过期使用延迟消息或定时任务回收。
""",
        ),
        "面试复盘",
    )
    add(
        "bob",
        write_png(
            "bob",
            "项目架构图.png",
            [
                "校园二手交易平台架构",
                "Flutter -> API 网关",
                "商品服务 / 订单服务",
                "MySQL + Redis",
            ],
        ),
        "项目架构图",
    )
    return rows


def main() -> None:
    DOCS.mkdir(parents=True, exist_ok=True)
    rows = build()
    manifest = OUT / "manifest.jsonl"
    manifest.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf8",
    )
    print(f"wrote {len(rows)} documents to {DOCS}")
    print(f"manifest: {manifest}")


if __name__ == "__main__":
    main()
