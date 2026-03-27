"""批处理 CLI 入口。

用法：
    python3 -m src.batch run job.json          # 执行
    python3 -m src.batch status job.json       # 查看进度
    python3 -m src.batch resume job.json       # 重跑失败的
    python3 -m src.batch create                # 创建示例 job 文件
    python3 -m src.batch dashboard             # 启动 Web 管理面板
"""

import argparse
import asyncio
import json
import logging
import subprocess
import sys
import time
from pathlib import Path

from src.batch.history import History
from src.batch.runner import RECIPES, JobConfig, JobRunner


def _setup_logging(config):
    """统一日志：终端 + 文件双输出。"""
    log_dir = Path(config.output_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_dir / "batch.log", encoding="utf-8"),
        ],
    )


def _cleanup_orphan_browsers():
    """清理孤儿浏览器进程。"""
    subprocess.run(
        ["pkill", "-f", "user-data-dir=/tmp/aizex-recovery-profile"],
        capture_output=True,
    )


def cmd_run(args):
    """执行 job。"""
    config = JobConfig.from_file(args.job)
    _setup_logging(config)
    if args.auto_resume:
        for round_num in range(1, (args.max_rounds or 3) + 1):
            runner = JobRunner(config)
            summary = asyncio.run(runner.run(resume=(round_num > 1)))
            if summary.get("failed", 0) == 0:
                print(f"✅ 全部完成（{round_num} 轮）")
                return
            if round_num < (args.max_rounds or 3):
                wait = 30 * round_num
                print(
                    f"⚠️  第 {round_num} 轮有 {summary['failed']} 个失败，{wait}s 后重试..."
                )
                _cleanup_orphan_browsers()
                time.sleep(wait)
        print(f"❌ {args.max_rounds} 轮后仍有失败任务")
    else:
        runner = JobRunner(config)
        asyncio.run(runner.run(resume=args.resume))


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
        print("\n失败的任务：")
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
        "files": ["/path/to/file1.pdf", "/path/to/file2.pdf"],
        "slots": 2,
        "pools": [0, 3],
        "output_dir": "batch_output/example",
        "timeout_sec": 300,
        "recipe": "upload_and_process",
    }

    output_path = args.output or "job_example.json"
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(example, f, ensure_ascii=False, indent=2)

    print(f"✅ 示例 job 文件已创建: {output_path}")
    print(f"\n可用的 recipe: {', '.join(RECIPES.keys())}")
    print("\n提示词中 {file} 会被替换为当前处理的文件名")
    print("files 列表为空或每项为空字符串时，只发提示词不上传文件")
    print(f"\n编辑后运行: python3 -m src.batch run {output_path}")


def cmd_dashboard(args):
    """启动 Web 管理面板。"""
    from src.batch.api import start_dashboard

    start_dashboard(host=args.host, port=args.port)


def main():
    parser = argparse.ArgumentParser(
        prog="python3 -m src.batch",
        description="Aizex 批处理工具",
    )
    subparsers = parser.add_subparsers(dest="command")

    # run
    p_run = subparsers.add_parser("run", help="执行 job")
    p_run.add_argument("job", help="Job 配置文件路径（JSON 或 YAML）")
    p_run.add_argument("--resume", action="store_true", help="跳过已成功的任务")
    p_run.add_argument(
        "--auto-resume", action="store_true", help="自动重试失败任务（最多 N 轮）"
    )
    p_run.add_argument(
        "--max-rounds", type=int, default=3, help="--auto-resume 最大重试轮数"
    )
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

    # dashboard
    p_dash = subparsers.add_parser("dashboard", help="启动 Web 管理面板")
    p_dash.add_argument("--port", type=int, default=8080, help="端口号 (默认 8080)")
    p_dash.add_argument("--host", default="0.0.0.0", help="监听地址 (默认 0.0.0.0)")
    p_dash.set_defaults(func=cmd_dashboard)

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
