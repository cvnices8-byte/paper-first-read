# paper-first-read · 论文初读与精读

把一篇论文 PDF 交给你正在用的智能体，它会读完、拆解，并把结构固定的笔记直接存进你的 Obsidian 或 Markdown 知识库。**论文内容都带页码和原文依据，找不到依据的不会写进笔记。** 初读之后，还可以挑重要的论文精读，汇成跨论文的知识卡片。

同一份技能可以用在 Claude、ChatGPT / Codex、Google Antigravity 和 DeepSeek Harness 上。

> An agent skill that turns academic PDFs into evidence-checked notes and linked knowledge cards in your own Obsidian/Markdown vault. PDF parsing is done by [MinerU](https://github.com/opendatalab/MinerU), locally by default.

## 使用说明视频

[![初读演示：论文里的要点被标出，逐条写进笔记并注明页码。点击观看完整视频](docs/media/preview.gif)](https://github.com/cvnices8-byte/paper-first-read/blob/main/docs/media/usage.mp4)

[观看完整视频](https://github.com/cvnices8-byte/paper-first-read/blob/main/docs/media/usage.mp4)（92 秒，中文字幕，无声音）：安装、初读、原文核对、精读、知识卡片。画面是示意，笔记内容取自真实论文的测试结果。

## 会得到什么

### 初读：每篇论文一条笔记

- 题目、作者、期刊、年份、DOI
- 研究问题、方法与研究设计、数据与样本、模型、主要发现
- 作者自述的局限（作者没写就注明没写，不编）
- 每条后面的页码链接，以及可展开的原文依据
- 一块“我的笔记”，重新拆解时不会被覆盖

另外自动更新三个汇总：`论文总览.md`、`文献矩阵.csv`（可用 Excel 打开）、`论文库.base`（Obsidian 数据库视图）。

### 精读：只针对你选中的论文

- **精读笔记**：核心主张、论证链、变量、公式、识别策略、复现要点、图表解读
- **质疑、对你研究的用处、思考题**：统一标明是 AI 判断，与作者的说法分开
- **知识卡片**：概念、方法、变量与数据、争议。不同论文讲到同一个东西时，自动汇到同一张卡片
- **跨论文归纳**：一张卡片有两篇以上论文时，可以整理一致、分歧和空白，每条都注明来自哪几篇
- **知识地图**：`知识地图.md` 列出全部卡片，以及哪些等待归纳

## 需要什么

- Python 3.9 或更高版本，不需要安装其他 Python 包
- [MinerU](https://github.com/opendatalab/MinerU) 4.x。没有的话，智能体会在征得你同意后协助安装

## 安装

```bash
git clone https://github.com/cvnices8-byte/paper-first-read.git
cd paper-first-read
python3 install.py            # 自动识别已安装的智能体（Windows 用 python）
python3 install.py --dry-run  # 只看会装到哪里
```

| 智能体 | 安装位置 | 也可以这样装 |
|---|---|---|
| Claude Code | `~/.claude/skills/` | `/plugin marketplace add cvnices8-byte/paper-first-read`，再 `/plugin install paper-first-read@paper-first-read` |
| Claude 应用 | — | 上传 [`dist/paper-first-read.skill`](dist/paper-first-read.skill) |
| ChatGPT / Codex | `~/.agents/skills/` | `codex plugin marketplace add cvnices8-byte/paper-first-read`，再 `codex plugin add paper-first-read@paper-first-read` |
| DeepSeek Harness | `~/.agents/skills/` | 插件页 → 添加插件，填 `https://github.com/cvnices8-byte/paper-first-read` |
| Google Antigravity | `~/.gemini/config/skills/` | — |

只想在某个知识库里用：`python3 install.py --project "<知识库文件夹>"`。

同一个智能体只用一种方式安装，否则会出现两个同名技能。

## 使用

新开一个对话，直接说：

- “拆解这篇论文，存进我的知识库：`~/Downloads/xxx.pdf`”
- “处理知识库里的新论文”
- “精读这篇”；或在 Obsidian 里把笔记的 `status` 改成“待精读”，再说“处理待精读”
- “给‘管理层语调’这张卡片做跨论文归纳”

第一次会问你知识库文件夹在哪里。如果你用 Zotero，告诉它 Zotero 数据文件夹的位置，题录会更准，笔记里也会有跳回 Zotero 的链接。插件只读取 Zotero，不会写入。

初始化会在知识库里放一份 `AGENTS.md`（已有则不改）。之后在这个文件夹里打开智能体，它会先检查有没有新论文。它不会在后台监视文件夹；要完全无人值守，可以用智能体自带的定时任务运行“处理知识库里的新论文”。

## 隐私

- 默认用 MinerU 在本地解析，插件本身不联网。
- 云端解析会把论文上传到 mineru.net，只有你明确选择后才会使用。
- 论文全文会由你所用智能体的模型阅读，适用该服务的隐私条款。未发表稿件和审稿材料请先确认是否允许。
- 不移动、不删除 PDF。

## 核对机制能做什么，不能做什么

保存前，脚本会检查每条依据是否真的出现在论文里，更正页码，并标出论文中没有出现过的数字。

它**不能**判断概括是否准确，也不能发现漏读。标为“AI 判断”的质疑和跨论文归纳没有原文可核对，需要你自己把关。引用前仍要看原文。

精读依赖公式和表格，默认要求先用 MinerU 高质量解析。精读的用量明显高于初读，建议一次只做几篇。

## 目录

```
plugins/paper-first-read/
  .claude-plugin/ .codex-plugin/        各平台的插件清单
  skills/paper-first-read/
    SKILL.md                            给智能体的工作流程
    references/extraction-guide.md      初读每一栏写什么（可以按自己的学科修改）
    references/deep-read.md             精读标准与知识卡片规则
    references/mineru.md                MinerU 设置
    scripts/paper_kb.py                 提取、核对、写入、汇总卡片
install.py                              安装脚本
package.json dsh/ locale/               DeepSeek Harness 组合包
dist/paper-first-read.skill             Claude 应用用的技能包
tests/                                  自动测试：python3 -m unittest discover -s tests
```

## 许可

[MIT](LICENSE)。MinerU 是独立项目，使用时请遵守它自己的许可和服务条款。
