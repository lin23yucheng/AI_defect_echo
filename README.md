# 缺陷模式反哺工具

把历史缺陷 CSV 沉淀为可追溯的缺陷模式库，并在测试设计时结合当前版本 PRD 自动生成测试点建议。当前支持在 Codex 输入框提出“分析当前版本需求并生成测试点”，由项目级 Skill 启动本地流程。

## 当前版本工作流

1. 将当前版本所有需求文件放在 `PRD/`。支持 `.html`、`.htm`、`.txt`、`.md` 和 `.docx`；多个文件会作为同一版本合并分析。旧版二进制 `.doc` 请先另存为 `.docx`。HTML 会提取可见文本，Word 会读取正文段落/表格中的文字；暂不进行图片 OCR。
2. 将所有版本的缺陷 CSV 放在 `bug_list/`。CSV 按配置字段映射读取；当前样例为 GB18030 编码，程序也支持 UTF-8 和 GBK。
3. 配置模型服务 API Key（见下文），然后在 Codex 输入框说“分析当前版本需求并生成测试点”或“根据 PRD 输出本版本测试建议”。也可以在项目目录直接运行：

   ```powershell
   .\.venv\Scripts\python.exe defect_echo.py --analyze-current
   ```

   若没有 `.venv`，使用 `python defect_echo.py --analyze-current`。自定义目录可用 `--prd-dir`、`--input` 指定。
4. 程序会增量分析新缺陷，再从全部已成功分析的缺陷构建模式库，匹配相关模式并分析本版本所有 PRD。
5. 测试点报告写入 `output/test_points/需求测试点_时间戳.md`。缺陷模式库写入 `output/defect_patterns.json` 和 `output/defect_patterns.md`。

项目级 Skill 文件位于 `.agents/skills/defect-echo/SKILL.md`。若当前 Codex 会话还未识别新 Skill，重新加载/开启项目会话后再用自然语言触发，或直接执行上面的命令。

## 配置

复制 `config.example.json` 为 `config.json`，将 `field_mapping` 按 CSV 表头配置。`id` 和 `title` 是必填映射；`module`、`steps`、`severity`、`resolution` 为可选字段。所属模块只作参考，标题是主要证据；步骤、解决方案没有内容时仍可分析，根因信息不足时应归为未知。

推荐将 API Key 保存在本地 `config.json` 的 `llm.api_key` 字段；该文件已加入 `.gitignore`。也可以使用环境变量：

```powershell
$env:OPENAI_API_KEY = "你的 API Key"
```

使用其他 OpenAI 兼容 Chat Completions 服务时，修改 `config.json` 中 `llm.base_url`、`llm.model`；`llm.endpoint` 可覆盖默认 `/chat/completions`，`api_key_env` 可指定 API Key 环境变量名。配置中的 `llm.api_key` 优先于环境变量。模型调用需要网络和服务端兼容 JSON Object 响应格式。

**数据安全：** 新需求全文和未处理缺陷字段会发送到配置的模型服务。请先确认数据授权、隐私和脱敏要求。`config.json` 含密钥，已在 `.gitignore` 忽略，不要提交或分享该文件。

原始 `PRD/` 与 `bug_list/` 内容、模型输出、SQLite 缓存、虚拟环境和 IDE 配置均默认不提交到 Git；仓库只保留输入目录占位文件。克隆项目后将自己的文件放回对应目录。

## 增量、续跑与重试

SQLite 状态库 `data/defects.sqlite3` 缓存每条缺陷内容指纹、分析结果和失败状态。记录内容未变时不重复调用 LLM；标题、模块、步骤等映射字段变化时会重新分析。中断后可再次运行续跑；单条失败会按默认策略额外重试 2 次并继续其他记录。之后想重新尝试旧失败项：

```powershell
.\.venv\Scripts\python.exe defect_echo.py --analyze-current --retry-failed
```

可用 `--retries 3` 调整单次运行的额外重试次数。每次运行均可从缓存结果重建缺陷模式库，无需重新分析成功记录。

## 输出

- `output/defect_patterns.json`：功能模式、适用特征、出现次数、通用测试建议和原缺陷 ID。
- `output/defect_patterns.md`：可阅读的历史缺陷模式库。
- `output/test_points/需求测试点_时间戳.md`：当前版本测试点、PRD依据、匹配的历史缺陷 ID、待确认问题及覆盖说明。
- `data/defects.sqlite3`：增量缓存和续跑状态。

## 验证

不调用 LLM 的解析和语法检查：

```powershell
.\.venv\Scripts\python.exe -m py_compile defect_echo.py
.\.venv\Scripts\python.exe -c "from pathlib import Path; from defect_echo import read_csv, read_prd; h,r=read_csv(Path('bug_list/MEB1.0-Bug.csv')); print('CSV:',len(r),'条'); print('PRD:',len(read_prd(Path('PRD/端侧二期PRD.html'))),'字符')"
```

完整端到端运行会调用配置的模型服务并产生 API 费用。本项目样例 CSV 有 123 条记录；第一次处理会逐条调用模型，之后仅处理新增或内容变化的缺陷。PRD 分析阶段将最多选取 40 个文本相关的历史模式作为上下文，模型输出仍建议由测试负责人复核。
