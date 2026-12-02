# 中文医药科普原文

2026-11-08 采集自美国 FDA 和 CDC 官网，共 9 份。Markdown 正文为官方中文版 PDF 的文本节录。采集时对照版面合并行内断行、恢复标题和列表，并清理页眉页脚、图饰、部分历史统计及美国专用电话号码。逐篇的节录说明见来源清单。

2026-12-01 从原发布机构下载并核对了 9 份未修改的 PDF 原件，每份 2 页。清单记录了各原件的官方直链、本地路径、物理页数、下载日期和 SHA-256。CDC 原件同时与官网公布的 SHA-512 一致。

| 文档 | 主题 | 来源 | 原件日期 | 本地原件 |
| --- | --- | --- | --- | --- |
| [我的药物](documents/my-medicines.md) | 用药安全 | FDA 妇女健康办公室与 NACDS | 未标注 | [PDF](originals/fda-my-medicines.pdf) |
| [女性与止痛药](documents/pain-medicines.md) | 用药安全 | FDA | 2021 | [PDF](originals/fda-pain-medicines.pdf) |
| [改善抗生素的使用](documents/antibiotic-use.md) | 用药安全 | CDC | 2017-12-21 | [PDF](originals/cdc-antibiotic-use.pdf) |
| [生物类似药产品概述](documents/biosimilars.md) | 药学知识 | FDA | 未标注 | [PDF](originals/fda-biosimilars.pdf) |
| [心脏健康](documents/heart-health.md) | 慢病科普 | FDA | 2016 | [PDF](originals/fda-heart-health.pdf) |
| [骨质疏松症](documents/osteoporosis.md) | 慢病科普 | FDA | 2024-05 | [PDF](originals/fda-osteoporosis.pdf) |
| [睡眠问题](documents/sleep-problems.md) | 健康科普 | FDA | 2021 | [PDF](originals/fda-sleep-problems.pdf) |
| [家居食物安全](documents/food-safety.md) | 健康科普 | FDA | 2021 | [PDF](originals/fda-food-safety.pdf) |
| [女性与焦虑](documents/women-anxiety.md) | 健康科普 | FDA | 2023-06 | [PDF](originals/fda-women-anxiety.pdf) |

## 后续处理

- [documents](documents/) 存放原有的 Markdown 节录，供检索评估使用。[originals](originals/) 中的 PDF 可上传到资料库，用于页码和解析预览。
- [manifest.json](manifest.json) 按文档保存稳定 ID、标题、原始 URL、采集日期、适用人群及复用政策。清单的 `source_date` 按原件精度保留。原件未标注时留空，PDF 文件创建日期另存为 `pdf_created_date`。
- 当前批次仅作为待处理文件存放。项目的上传接口会自动切块并入库，准备导入时可按清单逐篇填写文档 ID、标题、来源和适用人群。
- 这些资料面向美国读者。清单中的 `medical_review` 均为 `pending`，尤其需在用于面向读者的问答前核对旧资料与地区适用性。

来源目录与复用政策见 [FDA 中文科普目录](https://www.fda.gov/consumers/free-publications-women/publications-other-languages)、[FDA 生物类似药资料](https://www.fda.gov/drugs/biosimilars/multimedia-education-materials-biosimilars)、[FDA 网站政策](https://www.fda.gov/about-fda/about-website/website-policies)和 [CDC 材料使用政策](https://www.cdc.gov/other/agencymaterials.html)。抗生素资料由 CDC 发布，可从其网站免费取得。本项目使用该资料不代表 CDC、ATSDR、HHS 或美国政府背书。[CDC 官方档案](https://stacks.cdc.gov/view/cdc/82649)
