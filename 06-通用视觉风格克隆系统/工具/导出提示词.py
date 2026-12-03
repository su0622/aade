"""Compile an already analyzed, bilingual style and task record into four prompts."""

import argparse
import json
from pathlib import Path
import re


VERSION = "2.0.0"
SLOT = re.compile(r"\{\{([A-Z][A-Z_0-9]*)\}\}")
RULE_ID = re.compile(r"R(0[1-9]|1[0-6])-\d{2,}")
MODES = {"extract", "apply", "revise"}
PRESETS = {"strict", "balanced", "transfer"}


def localized(pair, field):
    if not isinstance(pair, dict) or set(pair) != {"zh", "en"}:
        raise ValueError(f"{field} 需要且仅接受 zh 和 en")
    zh, en = pair["zh"], pair["en"]
    if not all(isinstance(value, str) and value.strip() for value in (zh, en)):
        raise ValueError(f"{field} 的中文和英文必须是非空字符串")
    if set(SLOT.findall(zh)) != set(SLOT.findall(en)):
        raise ValueError(f"{field} 的双语槽位不一致")
    return pair


def compile_prompts(record):
    style = record["style"]
    task = record["task"]
    if record["system_version"] != VERSION:
        raise ValueError(f"系统版本须为 {VERSION}")
    if task["mode"] not in MODES or task["preset"] not in PRESETS:
        raise ValueError("无效的任务模式或锁定档位")
    if not all(isinstance(value, str) and value.strip() for value in
               (style["id"], style["version"], task["id"])):
        raise ValueError("风格 ID、风格版本和任务 ID 必须为非空字符串")

    name = localized(style["name"], "风格名称")
    task_slots = task["slots"]
    for slot, value in task_slots.items():
        if not SLOT.fullmatch("{{" + slot + "}}"):
            raise ValueError(f"无效槽位 {slot}")
        localized(value, slot)
        if any(SLOT.search(text) and text != "{{" + slot + "}}" for text in value.values()):
            raise ValueError(f"{slot} 只能填写实际值或本身的占位符")
    if "SUBJECT" not in task_slots or "FORMAT" not in task_slots:
        raise ValueError("至少提供 SUBJECT 和 FORMAT 槽位")

    rules = {}
    for rule in style["rules"]:
        key = rule["id"]
        match = RULE_ID.fullmatch(key)
        if not match or key in rules or match[1] != rule["module"]:
            raise ValueError(f"规则编号重复、无效或与模块不符：{key}")
        if rule["binding"] not in {"core", "project_locked", "conditional", "free"}:
            raise ValueError(f"{key} 的变化属性无效")
        if rule["priority"] not in {"must", "should", "may"}:
            raise ValueError(f"{key} 的优先级无效")
        localized(rule["instruction"], key)
        rules[key] = rule

    selected = task["active_rule_ids"]
    if not selected or len(selected) != len(set(selected)) or set(selected) - rules.keys():
        raise ValueError("启用规则必须存在且不得重复")
    missing = {key for key, rule in rules.items()
               if rule["binding"] == "core" and rule["priority"] == "must"} - set(selected)
    if missing:
        raise ValueError("缺少必须核心规则：" + "、".join(sorted(missing)))

    adaptations = task["adaptations"]
    if adaptations.keys() - set(selected):
        raise ValueError("适配必须引用已启用的规则")
    for key, pair in adaptations.items():
        localized(pair, f"{key} 的适配")
    limits = [localized(value, "交付限制") for value in task["limits"]]

    def render(text, lang):
        def substitute(match):
            slot = match[1]
            if slot not in task_slots:
                raise ValueError(f"未声明槽位：{slot}")
            return task_slots[slot][lang]
        return SLOT.sub(substitute, text)

    exports = {}
    for lang in ("zh", "en"):
        def translate(pair):
            return render(pair[lang], lang)

        prompt_rules = []
        for key in selected:
            rule = rules[key]
            prompt_rules.append((
                key, rule["module"], rule["binding"], rule["priority"],
                translate(rule["instruction"]),
                translate(adaptations[key]) if key in adaptations else None,
            ))

        if lang == "zh":
            keys = ("系统版本", "风格编号", "风格版本", "风格名称", "任务编号", "任务模式",
                    "锁定档位", "规则", "主题变量", "交付限制")
            rule_keys = ("编号", "模块", "变化属性", "优先级", "指令", "本次适配")
        else:
            keys = ("system_version", "style_id", "style_version", "style_name", "task_id",
                    "mode", "preset", "rules", "slots", "limits")
            rule_keys = ("id", "module", "binding", "priority", "instruction", "adaptation")

        slots = {key: value[lang] for key, value in task_slots.items()}
        constraints = list(map(translate, limits))
        values = (VERSION, style["id"], style["version"], name[lang], task["id"], task["mode"],
                  task["preset"], [dict(zip(rule_keys, rule)) for rule in prompt_rules],
                  slots, constraints)
        exports[f"prompt.{lang}.json"] = json.dumps(
            dict(zip(keys, values)), ensure_ascii=False, indent=2, allow_nan=False
        ) + "\n"

        if lang == "zh":
            labels = {"SUBJECT": "主体", "SETTING": "环境", "FOCUS": "焦点",
                      "FORMAT": "画幅与载体", "COPY": "准确文案"}
            description = "，".join(f"{labels.get(key, key)}为「{value}」" for key, value in slots.items())
            if task["mode"] == "extract":
                introduction = f"将下列「{name[lang]}」规则作为可换主题的模板。使用时填写变量，{description}。"
            else:
                introduction = f"用「{name[lang]}」表现本次主题，{description}。"
            header = f"风格 {style['id']}@{style['version']}，任务 {task['id']}。"
            constraint_text = ("交付要求。\n" + "\n".join(constraints) + "\n") if constraints else ""
            for short, filename in ((True, "prompt.zh.short.txt"), (False, "prompt.zh.natural.txt")):
                lines = []
                for key, _, _, priority, instruction, adaptation in prompt_rules:
                    if short and priority != "must":
                        continue
                    line = f"[{key}] {instruction}"
                    if adaptation:
                        line += f" 本次应用。{adaptation}"
                    lines.append(line)
                heading = "必须保留以下风格规则。" if short else "按以下规则组织画面。"
                exports[filename] = "\n".join([header, introduction, heading, *lines, constraint_text])

    return exports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        record = json.loads(args.record.read_text(encoding="utf-8"))
        exports = compile_prompts(record)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        for filename, content in exports.items():
            (args.output_dir / filename).write_text(content, encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.exit(2, f"导出失败：{error}\n")


if __name__ == "__main__":
    main()
