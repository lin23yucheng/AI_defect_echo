---
name: defect-echo
description: 当用户说“分析当前版本需求”“根据 PRD 生成测试点”“输出本版本测试建议”或明确要求结合 bug_list 历史缺陷分析 PRD 时使用。读取 PRD 文件夹中的多个 HTML、TXT、Markdown 或 DOCX 需求文件，运行缺陷模式工具，并告知生成的报告路径。
---

# 缺陷模式反哺工作流

当用户在 Codex 输入框提出当前版本测试设计请求时：

1. 以项目根目录为工作目录，检查 `PRD/` 是否包含 `.html`、`.htm`、`.txt`、`.md` 或 `.docx` 文件，以及 `bug_list/` 是否包含 CSV。
2. 告知用户将读取哪些需求文件及缺陷 CSV，并通过项目终端运行：

   ```powershell
   .\.venv\Scripts\python.exe defect_echo.py --analyze-current
   ```

   如虚拟环境不存在，改用 `python defect_echo.py --analyze-current`。用户提供了其他目录时，追加 `--prd-dir` 或 `--input` 参数。
3. 此命令会增量分析尚未处理的 CSV 缺陷，再结合已有缺陷模式与所有 PRD 文件生成测试点报告。若 CSV 已处理，缓存会避免重复调用模型。
4. 完成后报告输出文件的路径，概括测试点数量、主要覆盖风险与待确认问题。不要把报告内容只留在对话里。
5. 若缺少 API Key、支持的 PRD、配置或模型调用失败，说明具体阻塞原因和修复方式，不要声称报告已生成。

需求文件内容和 CSV 缺陷数据会发送到 `config.json` 配置的模型服务。运行前提醒用户确认数据授权/脱敏；不要在终端参数、报告或回复中暴露 API Key。
