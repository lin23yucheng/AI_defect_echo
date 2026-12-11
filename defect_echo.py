import argparse
import csv
import hashlib
from html.parser import HTMLParser
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.json"
DEFAULT_INPUT = ROOT / "bug_list"
DEFAULT_PRD = ROOT / "PRD"
DEFAULT_OUTPUT = ROOT / "output"
DEFAULT_DB = ROOT / "data" / "defects.sqlite3"
SUPPORTED_PRD_SUFFIXES = {".html", ".htm", ".txt", ".md", ".docx"}


def load_config(path):
    if not path.exists():
        return {
            "field_mapping": {
                "id": "Bug编号", "title": "Bug标题", "module": "所属模块",
                "steps": "重现步骤", "severity": "严重程度", "resolution": "解决方案"
            },
            "llm": {"base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini", "api_key_env": "OPENAI_API_KEY"},
        }
    return json.loads(path.read_text(encoding="utf-8"))


def read_csv(path):
    raw = path.read_bytes()
    decoded = None
    for encoding in ("utf-8-sig", "gb18030", "gbk"):
        try:
            decoded = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if decoded is None:
        raise ValueError(f"无法识别 CSV 编码: {path}")
    rows = list(csv.reader(decoded.splitlines(keepends=True)))
    if not rows:
        return [], []
    headers = [h.strip() for h in rows[0]]
    records = []
    for line_number, row in enumerate(rows[1:], start=2):
        if not row or not any(cell.strip() for cell in row):
            continue
        if len(row) > len(headers) and all(not cell.strip() for cell in row[len(headers):]):
            row = row[:len(headers)]
        if len(row) != len(headers):
            raise ValueError(f"{path} 第 {line_number} 行字段数为 {len(row)}，表头为 {len(headers)}")
        records.append(dict(zip(headers, row)))
    return headers, records


def normalized_record(row, mapping):
    result = {key: (row.get(column) or "").strip() for key, column in mapping.items()}
    result["id"] = result.get("id", "").strip().rstrip("\t")
    if not result.get("id"):
        raise ValueError("缺少缺陷 ID，请检查 config.json 的 field_mapping.id")
    if not result.get("title"):
        raise ValueError(f"缺陷 {result['id']} 缺少标题")
    return result


def connect_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS defects (
        defect_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, source_file TEXT NOT NULL,
        raw_json TEXT NOT NULL, analysis_json TEXT, status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at TEXT NOT NULL
    )""")
    db.commit()
    return db


def fingerprint(record):
    return hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def build_prompt(record, existing_modes):
    return """你是软件测试缺陷分析助手。请基于证据分析一条历史缺陷。标题是主要证据，所属模块仅为辅助线索（可能错误）；步骤、解决方案仅在存在时使用。不得臆造复现条件、根因或产品行为。信息不足时根因写“未知”，并降低 confidence。若“已有功能模式”中有语义相同的模式，functional_pattern 必须原样采用其名称以便合并；否则提出简洁的新名称。请只返回一个 JSON 对象，字段为：functional_pattern（简洁、可复用的功能/风险模式名称，不要使用具体模块路径）、applicable_features（适用功能特征数组）、root_cause_category（根因分类或未知）、testing_insight（可执行测试启示；证据不足时明确写待验证）、confidence（0到1数字）、evidence（简述依据）。\n已有功能模式：\n""" + json.dumps(existing_modes, ensure_ascii=False) + "\n缺陷数据：\n" + json.dumps(record, ensure_ascii=False)


def call_llm(record, settings, timeout, existing_modes):
    prompt = build_prompt(record, existing_modes)
    analysis = call_json_llm(prompt, settings, timeout, "严格按用户要求返回有效 JSON，不要 Markdown 代码围栏。")
    return validate_analysis(analysis)


def resolve_api_key(settings):
    configured_key = settings.get("api_key")
    if isinstance(configured_key, str) and configured_key.strip():
        return configured_key.strip()
    env_name = settings.get("api_key_env", "OPENAI_API_KEY")
    if isinstance(env_name, str):
        env_key = os.getenv(env_name, "")
        if env_key:
            return env_key
        if env_name.startswith(("sk-", "sk_")):
            return env_name
    return ""


def call_json_llm(prompt, settings, timeout, system_prompt):
    api_key = resolve_api_key(settings)
    if not api_key:
        raise RuntimeError("未设置模型 API Key 环境变量；请将 llm.api_key_env 配置为变量名，例如 OPENAI_API_KEY")
    base = settings.get("base_url", "https://api.openai.com/v1").rstrip("/")
    endpoint = settings.get("endpoint") or base + "/chat/completions"
    body = {
        "model": settings.get("model", "gpt-4o-mini"),
        "temperature": settings.get("temperature", 0.1),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "response_format": {"type": "json_object"},
    }
    request = urllib.request.Request(endpoint, data=json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {api_key}", "Content-Type": "application/json"
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip(), flags=re.I)
    return json.loads(content)


def validate_analysis(analysis):
    for field in ("functional_pattern", "root_cause_category", "testing_insight"):
        if not isinstance(analysis.get(field), str) or not analysis[field].strip():
            raise ValueError(f"LLM 返回缺少有效字段: {field}")
    analysis.setdefault("applicable_features", [])
    analysis.setdefault("confidence", 0)
    analysis.setdefault("evidence", "")
    return analysis


class VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.hidden_depth += 1
        elif tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self.hidden_depth:
            self.hidden_depth -= 1
        elif tag in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "section"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden_depth:
            self.parts.append(data)


def decode_text(raw, path):
    for encoding in ("utf-8-sig", "gb18030", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法识别需求文件编码: {path}")


def read_prd(path):
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_PRD_SUFFIXES:
        if suffix == ".doc":
            raise ValueError(f"不支持旧版 .doc：请另存为 .docx。文件: {path.name}")
        raise ValueError(f"不支持的需求文件格式 {suffix or '(无扩展名)'}: {path.name}")
    if suffix == ".docx":
        try:
            with zipfile.ZipFile(path) as archive:
                xml_bytes = archive.read("word/document.xml")
            root = ET.fromstring(xml_bytes)
        except (KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
            raise ValueError(f"无法读取 Word 文档 {path.name}: {exc}") from exc
        namespace = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        paragraphs = []
        for paragraph in root.findall(".//w:p", namespace):
            text = "".join(node.text or "" for node in paragraph.findall(".//w:t", namespace))
            if text.strip():
                paragraphs.append(text)
        return "\n".join(paragraphs).strip()
    text = decode_text(path.read_bytes(), path)
    if suffix in (".html", ".htm"):
        parser = VisibleTextParser()
        parser.feed(text)
        text = "".join(parser.parts)
    return re.sub(r"[ \t\xa0]+", " ", text).strip()


def collect_prds(prd_dir):
    files = sorted(path for path in prd_dir.rglob("*") if path.is_file() and path.suffix.lower() in SUPPORTED_PRD_SUFFIXES)
    if not files:
        unsupported = sorted(path.name for path in prd_dir.rglob("*") if path.is_file()) if prd_dir.exists() else []
        if unsupported:
            raise ValueError(f"PRD 文件夹中没有支持的文件（HTML、TXT、MD、DOCX）；发现: {', '.join(unsupported)}")
        raise ValueError(f"没有在 {prd_dir} 中找到需求文件（HTML、TXT、MD、DOCX）")
    documents = [(path, read_prd(path)) for path in files]
    documents = [(path, text) for path, text in documents if text]
    if not documents:
        raise ValueError("PRD 文件没有可读取的文本内容")
    return documents


def select_relevant_modes(prd_text, modes, limit=40):
    prd_lower = prd_text.lower()
    prd_terms = set(re.findall(r"[a-z0-9_]{2,}", prd_lower))
    prd_ngrams = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", prd_text):
        for size in (2, 3, 4):
            prd_ngrams.update(run[index:index + size] for index in range(len(run) - size + 1))
    ranked = []
    for mode in modes:
        searchable = " ".join([
            mode.get("mode_name", ""), " ".join(mode.get("applicable_features", [])),
            " ".join(mode.get("testing_point_suggestions", [])),
            " ".join(item.get("title", "") for item in mode.get("historical_defects", [])),
        ]).lower()
        candidate_terms = set(re.findall(r"[a-z0-9_]{2,}", searchable))
        candidate_ngrams = set()
        for run in re.findall(r"[\u4e00-\u9fff]+", searchable):
            for size in (2, 3, 4):
                candidate_ngrams.update(run[index:index + size] for index in range(len(run) - size + 1))
        score = len(candidate_terms & prd_terms) + len(candidate_ngrams & prd_ngrams)
        ranked.append((score, mode.get("occurrence_count", 0), mode))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = [mode for score, _, mode in ranked if score > 0][:limit]
    if not selected:
        selected = [mode for _, _, mode in ranked[:min(limit, len(ranked))]]
    return [
        {
            "mode_id": mode.get("mode_id"),
            "mode_name": mode.get("mode_name"),
            "applicable_features": mode.get("applicable_features", []),
            "occurrence_count": mode.get("occurrence_count", 0),
            "testing_point_suggestions": mode.get("testing_point_suggestions", [])[:8],
            "historical_defects": [
                {"id": defect.get("id"), "title": defect.get("title")}
                for defect in mode.get("historical_defects", [])[:8]
            ],
        }
        for mode in selected
    ]


def analyze_current_prd(prd_dir, output_dir, config, timeout):
    documents = collect_prds(prd_dir)
    sections = [f"### 需求文件：{path.name}\n{text}" for path, text in documents]
    prd_text = "\n\n".join(sections)
    if len(prd_text) > 120000:
        raise ValueError("合并后的 PRD 文本超过 120,000 字符，请拆分为更小的需求批次后再分析")
    library_path = output_dir / "defect_patterns.json"
    if library_path.exists():
        library = json.loads(library_path.read_text(encoding="utf-8"))
    else:
        library = {"modes": []}
    relevant_modes = select_relevant_modes(prd_text, library.get("modes", []))
    prompt = """你是一名资深软件测试负责人。根据本版本的全部需求文件和相关历史缺陷模式，产出可以直接用于测试设计的测试点。多份 PRD 属于同一版本，要合并分析并保留来源文件。需求原文是事实依据；历史模式只用于补充风险，不可把历史实现/行为臆断成当前需求。覆盖正常流、边界值、异常/中断、状态变化、重复操作、权限/多角色、数据一致性、兼容性和埋点等适用维度。不要机械罗列不适用维度。所有阈值、默认值、优先级等若原文待确认，明确列为待确认项，不要擅自定值。测试点需具体可执行，描述场景、验证点、需求依据和关联历史缺陷 ID。请仅返回 JSON，结构为：{"version_title":字符串,"summary":字符串,"test_points":[{"title":字符串,"feature":字符串,"priority":"P0/P1/P2/待定","scenario":字符串,"expected_checks":字符串数组,"prd_evidence":字符串,"related_modes":[{"mode_id":字符串,"mode_name":字符串,"bug_ids":字符串数组}]}],"open_questions":[字符串],"coverage_notes":[字符串]}。\n\n本版本 PRD（所有文件属于同一版本）：\n""" + prd_text + "\n\n可参考的历史缺陷模式（仅相关候选，不代表一定匹配）：\n" + json.dumps(relevant_modes, ensure_ascii=False)
    settings = config.get("llm", {})
    result = call_json_llm(prompt, settings, timeout, "你是软件测试设计助手。严格按要求返回有效 JSON，不要 Markdown 代码围栏。不得捏造需求内容、缺陷 ID 或历史模式。")
    if not isinstance(result, dict) or not isinstance(result.get("test_points"), list):
        raise ValueError("模型响应格式不正确：缺少 test_points 数组")
    report_dir = output_dir / "test_points"
    report_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = report_dir / f"需求测试点_{timestamp}.md"
    lines = [f"# {result.get('version_title') or '当前版本测试点建议'}", "", f"生成时间：{datetime.now().astimezone().isoformat()}", "", "## 需求文件", ""]
    lines.extend(f"- `{path.name}`" for path, _ in documents)
    lines += ["", "## 需求摘要", "", result.get("summary", "未提供"), "", "## 建议测试点", ""]
    for index, point in enumerate(result["test_points"], start=1):
        lines += [f"### {index}. {point.get('title', '未命名测试点')}", "", f"- 功能：{point.get('feature', '未分类')}", f"- 优先级：{point.get('priority', '待定')}", f"- 场景：{point.get('scenario', '未提供')}", f"- 需求依据：{point.get('prd_evidence', '未提供')}", "- 验证点："]
        lines.extend(f"  - {check}" for check in point.get("expected_checks", []))
        related = point.get("related_modes", [])
        lines.append("- 历史模式：" + ("；".join(f"{mode.get('mode_name')}（缺陷 ID：{', '.join(mode.get('bug_ids', [])) or '无'}）" for mode in related) if related else "未匹配到明确的历史模式"))
        lines.append("")
    lines += ["## 待确认问题", ""]
    lines.extend(f"- {question}" for question in result.get("open_questions", []))
    if not result.get("open_questions"):
        lines.append("- 无")
    lines += ["", "## 覆盖说明", ""]
    lines.extend(f"- {note}" for note in result.get("coverage_notes", []))
    if not result.get("coverage_notes"):
        lines.append(f"- 共参考 {len(relevant_modes)} 个历史缺陷模式候选。")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"测试点报告已生成: {report_path.resolve()}")
    print(f"需求文件: {len(documents)} 个；参考历史模式: {len(relevant_modes)} 个")
    return report_path


def run(input_dir, output_dir, db_path, config, retries, timeout, retry_failed=False):
    mapping = config["field_mapping"]
    csv_paths = sorted(p for p in input_dir.glob("*.csv") if p.is_file())
    if not csv_paths:
        print(f"未找到 CSV 文件: {input_dir}")
    db = connect_db(db_path)
    for csv_path in csv_paths:
        headers, rows = read_csv(csv_path)
        absent = [mapping[key] for key in ("id", "title") if mapping.get(key) not in headers]
        if absent:
            raise ValueError(f"{csv_path.name} 缺少映射列: {', '.join(absent)}。实际列: {', '.join(headers)}")
        for row in rows:
            record = normalized_record(row, mapping)
            digest = fingerprint(record)
            prior = db.execute("SELECT fingerprint,status FROM defects WHERE defect_id=?", (record["id"],)).fetchone()
            if prior and prior[0] == digest and (prior[1] == "success" or (prior[1] == "failed" and not retry_failed)):
                continue
            now = datetime.now(timezone.utc).isoformat()
            db.execute("""INSERT INTO defects(defect_id,fingerprint,source_file,raw_json,analysis_json,status,attempts,error,updated_at)
                VALUES(?,?,?,?,NULL,'pending',0,NULL,?) ON CONFLICT(defect_id) DO UPDATE SET
                fingerprint=excluded.fingerprint,source_file=excluded.source_file,raw_json=excluded.raw_json,
                analysis_json=NULL,status='pending',attempts=0,error=NULL,updated_at=excluded.updated_at""",
                (record["id"], digest, csv_path.name, json.dumps(record, ensure_ascii=False), now))
        db.commit()
    statuses = "('pending','failed')" if retry_failed else "('pending')"
    pending = db.execute(f"SELECT defect_id,raw_json,attempts FROM defects WHERE status IN {statuses} ORDER BY defect_id").fetchall()
    settings = config.get("llm", {})
    if pending and not resolve_api_key(settings):
        db.close()
        raise RuntimeError(f"有 {len(pending)} 条缺陷待处理，但模型 API Key 环境变量未配置。请将 llm.api_key_env 设置为变量名，例如 OPENAI_API_KEY")
    for defect_id, raw_json, previous_attempts in pending:
        for attempt in range(retries + 1):
            try:
                existing_modes = [row[0] for row in db.execute("SELECT DISTINCT json_extract(analysis_json,'$.functional_pattern') FROM defects WHERE status='success'").fetchall() if row[0]]
                result = call_llm(json.loads(raw_json), settings, timeout, existing_modes)
                db.execute("UPDATE defects SET analysis_json=?,status='success',attempts=?,error=NULL,updated_at=? WHERE defect_id=?",
                           (json.dumps(result, ensure_ascii=False), previous_attempts + attempt + 1, datetime.now(timezone.utc).isoformat(), defect_id))
                db.commit()
                print(f"已处理缺陷 {defect_id}")
                break
            except Exception as exc:
                final = attempt == retries
                db.execute("UPDATE defects SET status=?,attempts=?,error=?,updated_at=? WHERE defect_id=?",
                           ("failed" if final else "pending", previous_attempts + attempt + 1, str(exc), datetime.now(timezone.utc).isoformat(), defect_id))
                db.commit()
                if final:
                    print(f"处理失败 {defect_id}: {exc}", file=sys.stderr)
                else:
                    time.sleep(min(2 ** attempt, 8))
    write_library(db, output_dir)
    failed = db.execute("SELECT COUNT(*) FROM defects WHERE status!='success'").fetchone()[0]
    db.close()
    print(f"模式库已生成: {output_dir.resolve()} (失败/待处理: {failed})")


def write_library(db, output_dir):
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = db.execute("SELECT defect_id,source_file,raw_json,analysis_json FROM defects WHERE status='success' ORDER BY defect_id").fetchall()
    groups = defaultdict(list)
    for defect_id, source, raw_json, analysis_json in rows:
        raw, analysis = json.loads(raw_json), json.loads(analysis_json)
        key = analysis["functional_pattern"].strip()
        groups[key].append({"id": defect_id, "source_file": source, "title": raw["title"], "module": raw.get("module", ""), "summary": analysis["testing_insight"], "root_cause_category": analysis["root_cause_category"], "confidence": analysis.get("confidence", 0), "evidence": analysis.get("evidence", "")})
    modes = []
    for name, defects in sorted(groups.items()):
        features = sorted({feature for d_id, source, raw_json, analysis_json in rows if json.loads(analysis_json).get("functional_pattern", "").strip() == name for feature in (json.loads(analysis_json).get("applicable_features") or []) if isinstance(feature, str)})
        insights = list(dict.fromkeys(item["summary"] for item in defects if item["summary"]))
        mode_id = hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
        modes.append({"mode_id": mode_id, "mode_name": name, "applicable_features": features, "occurrence_count": len(defects), "historical_defects": defects, "testing_point_suggestions": insights})
    document = {"generated_at": datetime.now(timezone.utc).isoformat(), "processed_defect_count": len(rows), "modes": modes}
    (output_dir / "defect_patterns.json").write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# 历史缺陷模式库", "", f"生成时间：{document['generated_at']}  ", f"成功分析缺陷：{len(rows)} 条  ", f"功能模式：{len(modes)} 个", ""]
    for mode in modes:
        lines += [f"## {mode['mode_name']}", "", f"- 模式 ID：`{mode['mode_id']}`", f"- 出现次数：{mode['occurrence_count']}", f"- 适用功能特征：{'；'.join(mode['applicable_features']) or '暂无'}", "", "### 通用测试点建议", ""]
        lines += [f"- {suggestion}" for suggestion in mode["testing_point_suggestions"]] or ["- 暂无"]
        lines += ["", "### 历史缺陷（可追溯）", ""]
        lines += [f"- `{d['id']}`：{d['title']}（模块：{d['module'] or '未提供'}；根因：{d['root_cause_category']}）" for d in mode["historical_defects"]]
        lines.append("")
    (output_dir / "defect_patterns.md").write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="从历史缺陷 CSV 提炼可追溯的缺陷模式库")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--retries", type=int, default=2, help="每条缺陷失败后的额外重试次数")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--retry-failed", action="store_true", help="重新尝试数据库中已失败记录")
    parser.add_argument("--analyze-current", action="store_true", help="处理历史缺陷后分析 PRD 文件夹并生成本版本测试点")
    parser.add_argument("--prd-dir", type=Path, default=DEFAULT_PRD, help="PRD 文件夹，支持 HTML/TXT/MD/DOCX")
    args = parser.parse_args()
    config = load_config(args.config)
    run(args.input, args.output, args.db, config, args.retries, args.timeout, args.retry_failed)
    if args.analyze_current:
        analyze_current_prd(args.prd_dir, args.output, config, args.timeout)


if __name__ == "__main__":
    main()
