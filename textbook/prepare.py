#!/usr/bin/env python3
"""
读取 config.yaml，生成 batch 系统需要的 job.json 和课程提示词文件。

用法:
  python3 textbook/prepare.py textbook/runs/calculus_v1

生成:
  runs/calculus_v1/_prepared/lesson_01.md ~ lesson_NN.md
  runs/calculus_v1/_prepared/_meta.json
  runs/calculus_v1/job.json
"""

import sys
import json
import yaml
from pathlib import Path


def main():
    if len(sys.argv) < 2:
        print("用法: python3 textbook/prepare.py <run_dir>")
        print("例如: python3 textbook/prepare.py textbook/runs/calculus_v1")
        sys.exit(1)

    run_dir = Path(sys.argv[1])
    config_path = run_dir / "config.yaml"

    if not config_path.exists():
        print(f"❌ 找不到 {config_path}")
        sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    runtime = config.get("runtime", {})
    book = config.get("book", {})
    lessons = config.get("lessons", [])

    # ── 创建 _prepared 目录 ──
    prepared_dir = run_dir / "_prepared"
    prepared_dir.mkdir(parents=True, exist_ok=True)

    # ── 生成每课的提示词文件 ──
    output_dir = Path(config.get("output_dir", f"textbook/output/{run_dir.name}"))
    responses_dir = output_dir / "responses"

    files = []
    skipped = []
    for i, lesson in enumerate(lessons, 1):
        filename = f"lesson_{i:02d}.md"
        filepath = prepared_dir / filename

        content = f"# {lesson['title']}\n\n{lesson['prompt'].strip()}\n"
        filepath.write_text(content, encoding="utf-8")

        # 检查是否已有有效输出
        output_file = responses_dir / filename
        if output_file.exists() and output_file.stat().st_size > 500:
            skipped.append(filename)
        else:
            files.append(str(filepath))

    if skipped:
        print(f"⏭️  跳过 {len(skipped)} 课（已有有效输出）: {', '.join(skipped[:5])}{'...' if len(skipped) > 5 else ''}")

    # ── 解析 uploads 路径（支持绝对路径和相对路径） ──
    uploads = []
    for p in config.get("uploads", []):
        path = Path(p)
        if path.is_absolute():
            resolved = path.resolve()
        else:
            resolved = (run_dir / p).resolve()
        if not resolved.exists():
            print(f"⚠️  上传文件不存在: {p} (解析为 {resolved})")
        uploads.append(str(resolved))

    # ── 生成 _meta.json ──
    meta = {
        "turns_per_session": runtime.get("turns_per_session", 5),
        "uploads": uploads,
        "system_prompt": config.get("system_prompt", ""),
    }
    meta_path = prepared_dir / "_meta.json"
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── 生成 job.json ──
    output_dir = config.get("output_dir", f"textbook/output/{run_dir.name}")

    job = {
        "name": book.get("name", run_dir.name),
        "model": runtime.get("model", ""),
        "prompt": "",
        "files": files,
        "slots": runtime.get("slots", 4),
        "pools": runtime.get("pools", list(range(runtime.get("slots", 4)))),
        "output_dir": output_dir,
        "timeout_sec": runtime.get("timeout_sec", 600),
        "recipe": "textbook",
    }

    job_path = run_dir / "job.json"
    job_path.write_text(
        json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # ── 输出 ──
    print(f"✅ 生成 {len(files)} 课提示词 → {prepared_dir}/")
    print(f"✅ 生成 _meta.json → {meta_path}")
    print(f"✅ 生成 job.json → {job_path}")

    # 读回验证
    verify = json.loads(job_path.read_text(encoding="utf-8"))
    print(f"\n📋 job.json 验证:")
    print(f"   recipe:  {verify['recipe']}")
    print(f"   files:   {len(verify['files'])} 课")
    print(f"   slots:   {verify['slots']}")
    print(f"   pools:   {verify['pools']}")
    print(f"   output:  {verify['output_dir']}")
    print(f"   timeout: {verify['timeout_sec']}s")

    if len(verify['files']) != len(lessons):
        print(f"   ⚠️  警告: files数量({len(verify['files'])}) != lessons数量({len(lessons)})")
    if len(verify['pools']) != verify['slots']:
        print(f"   ⚠️  警告: pools数量({len(verify['pools'])}) != slots({verify['slots']})")

    print(f"\n▶ 运行: python3 -m src.batch run {job_path}")


if __name__ == "__main__":
    main()