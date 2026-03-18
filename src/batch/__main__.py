"""批处理 CLI 入口。

用法：
    python3 -m src.batch run job.json          # 执行
    python3 -m src.batch status job.json       # 查看进度
    python3 -m src.batch resume job.json       # 重跑失败的
    python3 -m src.batch create                # 创建示例 job 文件
"""

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from src.batch.runner import JobConfig, JobRunner, RECIPES
from src.batch.history import History


def cmd_run(args):
    """执行 job。"""
    config = JobConfig.from_file(args.job)
    runner = JobRunner(config)
    asyncio.run(runner.run(resume=False))


def cmd_resume(args):
    """重跑失败的任务。"""
    config = JobConfig.from_file(args.job)
    runner = JobRunner(config)
    asyncio.run(runner.run(resume=True))


def cmd_status(args):
    """查看 job 进度。"""
    config = JobConfig.from_file(args.job)
    history = History(config.output_dir)
    summary = history.summary()
    records = history.load()

    print(f"\nJob: {config.name}")
    print(f"Output: {config.output_dir}")
    print(f"Model: {config.model or '(default)'}")
    print(f"\n总计: {summary['total']} 个任务")
    print(f"  ✅ 成功: {summary['success']}")
    print(f"  ❌ 失败: {summary['failed']}")
    print(f"  ⏳ 待处理: {summary['pending']}")
    print(f"  ⏭️  跳过: {summary['skipped']}")

    # 显示失败的任务
    failed = [r for r in records if r.status == "failed"]
    if failed:
        print(f"\n失败的任务：")
        for r in failed:
            file_name = Path(r.file).name if r.file else "(no file)"
            print(f"  - {file_name}: {r.error}")

    print()


def cmd_create(args):
    """创建示例 job 文件。"""
    example = {
        "name": "示例任务",
        "model": "Claude Sonnet 4.5",
        "prompt": "请分析文件 {file} 的内容，提取关键信息并生成摘要。",
        "files": [
            "/path/to/file1.pdf",
            "/path/to/file2.pdf"
        ],
        "slots": 2,
        "pools": [0, 3],
        "output_dir": "batch_output/example",
        "timeout_sec": 300,
        "recipe": "upload_and_process"
    }

    output_path = args.output or "job_example.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(example, f, ensure_ascii=False, indent=2)

    print(f"✅ 示例 job 文件已创建: {output_path}")
    print(f"\n可用的 recipe: {', '.join(RECIPES.keys())}")
    print(f"\n提示词中 {{file}} 会被替换为当前处理的文件名")
    print(f"files 列表为空或每项为空字符串时，只发提示词不上传文件")
    print(f"\n编辑后运行: python3 -m src.batch run {output_path}")


def main():
    parser = argparse.ArgumentParser(
        prog="python3 -m src.batch",
        description="Aizex 批处理工具",
    )
    subparsers = parser.add_subparsers(dest="command")

    # run
    p_run = subparsers.add_parser("run", help="执行 job")
    p_run.add_argument("job", help="Job JSON 文件路径")
    p_run.set_defaults(func=cmd_run)

    # resume
    p_resume = subparsers.add_parser("resume", help="重跑失败的任务")
    p_resume.add_argument("job", help="Job JSON 文件路径")
    p_resume.set_defaults(func=cmd_resume)

    # status
    p_status = subparsers.add_parser("status", help="查看进度")
    p_status.add_argument("job", help="Job JSON 文件路径")
    p_status.set_defaults(func=cmd_status)

    # create
    p_create = subparsers.add_parser("create", help="创建示例 job 文件")
    p_create.add_argument("--output", "-o", default="", help="输出路径")
    p_create.set_defaults(func=cmd_create)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    # 配置日志
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    args.func(args)


if __name__ == "__main__":
    main()