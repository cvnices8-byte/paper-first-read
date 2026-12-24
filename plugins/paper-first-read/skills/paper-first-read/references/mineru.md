# MinerU 设置

本技能通过 MinerU 命令行（`>=4.0,<5`）读取 PDF。默认在本地解析，文件不离开电脑。

如果环境里已经有官方的 `mineru` 技能，安装、升级和配置以它为准。

## 安装（先征得用户同意）

```bash
uv tool install --python 3.12 "mineru>=4.0,<5"
# 没有 uv 时
pipx install "mineru>=4.0,<5"
mineru version --json
```

需要 Python 3.10–3.14。

## 配置本地高质量解析（会下载模型，先征得用户同意）

| 电脑 | 档位 | 下载量 | 内存 |
|---|---|---|---|
| Apple 芯片 Mac；有 8GB 以上显存的 NVIDIA 显卡 | `standard` | 约 2–3 GB | 16 GB |
| Intel Mac；没有独立显卡的电脑 | `basic` | 约 0.8 GB | 2–8 GB |

```bash
mineru-kit models download --tier standard
mineru-kit models verify --tier standard
mineru config set parse_server.local.managed_tier standard
mineru config set parse_server.local.mode managed
mineru server status --json
```

等 `parse_server.local.healthy` 变为 `true` 再开始提取。

## 四种解析方式

| `--engine` | 做法 | 适合 | 代价 |
|---|---|---|---|
| `local`（默认） | MinerU 本地标准解析 | 大多数论文，含公式、表格、扫描件 | 要先下载模型 |
| `remote` | MinerU 官方云端 | 电脑配置不够 | **论文会上传到 mineru.net**，受官方额度限制 |
| `flash` | MinerU 快速解析 | 先粗看 | 表格公式不可靠 |
| `text` | `pdftotext` 读取文本层 | 没法装 MinerU | 没有版面识别，扫描件不能用 |

未发表的稿件、审稿材料和有保密要求的文件，不要用 `remote`。

云端解析如需密钥，由用户自己设置环境变量 `MINERU_API_KEY`。不要让用户把密钥发到对话里，也不要写进任何文件。

## 常见情况

- **退出码 4，一直在解析**：首次加载模型较慢。再运行同一条命令，或用 `mineru list parses --status parsing` 查看。
- **`parse_failed`**：确认 PDF 能正常打开、没有密码。
- **某一页乱码或表格错位**：`mineru parse "<pdf>" --pages 12 --tier advanced`，再对照 PDF。
